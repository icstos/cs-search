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
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache

from csearch.infra.mftidx import binfmt, winvol
from csearch.infra.mftidx.codec import code_to_seconds, filetime_to_code
from csearch.infra.thread_priority import lower_current_thread_priority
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
    create_journal,
    open_volume_handle,
    query_journal,
    read_journal,
)
from csearch.infra.mftidx.volume import VolumeIndex, VolumeRow
from csearch.models.constants import (
    INDEX_FILE_SUFFIX,
    INDEX_REFRESH_TICK_MS,
    default_index_dir,
    human_size,
)
from csearch.models.entities import EngineStatus, QuerySpec, ResultItem, SearchOutcome
from csearch.models.errors import EngineUnavailableError
from csearch.models.querypath import split_path_prefix

#: 变更监听回调：``(卷根, 变化的文件 FRN 集合, 是否需整卷复核)``。
#: 内容索引引擎用它做「目录监听」——USN 增量应用完一批就通知，消费端自己防抖。
#: 回调在索引增量线程上执行，必须很快（只入队 + 唤醒），且不能向外抛异常。
ChangeListener = Callable[[str, frozenset[int], bool], None]


@dataclass(frozen=True)
class VolumeHandle:
    """一个就绪卷的只读句柄（内容索引引擎用：卷根 + 内存索引）。"""

    root: str
    index: VolumeIndex

#: 单次增量节拍最多应用的 USN 记录数（超出部分留给下一拍，游标会精确回退）
USN_BATCH = 8000

#: 追赶积压时单拍最多读取的批次数。系统性繁忙时日志每秒会长几千到几万条，
#: 8 批（3.2 万条）在积压量大时要二十多拍才能追平，期间新建的文件只能排在队尾 ——
#: 用户就会觉得「刚建的文件搜不到」。提到 24 批（约 19 万条/拍）后，积压基本一拍追平。
USN_CATCHUP_BATCHES = 24

#: 单拍追赶的时间预算（秒）：超过就交出 CPU，下一拍继续（避免长撮暂停阻塞落盘）
USN_CATCHUP_BUDGET = 1.5


#: 「积压已追平」的判定阈值（USN 字节数，约几百条记录）。留着这个松弛量是为了
#: 避免和系统正在写入的记录较劲。
USN_PENDING_SLACK = 65_536

#: 索引最长的落盘间隔（秒）：内存里的增量只在落盘后才会被写入索引头游标，
#: 这个间隔决定了「异常退出后需要回放的 USN 量」，也限制了崩溃丢失的窗口。
SAVE_INTERVAL_SECONDS = 120.0

#: 引擎标识（状态栏展示用）
ENGINE_VERSION = "mftidx 1.1"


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


def _short_alias_like(name: str) -> bool:
    """名字是否像 DOS 8.3 短名别名（全大写/数字、带 ``~N``、主干≤8 字符、扩展名≤3）。

    用于同一 frn、同父目录的一次命名操作里，在「长名 + 8.3 短名」两条 CREATE /
    RENAME_NEW 之间挑长名。不能只比字符串长度：短名别名（如 ``FINAL~1.TXT``）
    可能比正式名（``final.txt``）还长。
    """
    stem, dot, ext = name.partition(".")
    if "~" not in stem or len(stem) > 8 or len(ext) > 3:
        return False
    if dot and not ext:
        return False
    return name == name.upper() and not any(ch.isspace() for ch in name)


def _name_rank(name: str) -> tuple[bool, int]:
    """一次命名操作内候选名字的优先级：普通名优先于 8.3 短名，同级取更长者。"""
    return (not _short_alias_like(name), len(name))


def _human_size(size: int) -> str:
    """字节数 → 人类可读体积（空 / 0 不显示）。"""
    return human_size(size)


