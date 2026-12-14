"""索引引擎门面：MFT 全量构建 → USN 增量 → 多卷合并查询（``SearchEngine`` 端口实现）。

启动时序（单守护线程，改前先读）：

1. 发现本地固定 NTFS 卷（系统盘优先）；
2. 每个卷找自己的二进制索引 ``<盘符>_<序列号>.csidx``：
   - 有且序列号/日志 id 对得上 → 直接映射进内存（无需管理员），再用边车里的 USN
     游标把这段时间的变更追平；
   - 没有 / 对不上 → 管理员则用 ``$MFT`` 全量扫描重建，非管理员给「提权」引导；
3. 就绪后每 ``INDEX_REFRESH_TICK_MS`` 读一批 USN 变更并就地更新内存索引，
   真正应用了变更就把 ``generation`` +1，界面据此静默刷新（空闲时零查询）；
4. 残留槽位过多（USN 改了太多）时在后台把内存索引重新压成文件（不影响查询）。

查询完全走内存：每个卷先各自筛出命中槽位（名称序），再按排序列做 k 路合并取一页。
"""

from __future__ import annotations

import os
import threading
import time
from array import array
from dataclasses import dataclass, field
from datetime import datetime

from csearch.infra.mftidx import binfmt, winvol
from csearch.infra.mftidx.codec import code_to_seconds, filetime_to_code
from csearch.infra.mftidx.mft import (
    METADATA_MAX_FRN,
    ROOT_FRN,
    MftScan,
    scan_volume,
)
from csearch.infra.mftidx.usn import (
    JournalInfo,
    UsnError,
    UsnRecord,
    open_volume_handle,
    query_journal,
    read_journal,
)
from csearch.infra.mftidx.volume import VolumeIndex, VolumeRow
from csearch.models.constants import (
    INDEX_FILE_SUFFIX,
    INDEX_REFRESH_TICK_MS,
    default_index_dir,
)
from csearch.models.entities import EngineStatus, QuerySpec, ResultItem, SearchOutcome
from csearch.models.errors import EngineUnavailableError

#: 单次增量节拍最多应用的 USN 记录数（超出部分留给下一拍，游标会精确回退）
USN_BATCH = 4000

#: 追赶积压时单拍最多读取的批次数（避免开机瞬间把界面卡在后台线程里）
USN_CATCHUP_BATCHES = 8

#: 引擎标识（状态栏展示用）
ENGINE_VERSION = "mftidx 1.0"


def _interesting(record: UsnRecord) -> bool:
    """该 USN 记录是否对应一个可见条目（与 MFT 扫描用同一套元数据过滤规则）。

    Args:
        record: USN 变更记录。

    Returns:
        True 表示需要落到索引里；NTFS 元数据文件（记录 0~23）及其子项会被排除，
        但**根目录（记录 5）的子项必须保留**，否则盘符根下的新文件永远进不来。
    """
    if record.frn < METADATA_MAX_FRN:
        return False
    # 父目录落在元数据区、且不是根目录（记录 5）→ 属于 $Extend 之类，丢弃
    return not (0 < record.parent < METADATA_MAX_FRN and record.parent != ROOT_FRN)


def _human_size(size: int) -> str:
    """字节数 → 人类可读体积（空 / 0 不显示）。

    Args:
        size: 字节数。

    Returns:
        形如 ``12.3 MB``；``size <= 0`` 返回空串。
    """
    if size <= 0:
        return ""
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} PB"


def _fmt_dt(code: int) -> tuple[datetime | None, str]:
    """27 位日期码 → ``(datetime, 文本)``；未知时间返回 ``(None, "")``。"""
    seconds = code_to_seconds(code)
    if seconds <= 0:
        return None, ""
    moment = datetime.fromtimestamp(seconds)
    return moment, moment.strftime("%Y-%m-%d %H:%M")


@dataclass
class VolumeRuntime:
    """一个卷的运行时状态。"""

    root: str
    path: str
    serial: int
    index: VolumeIndex | None = None
    journal_id: int = 0
    #: 只读（没有管理员权限）：能搜、但不能跟随 USN 增量
    readonly: bool = False
    journal: JournalInfo | None = None
    error: str = ""
    scanned: MftScan | None = field(default=None, repr=False)


class IndexManager:
    """索引生命周期：发现卷 → 加载/构建 → 增量节拍 → 状态。"""

    def __init__(
        self,
        index_dir: str,
        *,
        volumes: list[str] | None = None,
        offline: bool = False,
    ) -> None:
        """初始化。

        Args:
            index_dir: 二进制索引目录。
            volumes: 限定卷列表（测试 / 演示用）；``None`` 表示自动发现全部固定 NTFS 卷。
            offline: 只加载已存在的索引，不扫描也不读 USN（演示 / 无权限环境）。
        """
        self._dir = index_dir
        self._only = volumes
        self._offline = offline
        self._lock = threading.Lock()
        self._status = EngineStatus(
            available=True, message="正在初始化索引…", ready=False, progress=-1.0
        )
        self._volumes: list[VolumeRuntime] = []
        self._generation = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._admin = winvol.is_admin()

    # ------------------------------------------------------------------ 状态
    def status(self) -> EngineStatus:
        with self._lock:
            return self._status

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def volumes(self) -> list[VolumeRuntime]:
        with self._lock:
            return list(self._volumes)

    def _set(
        self,
        *,
        available: bool | None = None,
        message: str | None = None,
        ready: bool | None = None,
        progress: float | None = None,
        action: str | None = None,
        count: int | None = None,
    ) -> None:
        with self._lock:
            old = self._status
            self._status = EngineStatus(
                available=old.available if available is None else available,
                message=old.message if message is None else message,
                ready=old.ready if ready is None else ready,
                progress=old.progress if progress is None else progress,
                action=old.action if action is None else action,
                count=old.count if count is None else count,
            )

    def _bump(self) -> None:
        self._generation += 1

    # ------------------------------------------------------------------ 启动
    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="csearch-index", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        for vol in self.volumes:
            self._save_state(vol)

    def retry(self) -> None:
        """重新跑一遍初始化（上次可能因权限 / 占用失败）。"""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = None
        self._set(
            available=True, ready=False, message="正在重新初始化索引…", progress=-1.0,
            action="",
        )
        self.start()

    def _run(self) -> None:
        try:
            if not self._bootstrap():
                return
            self._refresh_loop()
        except Exception as exc:  # noqa: BLE001 —— 后台线程不能把异常吞进界面线程
            self._set(
                available=False,
                ready=False,
                message=f"索引初始化失败：{exc}",
                progress=-1.0,
                action="retry",
            )

    # ------------------------------------------------------------------ 初始化
    def _discover(self) -> list[str]:
        if self._only is not None:
            return [r.rstrip("\\") + "\\" for r in self._only]
        return winvol.fixed_ntfs_volumes()

    def _bootstrap(self) -> bool:
        roots = self._discover()
        if not roots:
            self._set(ready=False, message="未找到可索引的 NTFS 卷", action="retry", progress=-1.0)
            return False

        loaded = 0
        for position, root in enumerate(roots):
            if self._stop.is_set():
                return False
            base = position / len(roots)
            span = 1.0 / len(roots)
            ok = self._open_volume(root, base, span)
            loaded += int(ok)
            if ok and loaded == 1:
                # 第一个卷就绪即可开搜：其余卷（可能要全量建库）继续在后台加载，
                # 界面不必等所有卷都建完才能用。
                self._publish_ready()
                self._bump()
        if not loaded:
            if not self._admin and not self._offline:
                self._set(
                    ready=False,
                    message="需要管理员权限建立 NTFS 索引（读取 $MFT / USN 日志）",
                    action="elevate",
                    progress=-1.0,
                    count=0,
                )
            else:
                msg = "索引不可用" if self._offline else "索引建立失败，请重试"
                self._set(ready=False, message=msg, action="retry", progress=-1.0, count=0)
            return False

        self._publish_ready()
        self._bump()
        return True

    def _publish_ready(self) -> None:
        """把「当前已就绪的卷」汇总成状态（多卷时可在中途先给一次就绪）。"""
        live = [v for v in self.volumes if v.index is not None]
        count = sum(v.index.count for v in live)  # type: ignore[union-attr]
        volumes = "、".join(f"{v.root[0]}:" for v in live)
        note = "（只读）" if live and all(v.readonly for v in live) else ""
        self._set(
            ready=True,
            message=f"{volumes} · {count:,} 项{note}",
            progress=1.0,
            action="",
            count=count,
        )

    def _open_volume(self, root: str, base: float, span: float) -> bool:
        """打开一个卷：加载已有索引或按需重建，并追平 USN。"""
        info = winvol.volume_info(root)
        if info is None:
            return False
        serial = info[0]
        path = self._index_path(root, serial)
        runtime = VolumeRuntime(root=root, path=path, serial=serial)

        payload = binfmt.load(path)
        journal: JournalInfo | None = None
        if not self._offline and self._admin:
            try:
                with open_volume_handle(root) as handle:
                    journal = query_journal(handle)
            except UsnError:
                journal = None

        usable = payload is not None and payload.serial in (0, serial)
        if usable and journal is not None and payload.journal_id not in (0, journal.journal_id):
            usable = False  # 日志被重建过：旧索引与增量语义不再对齐
        if usable and payload is not None:
            state = binfmt.load_state(path)
            if state is not None and state[0] == serial and (
                journal is None or state[1] == (journal.journal_id if journal else state[1])
            ):
                payload.next_usn = state[2]
            try:
                runtime.index = VolumeIndex.from_payload(root, payload)
            except (ValueError, IndexError):
                runtime.index = None
                usable = False
            else:
                runtime.journal_id = payload.journal_id
                runtime.journal = journal
                runtime.readonly = journal is None
                self._add_volume(runtime)
                if journal is not None:
                    self._catch_up(runtime, base, span)
                return True

        if not self._offline and self._admin and journal is not None:
            return self._build_volume(runtime, journal, base, span)
        if payload is not None and runtime.index is None:
            runtime.error = "索引文件损坏"
        return False

    def _add_volume(self, runtime: VolumeRuntime) -> None:
        with self._lock:
            self._volumes = [v for v in self._volumes if v.root != runtime.root]
            self._volumes.append(runtime)

    def _index_path(self, root: str, serial: int) -> str:
        letter = root[0].upper()
        return os.path.join(self._dir, f"{letter}_{serial:016x}{INDEX_FILE_SUFFIX}")

    # ------------------------------------------------------------------ 全量构建
    def _build_volume(
        self, runtime: VolumeRuntime, journal: JournalInfo, base: float, span: float
    ) -> bool:
        root = runtime.root

        def report(stage: str, current: int, total: int | None, message: str) -> None:
            if stage == "scan":
                fraction = 0.62 * (current / total) if total else 0.0
            elif stage in {"sort", "load"}:
                fraction = 0.62 + 0.16 * (current / total if total else 0)
            elif stage == "write":
                fraction = 0.78 + 0.2 * (current / total if total else 0)
            else:
                fraction = 0.98
            self._set(ready=False, message=message, progress=base + span * fraction)

        self._set(ready=False, message=f"正在读取 {root} 的 MFT…", progress=base)
        try:
            scan = scan_volume(root, progress=report, cancel=self._stop)
        except PermissionError:
            self._set(
                ready=False,
                message="读取 $MFT 需要管理员权限",
                action="elevate",
                progress=-1.0,
            )
            return False
        except (OSError, ValueError) as exc:
            runtime.error = str(exc)
            self._set(message=f"{root} 索引失败：{exc}", progress=-1.0)
            return False
        if self._stop.is_set():
            return False

        index = VolumeIndex.from_scan(
            root,
            scan,
            serial=runtime.serial,
            journal_id=journal.journal_id,
            next_usn=journal.next_usn,
            progress=report,
        )
        runtime.index = index
        runtime.journal_id = journal.journal_id
        runtime.journal = journal
        runtime.readonly = False
        self._add_volume(runtime)
        self._save_volume(runtime)
        report("write", 1, 1, f"{root} 索引就绪：{index.count:,} 条")
        self._bump()
        scan.names.clear()
        return True

    # ------------------------------------------------------------------ 增量
    def _refresh_loop(self) -> None:
        while not self._stop.wait(INDEX_REFRESH_TICK_MS / 1000):
            changed = False
            for runtime in self.volumes:
                if runtime.index is None or runtime.readonly:
                    continue
                try:
                    changed |= self._apply_usn(runtime)
                except UsnError:
                    runtime.readonly = True  # 日志失效（被删除 / 重建）
                except OSError:
                    continue
                if runtime.index.needs_compaction:
                    self._save_volume(runtime)
            if changed:
                count = sum(v.index.count for v in self.volumes if v.index is not None)
                volumes = "、".join(f"{v.root[0]}:" for v in self.volumes if v.index)
                self._set(count=count, message=f"{volumes} · {count:,} 项")
                self._bump()

    def _apply_usn(self, runtime: VolumeRuntime) -> bool:
        """读一批 USN 记录并就地更新索引；返回是否真的改动了内容。"""
        index = runtime.index
        assert index is not None
        applied = 0
        with open_volume_handle(runtime.root) as handle:
            for _ in range(USN_CATCHUP_BATCHES):
                next_usn, records = read_journal(
                    handle,
                    index.next_usn,
                    journal_id=index.journal_id,
                    max_records=USN_BATCH,
                )
                if not records:
                    index.next_usn = next_usn
                    break
                applied += self._apply_records(index, records)
                index.next_usn = next_usn
                if len(records) < USN_BATCH:
                    break
        if applied or index.next_usn:
            self._save_state(runtime)
        return applied > 0

    def _catch_up(self, runtime: VolumeRuntime, base: float, span: float) -> None:
        """启动时把关闭期间的变更追平（有上限，剩下的交给增量节拍）。"""
        index = runtime.index
        assert index is not None
        try:
            for _ in range(USN_CATCHUP_BATCHES):
                with open_volume_handle(runtime.root) as handle:
                    next_usn, records = read_journal(
                        handle,
                        index.next_usn,
                        journal_id=index.journal_id,
                        max_records=USN_BATCH,
                    )
                if not records:
                    index.next_usn = next_usn
                    break
                self._apply_records(index, records)
                index.next_usn = next_usn
                self._set(
                    progress=base + span * 0.9,
                    message=f"{runtime.root} 追平索引变更…",
                )
                if len(records) < USN_BATCH:
                    break
            self._save_state(runtime)
        except (UsnError, OSError):
            runtime.readonly = True

    def _apply_records(self, index: VolumeIndex, records: list[UsnRecord]) -> int:
        """把 USN 记录翻译成索引操作（增 / 删 / 改名 / 刷新大小时间）。

        改名在日志里是两条记录（旧名 + 新名），它们都会到达，所以索引侧只要
        「旧名删掉、新名插入」就自然完成改名；同一批里同名同父的创建会互相覆盖。
        """
        applied = 0
        # 同一 frn 的创建/改名记录里，8.3 短名与长名会各来一条：取更长的那个
        best_name: dict[int, UsnRecord] = {}
        for record in records:
            if not _interesting(record):
                continue
            if record.reason & (0x00000100 | 0x00002000):  # CREATE / RENAME_NEW
                current = best_name.get(record.frn)
                if current is None or len(record.name) > len(current.name):
                    best_name[record.frn] = record

        for record in records:
            if not _interesting(record):
                continue
            if record.reason & (0x00000200 | 0x00001000):  # DELETE / RENAME_OLD
                if index.remove(record.parent, record.name):
                    applied += 1
            elif record.frn in best_name:
                if best_name[record.frn] is not record:
                    continue
                size, mtime_code = self._stat(index, record.parent, record.name)
                index.add(
                    record.frn,
                    record.parent,
                    record.name,
                    is_dir=record.is_dir,
                    size=size,
                    mtime_code=mtime_code,
                )
                applied += 1
            else:
                size, mtime_code = self._stat(index, record.parent, record.name)
                if index.touch(
                    record.parent, record.name, size=size, mtime_code=mtime_code
                ):
                    applied += 1
        return applied

    @staticmethod
    def _stat(index: VolumeIndex, parent: int, name: str) -> tuple[int, int]:
        """取 ``(体积, 日期码)``；stat 失败（文件已被删）时给「0 / 现在」，不丢条目。"""
        directory = index.dir_path(parent)
        path = directory + ("" if directory.endswith("\\") else "\\") + name
        try:
            info = os.stat(path)
        except OSError:
            return 0, filetime_to_code(int((time.time() + 11644473600) * 10_000_000))
        return info.st_size, filetime_to_code(
            int((info.st_mtime + 11644473600) * 10_000_000)
        )

    # ------------------------------------------------------------------ 落盘
    def _save_volume(self, runtime: VolumeRuntime) -> None:
        index = runtime.index
        if index is None:
            return
        try:
            os.makedirs(self._dir, exist_ok=True)
            index.save(runtime.path)
            self._save_state(runtime)
        except OSError as exc:
            runtime.error = f"写入索引失败：{exc}"

    def _save_state(self, runtime: VolumeRuntime) -> None:
        index = runtime.index
        if index is None:
            return
        try:
            os.makedirs(self._dir, exist_ok=True)
            binfmt.save_state(
                runtime.path,
                serial=index.serial,
                journal_id=index.journal_id,
                next_usn=index.next_usn,
            )
        except OSError:
            pass

    # ------------------------------------------------------------------ 查询
    def search(
        self, spec: QuerySpec, sort_col: str, desc: bool, offset: int, count: int
    ) -> SearchOutcome:
        """跨卷分页查询。

        Args:
            spec: 查询条件。
            sort_col: 排序列（``name`` / ``size`` / ``mtime`` / ``path``）。
            desc: 是否降序。
            offset: 起始下标。
            count: 一页条数。

        Returns:
            :class:`SearchOutcome`：本次区间的行 + 全量命中数。

        Raises:
            EngineUnavailableError: 索引尚未就绪。
        """
        volumes = [v for v in self.volumes if v.index is not None]
        if not volumes:
            raise EngineUnavailableError(self.status().message or "索引尚未就绪")
        now = time.time()
        window = offset + count
        total = 0
        candidates: list[tuple[object, int, int]] = []
        for ordinal, runtime in enumerate(volumes):
            index = runtime.index
            assert index is not None
            hits = index.match(spec, now)
            matched = index.count if hits is None else len(hits)
            total += matched
            if not matched:
                continue
            # 每个卷只需要「前 offset+count 个」就够全局合并：全局第 N 名不可能
            # 落在某个卷的第 N 名之后。
            page = index.page(hits, sort_col, desc, 0, window)
            for slot in page["slots"]:
                candidates.append((index.sort_key(sort_col, slot), ordinal, slot))
        if not total:
            return SearchOutcome(rows=[], total=0)
        candidates.sort(key=lambda item: item[0], reverse=desc)
        chosen = candidates[offset:window]
        # 一页里的槽位按卷归组，每卷只进一次 rows()（避免逐条加锁 + 重复拼路径）
        grouped: dict[int, array] = {}
        for _key, ordinal, slot in chosen:
            grouped.setdefault(ordinal, array("I")).append(slot)
        rendered = {
            ordinal: volumes[ordinal].index.rows(slots)  # type: ignore[union-attr]
            for ordinal, slots in grouped.items()
        }
        cursor = dict.fromkeys(rendered, 0)
        rows: list[ResultItem] = []
        for _key, ordinal, _slot in chosen:
            index = volumes[ordinal].index
            assert index is not None
            row = rendered[ordinal][cursor[ordinal]]
            cursor[ordinal] += 1
            rows.append(self._to_item(index, row))
        return SearchOutcome(rows=rows, total=total)

    @staticmethod
    def _to_item(index: VolumeIndex, row: VolumeRow) -> ResultItem:
        """把一条命中翻译成界面用的 :class:`ResultItem`。"""
        base = row.dir if row.dir.endswith("\\") else row.dir + "\\"
        moment, date_str = _fmt_dt(row.mtime_code)
        return ResultItem(
            name=row.name,
            path=row.dir,
            full_path=base + row.name,
            size=row.size,
            mtime=moment,
            is_folder=row.is_dir,
            ext=row.ext,
            size_str="" if row.is_dir else _human_size(row.size),
            date_str=date_str,
        )