@lru_cache(maxsize=8192)
def _fmt_dt(code: int) -> tuple[datetime | None, str]:
    """27 位日期码 → ``(datetime, 文本)``；未知时间返回 ``(None, "")``。

    按日期码缓存：一页 200 条 / 同步重查几千条里，大量条目落在同一分钟（解压 / 安装
    / 批量写入的文件时间几乎相同），而 ``strftime`` 是单行格式化里最贵的一步
    （5000 行实测 11ms）。日期码只能取到分钟，字符串永不因外部变化而失效，可以
    直接缓存（上限 8192 条，超过只淘汰最旧）。
    """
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
    #: 上次把索引写盘的时刻（monotonic）；游标与内容都只在写盘时前进
    last_save: float = 0.0
    #: 还有「关闭期间的积压」没追平：增量循环据此连续追赶（不停在 0.4s 节拍上）
    pending: bool = False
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
        #: 变更监听器（内容索引引擎订阅；在增量线程上被回调）
        self._listeners: list[ChangeListener] = []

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

    # ------------------------------------------------------------------ 变更监听
    def subscribe(self, listener: ChangeListener) -> None:
        """登记变更监听器（内容索引引擎在组合根里订阅）。"""
        with self._lock:
            self._listeners.append(listener)

    def _notify(self, root: str, changed: set[int] | frozenset[int], rescan: bool) -> None:
        """把一批变更推给监听器。

        监听器抛异常绝不能打断索引增量线程（否则 USN 游标会停住，整个索引不再更新）——
        这里统一收口。
        """
        if not changed and not rescan:
            return
        with self._lock:
            listeners = tuple(self._listeners)
        if not listeners:
            return
        payload = changed if isinstance(changed, frozenset) else frozenset(changed)
        for listener in listeners:
            try:
                listener(root, payload, rescan)
            except Exception:  # noqa: BLE001 —— 监听方自己的问题，不能拖垮增量线程
                pass

    # ------------------------------------------------------------------ 启动
    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="csearch-index", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        for vol in self.volumes:
            # 只读卷（当前进程没卷句柄权限）：内存里的索引与磁盘完全一致，不需要回写 ——
            # 回写反而会在「提权重启」时与同时起步的提权子进程抢同一个索引文件
            if vol.index is not None and not vol.readonly:
                self._save_volume(vol)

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
        # 后台索引线程降到「低于正常」：全量建库 / 追赶积压时优先让前台程序与
        # 本进程 UI 线程拿到 CPU（Windows 调度器按优先级分配时间片）。
        lower_current_thread_priority()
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
        """把「当前已就绪的卷」汇总成状态（多卷时可在中途先给一次就绪）。

        只读（没有管理员权限、拿不到卷句柄）时**必须显式暴露出来**：这时索引能搜，
        但完全不会跟随外部变更 —— 新建的文件永远不出现。以前这里只加一个「（只读）」
        后缀，用户以为软件坏了。现在把 ``action`` 置成 ``elevate``，界面据此给出
        「以管理员重启」入口（:func:`Controller.relaunch_elevated`）。
        """
        live = [v for v in self.volumes if v.index is not None]
        count = sum(v.index.count for v in live)  # type: ignore[union-attr]
        volumes = "、".join(f"{v.root[0]}:" for v in live)
        readonly = bool(live) and all(v.readonly for v in live)
        self._set(
            ready=True,
            message=(
                f"{volumes} · {count:,} 项（只读：新增文件需管理员权限才能同步）"
                if readonly
                else f"{volumes} · {count:,} 项"
            ),
            progress=1.0,
            action="elevate" if readonly else "",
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
            # 游标只认索引头里的 next_usn：它和索引内容在同一次写盘里落定，天然一致。
            # （早先另存一个 .cstate 边车，增量只改内存却把边车游标推前进，重启后
            #  那段时间的变更就永久丢失 —— 真机上表现为「某个新目录连同子文件全部
            #  消失、子文件路径退化成盘符根」。已删除该边车。）
            try:
                runtime.index = VolumeIndex.from_payload(root, payload)
            except (ValueError, IndexError):
                runtime.index = None
                usable = False
            else:
                runtime.journal_id = payload.journal_id
                runtime.journal = journal
                runtime.readonly = journal is None
                # 追平「关闭期间的变更」**不在这里阻塞**：索引本身已经可用，先让界面
                # 能搜（积压几十万条时干等十几秒才出结果，体验上就是「搜不到」）；
                # 追平交给增量循环 —— 它对 pending 卷连续追赶，追完再回 0.4s 节拍。
                runtime.pending = journal is not None
                self._add_volume(runtime)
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
        # 新就绪的卷 → 让内容索引做一次整卷对齐（加载已有索引 / 全量重建都走这里）
        self._notify(runtime.root, frozenset(), True)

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
        """增量节拍：常态每 ``INDEX_REFRESH_TICK_MS`` 一拍；**有积压时不停顿连续追**。

        为什么分开（改前先读）：启动时索引可能落后几十分钟的变更（几十万条 USN），
        如果还按 0.4s 一拍、每拍 1.5s 预算地追，用户会觉得「新文件半天搜不到」。
        所以只要还有 ``pending``（启动积压没追完）就立刻进入下一拍，把积压尽快消化完。
        """
        while True:
            busy = False
            changed = False
            status_dirty = False
            for runtime in self.volumes:
                if runtime.index is None or runtime.readonly:
                    continue
                try:
                    changed |= self._apply_usn(runtime)
                except UsnError:
                    # 游标失效（日志被覆盖 / 被重建）：不能当「只读」处理（那是权限问题，
                    # 提权也修不好 —— 用户看到的「提权刷新失效」就是这个）。
                    # read_journal 的契约写明：这种情况调用方必须全量重建该卷。
                    if self._recover_usn(runtime):
                        status_dirty = True
                        changed = True
                    continue
                except OSError:
                    # 卷暂时读不了（被卸载 / 设备忙）：不要因 pending 保持连续追赶
                    # 而空转（否则每拍立即重试会把一个核吃满），回到正常节拍
                    runtime.pending = False
                    continue
                if runtime.pending:
                    busy = True
                if runtime.index.needs_compaction or (
                    changed and time.monotonic() - runtime.last_save > SAVE_INTERVAL_SECONDS
                ):
                    self._save_volume(runtime)
            if changed or status_dirty:
                self._publish_ready()
                self._bump()
            # 还在消化启动积压 → 不歇，立刻追下一拍（CPU 只在积压期间短暂吃满）
            if busy:
                if self._stop.is_set():
                    return
                continue
            if self._stop.wait(INDEX_REFRESH_TICK_MS / 1000):
                return

    def _recover_usn(self, runtime: VolumeRuntime) -> bool:
        """USN 游标失效 → 用 ``$MFT`` 全量重建该卷（而不是退回只读）。

        典型场景正是「提权刷新」：非管理员运行时索引用不了 USN，游标停在落盘时刻；
        过一阵以管理员重启，游标已经落后到日志被覆盖（``read_journal`` 报
        ``UsnError``：起始 USN 早于日志最旧记录）。旧实现把 ``UsnError`` 当成「日志
        失效 → ``readonly``」，于是**提权后的新进程仍然显示「只读 · 提权刷新」**，
        怎么点都回不到可增量状态。日志被重建（journal id 变了）同理。

        重建后 ``next_usn`` / ``journal_id`` 都取当下值，增量从此恢复；日志真没了
        （查询失败且重建也失败）才是真只读。

        Args:
            runtime: USN 读取报错的卷。

        Returns:
            True 表示该卷状态发生了变化（重建成功，或只能退回只读）—— 调用方需重发布状态。
        """
        root = runtime.root
        try:
            with open_volume_handle(root) as handle:
                try:
                    journal = query_journal(handle)
                except UsnError:
                    # 日志被删除：重建一个空日志（之后靠全量重建补上内容）
                    create_journal(handle)
                    journal = query_journal(handle)
        except (UsnError, OSError):
            runtime.readonly = True  # 连日志都拿不到：真只读（界面给出提权引导）
            return True
        if self._stop.is_set():
            return False
        self._set(ready=False, message=f"USN 游标已失效，正在重建 {root} 索引…", progress=0.0)
        ok = self._build_volume(runtime, journal, base=0.0, span=1.0)
        if not ok:
            runtime.readonly = True
        return True

    def _apply_usn(self, runtime: VolumeRuntime) -> bool:
        """读一批 USN 记录并就地更新索引；返回是否真的改动了内容。

        启动积压是否已追平也在**同一个卷句柄**上顺带判断（旧实现每拍先另开
        一次句柄查日志，追赶期间每拍两次 CreateFile/DeviceIoControl；合并后只有一次）。
        """
        index = runtime.index
        assert index is not None
        applied = 0
        changed: set[int] = set()
        rescan = False
        deadline = time.monotonic() + USN_CATCHUP_BUDGET
        with open_volume_handle(runtime.root) as handle:
            for _ in range(USN_CATCHUP_BATCHES):
                if time.monotonic() > deadline:
                    break
                next_usn, records = read_journal(
                    handle,
                    index.next_usn,
                    journal_id=index.journal_id,
                    max_records=USN_BATCH,
                )
                if not records:
                    index.next_usn = next_usn
                    break
                batch_applied, batch_changed, batch_rescan = self._apply_records(index, records)
                applied += batch_applied
                changed |= batch_changed
                rescan |= batch_rescan
                index.next_usn = next_usn
                if len(records) < USN_BATCH:
                    break
            if runtime.pending:
                runtime.pending = not self._pending_behind(handle, index)
        self._notify(runtime.root, changed, rescan)
        return applied > 0

    @staticmethod
    def _pending_behind(handle: int, index: VolumeIndex) -> bool:
        """启动积压是否仍未追平（复用已打开的卷句柄；查询失败按已追平处理）。"""
        try:
            live = query_journal(handle)
        except (UsnError, OSError):
            return False
        return live.next_usn - index.next_usn > USN_PENDING_SLACK

    def _apply_records(
        self, index: VolumeIndex, records: list[UsnRecord]
    ) -> tuple[int, set[int], bool]:
        """把 USN 记录翻译成索引操作（增 / 删 / 改名 / 刷新大小时间）。

        改名在日志里是两条记录（旧名 + 新名），它们都会到达，所以索引侧只要
        「旧名删掉、新名插入」就自然完成改名；同一批里同名同父的创建会互相覆盖。

        8.3 短名与长名会各来一条 CREATE / RENAME_NEW（同 frn、同父、中间没有
        OLD/DELETE）：这是**同一次命名操作**的两条记录，只保留名字更长的那个。
        不能在整批开始前给每个 FRN 全局挑一个最长名字 —— 那样「先创建成长名字、
        同批里又改名成短名字」时，RENAME_NEW 会被当成重复记录跳过，RENAME_OLD
        又把刚插入的长名字删掉，文件/目录就从索引里彻底消失（目录丢失还会让它
        的子项路径断链，显示成不存在或缺失层级的路径）。所以这里按日志顺序处理，
        只对「同一次命名操作里相邻出现」的短名前缀做去重，遇到 OLD/DELETE 就重置。

        Returns:
            ``(应用条数, 变化的文件 FRN 集合, 是否需整卷复核)``。目录事件不改
            FRN 语义但会改变「子树里有哪些文件」（如文件夹整体移入内容文件夹），
            故只置 ``rescan`` 标志，由内容索引做一次整卷对齐。
        """
        applied = 0
        changed: set[int] = set()
        rescan = False
        # frn → 本次批次里最近一次已应用的 (父 FRN, 名字)：只用于合并同一次
        # 命名操作的 8.3 短名/长名重复记录，遇到删除/改名旧名记录就清掉。
        naming: dict[int, tuple[int, str]] = {}

        def _mark(record: UsnRecord) -> None:
            nonlocal rescan
            if record.is_dir:
                rescan = True
            else:
                changed.add(record.frn)

        for record in records:
            if not _interesting(record):
                continue
            if record.reason & (0x00000200 | 0x00001000):  # DELETE / RENAME_OLD
                naming.pop(record.frn, None)
                if index.remove(record.parent, record.name):
                    applied += 1
                    _mark(record)
                continue
            if record.reason & (0x00000100 | 0x00002000):  # CREATE / RENAME_NEW
                previous = naming.get(record.frn)
                if previous is not None and previous[0] == record.parent:
                    if _name_rank(record.name) <= _name_rank(previous[1]):
                        # 同一次命名操作里的较短名字（8.3 别名）：忽略
                        continue
                    # 较短名字先到、长名字后到：撤掉刚插入的短名再写入长名
                    index.remove(record.parent, previous[1])
                size, mtime_code = self._stat(index, record.parent, record.name)
                index.add(
                    record.frn,
                    record.parent,
                    record.name,
                    is_dir=record.is_dir,
                    size=size,
                    mtime_code=mtime_code,
                )
                naming[record.frn] = (record.parent, record.name)
                applied += 1
                _mark(record)
                continue
            size, mtime_code = self._stat(index, record.parent, record.name)
            if index.touch(
                record.parent, record.name, size=size, mtime_code=mtime_code
            ):
                applied += 1
                _mark(record)
        return applied, changed, rescan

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
            runtime.last_save = time.monotonic()
        except OSError as exc:
            runtime.error = f"写入索引失败：{exc}"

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
        if len(volumes) == 1:
            # 单卷（常见：只挂了一块 NTFS 盘）：无需跨卷合并，直接按页取槽位，
            # 省掉每个候选重算 sort_key + 再排序（同步重查 5000 条时约 5ms）。
            index = volumes[0].index
            assert index is not None
            hits = index.match(spec, now)
            total = index.count if hits is None else len(hits)
            if not total:
                return SearchOutcome(rows=[], total=0)
            slots = index.page(hits, sort_col, desc, offset, count)["slots"]
            return SearchOutcome(
                rows=[self._to_item(index, row) for row in index.rows(slots)],
                total=total,
            )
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
        return to_result_item(index, row)


def to_result_item(index: VolumeIndex, row: VolumeRow) -> ResultItem:
    """把一条命中翻译成界面用的 :class:`ResultItem`（文件名搜索与内容搜索共用）。"""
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

    # ------------------------------------------------------------------ 内容索引支持
    def content_volumes(self) -> list[VolumeHandle]:
        """就绪卷的只读句柄（供内容索引引擎拉候选文档 / 回查 FRN 元数据）。"""
        handles: list[VolumeHandle] = []
        for runtime in self._manager.volumes:
            if runtime.index is not None:
                handles.append(VolumeHandle(runtime.root, runtime.index))
        return handles

    def subscribe_changes(self, listener: ChangeListener) -> None:
        """订阅 FRN 索引变更（USN 增量应用后回调，内容索引据此做增量更新）。"""
        self._manager.subscribe(listener)

    # ------------------------------------------------------------------ 查询
    @staticmethod
    def build_query(
        keyword: str,
        category: str,
        time_range: str,
        size_range: str,
        regex: bool = False,
        exclude: tuple[str, ...] = (),
        scope: str = "name",
    ) -> QuerySpec:
        # 搜索框开头的绝对路径 = 路径限定（只在那个目录子树里搜），剩余部分是关键词。
        # 正则/精确/前缀等匹配语法都在剩余关键词上生效，互不影响。
        path, keyword = split_path_prefix(keyword)
        return QuerySpec(
            keyword=keyword,
            category=category,
            time_range=time_range,
            size_range=size_range,
            regex=regex,
            exclude=tuple(exclude),
            scope=scope,
            path=path,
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