class MftIndexEngine:
    """``SearchEngine`` 端口实现：自研 MFT 索引 + FRN 树 + 二进制落盘。"""

    version = ENGINE_VERSION

    def __init__(self) -> None:
        env_dir = os.environ.get("CSEARCH_INDEX_DIR")
        index_dir = env_dir or default_index_dir()
        override = [p for p in os.environ.get("CSEARCH_VOLUMES", "").split(";") if p]
        offline = os.environ.get("CSEARCH_OFFLINE", "").strip() in {"1", "true", "yes"}
        self._manager = IndexManager(index_dir, volumes=override or None, offline=offline)
        self._manager.start()

    # ------------------------------------------------------------------ 状态
    @property
    def available(self) -> bool:
        return self._manager.status().available

    @property
    def error_message(self) -> str:
        return self._manager.status().message

    @property
    def generation(self) -> int:
        return self._manager.generation

    def check_status(self) -> EngineStatus:
        return self._manager.status()

    def retry(self) -> None:
        self._manager.retry()

    def stop(self) -> None:
        self._manager.stop()

    # ------------------------------------------------------------------ 查询
    @staticmethod
    def build_query(
        keyword: str,
        category: str,
        time_range: str,
        size_range: str,
        regex: bool = False,
    ) -> QuerySpec:
        return QuerySpec(
            keyword=keyword.strip(),
            category=category,
            time_range=time_range,
            size_range=size_range,
            regex=regex,
        )

    def search(
        self, spec: QuerySpec, sort_col: str, desc: bool, offset: int = 0, count: int = 200
    ) -> SearchOutcome:
        status = self._manager.status()
        if not status.ready:
            raise EngineUnavailableError(status.message or "索引尚未就绪")
        try:
            return self._manager.search(spec, sort_col, desc, offset, count)
        except Exception as exc:
            raise EngineUnavailableError(f"索引查询失败：{exc}") from exc