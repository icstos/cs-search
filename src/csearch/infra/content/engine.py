"""内容索引引擎（``ContentEngine`` 端口实现）：FRN 文件名索引之上的文本内容倒排。

**ID 复用**：文档唯一 ID 就是 NTFS FRN（卷内唯一）。内容索引只存「FRN + 倒排 +
变更基线」；搜索命中后拿 FRN 回 ``MftIndexEngine`` 的文件名索引取路径 / 大小 /
修改时间 —— 完整路径在磁盘上仍然只有文件名索引存的那一份。

**分层**（对外只有本门面，内部各层可单独替换）::

    selector（筛选层） → textio（解码） → tokenizer（分词） → index（倒排，内存）
        → store（.csctx 持久化）      watcher（变更汇流 + 防抖）

**线程模型**（改前先读）：

* 一个后台线程 ``csearch-content`` 做所有写：启动对齐 → 增量 → 定时落盘 → 退出落盘；
* FRN 索引的 USN 线程应用完一批变更后回调 :meth:`_on_catalog_change` —— 只入队 +
  唤醒（:class:`ChangeWatcher`），**不做任何 IO**，所以不会拖慢文件名索引 0.4s 的
  增量节拍；目录事件（新建 / 改名 / 删除文件夹）升级为整卷对齐（子树里的文件变了）；
* 搜索在调用方线程（service 层 ``asyncio.to_thread``）读内存倒排；与后台写的并发
  由每个 :class:`ContentIndex` 的 RLock 保护（临界区是纯内存操作，毫秒级）。

**增量优先**：启动只读磁盘上的 ``.csctx``，再拿 FRN 索引的候选集与文档基线（日期码 +
体积）比对 —— 只对「新增 / 改动 / 已删除」的文档动手，不重建全量。

**按需恢复（改前先读）**：内容线程与 FRN 索引线程同时起步，内容线程第一次扫卷时
``.csidx`` 往往还在后台加载（``volumes()`` 为空）。持久化索引的恢复收敛到
:meth:`ContentIndexEngine._index_for`：无论卷何时就绪，第一次需要某卷的索引时先尝试
从 ``.csctx`` 读盘（每卷每序列号只读一次），磁盘上没有有效索引才从空索引开始。这样
重启后只要文档基线没变就不读盘、不分词；单文件上限变化也只重算受影响文档。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from array import array
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import replace

from csearch.infra.content import store, textio, tokenizer
from csearch.infra.content.index import STAMP_MASK, ContentIndex
from csearch.infra.content.selector import Candidate, DocumentSelector, TextDoc
from csearch.infra.content.snippets import find_matches
from csearch.infra.content.watcher import ChangeWatcher, Work
from csearch.infra.mftidx.engine import MftIndexEngine, VolumeHandle, to_result_item
from csearch.infra.thread_priority import lower_current_thread_priority
from csearch.models.constants import (
    CONTENT_DEBOUNCE_SECONDS,
    CONTENT_FLUSH_SECONDS,
    CONTENT_INDEX_SUFFIX,
    CONTENT_MAX_FILE_MB,
    CONTENT_READ_LIMIT,
    SNIPPET_SCAN_BYTES,
    clean_folders,
    default_index_dir,
)
from csearch.models.entities import ContentStatus, MatchCard, QuerySpec, ResultItem, SearchOutcome

logger = logging.getLogger(__name__)

#: 引擎标识（设置 / 状态展示用）
ENGINE_VERSION = "content-index 1.0"

#: 单文件体积上限的可配范围（MB）
_MAX_FILE_MB_LIMIT = 2048
#: 进度刷新步长（每处理这么多文档检查一次是否该更新状态）
_PROGRESS_STEP = 25
#: 进度状态最小刷新间隔（秒）：进度条无需 60Hz，避免高频 replace 状态对象 + 界面重算
_PROGRESS_MIN_INTERVAL = 0.15
#: 内容索引后台线程的协作节拍：连续工作超过这么长时间就让出一小口气，
#: 避免首次全量对齐 / 大批量重索引时把 CPU 与磁盘吃满、拖慢前台程序
_INDEX_SLICE_SECONDS = 0.008
_INDEX_BREATH_SECONDS = 0.002
#: 命中卡片缓存条数（翻页 / 换排序 / 重复搜索同一条件时免去重复读盘 + 正则扫描）
_SNIPPET_CACHE_SIZE = 1024


def _clamp_file_mb(value: int) -> int:
    """把「单文件上限 MB」夹到合法范围（1 ~ 2048：上限保证体积能装进 32 位基线与 varint）"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = CONTENT_MAX_FILE_MB
    return max(1, min(_MAX_FILE_MB_LIMIT, number))


class ContentIndexEngine:
    """``ContentEngine`` 端口实现（见 ``csearch.models.ports``）。"""

    version = ENGINE_VERSION

    def __init__(
        self,
        catalog: MftIndexEngine,
        *,
        index_dir: str | None = None,
        folders: Iterable[str] = (),
        max_file_mb: int = CONTENT_MAX_FILE_MB,
        flush_seconds: int = CONTENT_FLUSH_SECONDS,
    ) -> None:
        """初始化并启动后台工作线程。

        Args:
            catalog: FRN 文件名索引引擎（提供候选文档 / FRN 元数据 / USN 变更通知）。
            index_dir: 内容索引目录（与文件名索引同目录）；``None`` 取默认目录。
            folders: 内容文件夹（规范化去重后生效）。
            max_file_mb: 单文件体积上限（MB），超过则跳过。
            flush_seconds: 增量落盘间隔（秒）；0 = 只在退出时统一落盘。
        """
        self._catalog = catalog
        self._selector = DocumentSelector(catalog)
        self._dir = (
            index_dir or os.environ.get("CSEARCH_INDEX_DIR") or default_index_dir()
        )
        self._max_file_mb = _clamp_file_mb(max_file_mb)
        self._max_bytes = self._max_file_mb << 20
        self._flush_seconds = max(0, int(flush_seconds))
        self._folders: tuple[str, ...] = tuple(clean_folders(folders))

        self._lock = threading.RLock()
        #: 卷根 → 内容索引（内存态）
        self._indexes: dict[str, ContentIndex] = {}
        #: 已完成「与当前范围对齐」的卷根（全部就绪卷都在里面 → ready）
        self._reconciled: set[str] = set()
        #: 范围版本：configure 改范围就 +1；旧版本的整卷对齐结果不再计入 reconciled
        self._scope_epoch = 0
        #: 有改动尚未落盘的卷根
        self._dirty: set[str] = set()
        #: 卷根 → 已落盘的索引文件体积
        self._sizes: dict[str, int] = {}
        self._generation = 0
        self._last_save = time.monotonic()
        #: 最近一次整卷对齐的耗时（毫秒）——构建统计之一
        self._last_align_ms = 0.0
        #: 内容搜索缓存（改前先读）：翻页 / 滚动加载 / 切换排序列都拿同一个条件重查，
        #: 没有缓存的话每加载一页都要把倒排求交 + 过滤 + 排序整轮重做（大索引时
        #: 几十到上百毫秒）。键里带内容代次 + 文件名索引代次 + 当日日期，任何
        #: 改动（新增 / 修改 / 删除 / 改名 / 路径变化）都会使缓存自然失效。
        #: ``_hit_cache``：条件 → 未排序的全量命中；``_sorted_cache``：条件+排序 → 全序。
        self._hit_cache: dict[
            tuple, list[tuple[VolumeHandle, int, int, int]]
        ] = {}
        self._sorted_cache: dict[
            tuple, list[tuple[VolumeHandle, int, int, int]]
        ] = {}
        #: 命中卡片 LRU 缓存：键 = (完整路径, mtime, size, 词条元组)。
        #: 内容搜索每页最多 200 篇文档，旧实现每次翻页 / 换排序 / 重查都重新读盘
        #: （每篇最多 128KB）并重新解码 + 正则扫描；文档没变时直接复用上次结果。
        self._snippet_cache: OrderedDict[
            tuple, tuple[MatchCard, ...]
        ] = OrderedDict()
        self._snippet_lock = threading.Lock()
        self._last_progress_at = 0.0
        # 状态（对外只读快照；任何字段变化整体替换，便于界面值比较）
        self._building = False
        self._incremental = False
        self._progress = -1.0
        self._progress_text = ""
        self._status = ContentStatus(available=True, message="正在准备内容索引…")

        self._stop = threading.Event()
        self._watcher = ChangeWatcher()
        catalog.subscribe_changes(self._on_catalog_change)
        self._thread = threading.Thread(
            target=self._run, name="csearch-content", daemon=True
        )
        self._thread.start()

    # ================================================================== 对外接口
    def check_status(self) -> ContentStatus:
        """当前状态快照（纯内存读取，可在任意线程调用）。"""
        return self._status

    def configure(
        self,
        folders: tuple[str, ...],
        *,
        max_file_mb: int,
        flush_seconds: int,
    ) -> None:
        """设定内容文件夹与索引选项（幂等；变了才通知工作线程重新对齐）。"""
        clean = tuple(clean_folders(folders))
        mb = _clamp_file_mb(max_file_mb)
        seconds = max(0, int(flush_seconds))
        with self._lock:
            if (
                clean == self._folders
                and mb == self._max_file_mb
                and seconds == self._flush_seconds
            ):
                return
            scope_changed = (
                clean != self._folders or mb != self._max_file_mb
            )
            self._folders = clean
            self._max_file_mb = mb
            self._max_bytes = mb << 20
            self._flush_seconds = seconds
            if scope_changed:
                self._scope_epoch += 1
                self._reconciled.clear()
        if scope_changed:
            self._sync_status()
            self._watcher.request("scope")
        else:
            self._watcher.request("flush")  # 只改落盘间隔：唤醒定时器，不触发对齐

    def rebuild(self) -> None:
        """丢弃现有内容索引并在后台重建（设置里的「重建内容索引」）。"""
        self._watcher.request("rebuild")

    def stop(self) -> None:
        """停止后台线程并落盘（退出时调用；等线程把最后的改动写完）。"""
        if self._stop.is_set():
            return
        self._stop.set()
        self._watcher.close()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=8.0)

    # ================================================================== 状态
    def _sync_status(self) -> None:
        """按当前内存态重算状态快照（值相等时保持同一对象）。"""
        with self._lock:
            docs = sum(index.doc_count for index in self._indexes.values())
            terms = sum(index.term_count for index in self._indexes.values())
            postings = sum(index.posting_count for index in self._indexes.values())
            live = [handle.root for handle in self._selector.volumes()]
            ready = (
                bool(self._folders)
                and bool(live)
                and not self._building
                and all(root in self._reconciled for root in live)
            )
            if self._building:
                message = self._progress_text or "正在对齐内容索引…"
            elif not self._folders:
                message = "尚未设置内容搜索文件夹"
            elif not live:
                message = "等待文件名索引就绪…"
            elif not ready:
                message = "正在对齐内容索引…"
            else:
                message = f"{len(live)} 个卷 · {docs:,} 个文档 · {terms:,} 个词条"
            status = replace(
                self._status,
                ready=ready,
                building=self._building,
                incremental=self._incremental and self._building,
                progress=self._progress if self._building else -1.0,
                docs=docs,
                terms=terms,
                postings=postings,
                size_bytes=sum(self._sizes.values()),
                elapsed_ms=self._last_align_ms,
                generation=self._generation,
                message=message,
                error="",
            )
            if status != self._status:
                self._status = status

    def _set_progress(self, progress: float, text: str) -> None:
        now = time.monotonic()
        with self._lock:
            self._building = True
            self._progress = max(0.0, min(1.0, progress))
            self._progress_text = text
        # 进度节流：进度条不需要高频刷新，状态对象 replace + 界面订阅通知都有成本
        if progress < 1.0 and now - self._last_progress_at < _PROGRESS_MIN_INTERVAL:
            return
        self._last_progress_at = now
        self._sync_status()

    def _end_building(self) -> None:
        with self._lock:
            self._building = False
            self._incremental = False
            self._progress = -1.0
            self._progress_text = ""
            self._last_progress_at = 0.0
        self._sync_status()

    def _mark_dirty(self, root: str) -> None:
        """记一笔「该卷内容变了」：待落盘 + 内容代次 +1（界面据此静默刷新当前页）。"""
        with self._lock:
            self._dirty.add(root)
            self._generation += 1
        self._sync_status()

    # ================================================================== 变更入口
    def _on_catalog_change(self, root: str, frns: frozenset[int], rescan: bool) -> None:
        """FRN 索引的 USN 回调（跑在增量线程上）：只入队 + 唤醒，绝不做 IO。"""
        if not self._folders:
            # 没配内容文件夹：任何变更都不用理（以后配上时 configure 会请求整卷对齐）
            return
        if rescan:
            # 目录事件 / 新卷就绪 / 整卷重建：子树里的文件集合可能变了 → 整卷对齐
            self._watcher.push(root, rescan=True)
        elif frns:
            self._watcher.push(root, frns)

    # ================================================================== 后台线程
    def _run(self) -> None:
        # 后台内容索引线程降到「低于正常」：全量对齐时优先让前台程序与 UI 线程
        lower_current_thread_priority()
        try:
            self._load_existing()
            while not self._stop.is_set():
                work = self._watcher.take(self._flush_timeout(), CONTENT_DEBOUNCE_SECONDS)
                if self._stop.is_set():
                    break
                if work.empty():
                    self._flush_if_due()  # 超时醒来：看看是否到落盘时间
                    continue
                self._handle(work)
                self._flush_if_due()
                if work.closed:
                    break
        except Exception as exc:  # noqa: BLE001 —— 后台线程不能把异常抛给界面
            logger.exception("内容索引线程异常")
            with self._lock:
                self._building = False
                self._status = replace(
                    self._status,
                    error=str(exc),
                    building=False,
                    message=f"内容索引出错：{exc}",
                )
        finally:
            self._flush(force=True)

    def _flush_timeout(self) -> float | None:
        """:meth:`ChangeWatcher.take` 的等待上限：有未落盘改动就等到落盘时刻。"""
        if self._flush_seconds <= 0:
            return None
        with self._lock:
            if not self._dirty:
                return None
        due = self._last_save + self._flush_seconds - time.monotonic()
        return max(0.0, due)

    # ================================================================== 启动加载
    def _load_existing(self) -> None:
        """启动预热：对此刻已就绪的卷恢复持久化索引并对齐。

        晚到的卷（FRN 索引还在后台加载）由卷就绪后的整卷对齐调用 :meth:`_index_for`
        按需恢复；磁盘上没有有效索引时才从空索引开始建。
        """
        handles = self._selector.volumes()
        for handle in handles:
            self._index_for(handle)
        self._sync_status()
        if handles:
            self._reconcile_roots([handle.root for handle in handles])
            # 启动对齐（新增 / 改动 / 删除）后的结果立即落盘：下次启动不再重做
            self._flush(force=True)

    def _index_for(self, handle: VolumeHandle) -> ContentIndex:
        """取某卷的内容索引（仅在内容线程调用）：内存没有就尝试恢复 ``.csctx``。

        为什么按需恢复（改前先读）：内容线程第一次跑 :meth:`_load_existing` 时
        ``.csidx`` 往往还没加载完（``volumes()`` 为空）。旧实现在卷就绪后的整卷
        对齐里直接 new 一个空索引，于是每次启动都全量重读所有文档。这里把持久化
        恢复收敛成唯一入口：每卷每序列号只读一次盘；缺失 / 版本不符 / 损坏 / 卷序列号
        变了才从空索引开始（首次建库）。单文件上限变化只重算受影响的文档。

        Args:
            handle: 已就绪的文件名索引卷句柄。

        Returns:
            该卷的内容索引（已挂进内存表；调用方可直接读写）。
        """
        root = handle.root
        serial = handle.index.serial
        with self._lock:
            existing = self._indexes.get(root)
        if existing is not None and existing.serial == serial:
            if self._adopt_limit(existing):  # 运行期改了单文件上限：只让对齐重算受影响文档
                self._mark_dirty(root)
            return existing
        path = self._index_path(root, serial)
        restored = store.load(path, root)
        if restored is not None and restored.serial not in (0, serial):
            restored = None  # 卷序列号变了（换盘 / 重格式化）：旧内容索引作废
        if restored is None:
            index = ContentIndex(root, serial, max_file_mb=self._max_file_mb)
            size = 0
        else:
            index = restored
            index.serial = serial
            try:
                size = os.path.getsize(path)
            except OSError:
                size = 0
        limit_changed = self._adopt_limit(index)
        with self._lock:
            existing = self._indexes.get(root)
            if existing is not None and existing.serial == serial:
                return existing
            self._indexes[root] = index
            self._sizes[root] = size
        if limit_changed:
            self._mark_dirty(root)
        return index

    def _adopt_limit(self, index: ContentIndex) -> bool:
        """单文件上限与索引记录不一致 → 只摘除受影响文档的基线，交给对齐重算。

        超过上限的文档要么曾按旧上限读过（调小后应剔除词条），要么曾记过空基线
        （调大后应重新读取）；它们的共同特征是体积大于 ``min(旧上限, 新上限)``，
        上限以内的文档基线 / 词条原样复用。

        Args:
            index: 刚从 ``.csctx`` 恢复（或新建）的单卷内容索引。

        Returns:
            是否发生了上限变化（调用方据此把索引标记为待落盘，写回新上限）。
        """
        old = index.max_file_mb
        new = self._max_file_mb
        if old == new:
            return False
        cutoff = min(old, new) << 20
        index.max_file_mb = new
        for frn, stamp in index.snapshot_docs().items():
            if (stamp & STAMP_MASK) > cutoff:
                index.remove(frn)
        return True

    # ================================================================== 工作处理
    def _handle(self, work: Work) -> None:
        if "rebuild" in work.flags:
            self._reset_indexes()
        if "rebuild" in work.flags or "scope" in work.flags:
            work.rescans.update(handle.root for handle in self._selector.volumes())
        if work.rescans:
            self._reconcile_roots(sorted(work.rescans))
        for root, frns in work.frns.items():
            if root in work.rescans:
                continue
            self._apply_changes(root, frns)
        self._end_building()
        if work.rescans:
            # 全量 / 整卷对齐完成后立刻落盘（「构建完成后写入磁盘」）
            self._flush(force=True)

    def _reset_indexes(self) -> None:
        """丢弃全部内存内容索引（重建前）。"""
        with self._snippet_lock:
            self._snippet_cache.clear()
        for handle in self._selector.volumes():
            with self._lock:
                self._indexes[handle.root] = ContentIndex(
                    handle.root, handle.index.serial, max_file_mb=self._max_file_mb
                )
                self._sizes[handle.root] = 0
                self._reconciled.discard(handle.root)
            self._mark_dirty(handle.root)
            path = self._index_path(handle.root, handle.index.serial)
            try:
                if os.path.exists(path):
                    os.remove(path)
            except OSError:
                pass

    # ------------------------------------------------------------------ 整卷对齐
    def _reconcile_roots(self, roots: list[str]) -> None:
        """把若干卷的内容索引与 FRN 文件名索引对齐（启动刷新 / 范围变化 / 目录结构变化）。

        流程即「全量构建」的通用形式（增量版本）：

        1. 文档筛选层：从 FRN 索引拉出内容文件夹子树下的候选文本文件；
        2. 对比基线：索引里「不在候选里」或「日期码 / 体积变了」的文档 → 摘除；
        3. 候选里「还没有」或「刚被摘除」的文档 → 逐个读内容 → 分词 → 写入倒排；
        4. 结束由调用方落盘并刷新统计。
        """
        volumes = {handle.root: handle for handle in self._selector.volumes()}
        targets = [volumes[root] for root in roots if root in volumes]
        if not targets:
            return
        with self._lock:
            folders = self._folders
            epoch = self._scope_epoch

        started = time.perf_counter()
        plans: list[tuple[VolumeHandle, ContentIndex, list[Candidate]]] = []
        for handle in targets:
            plan = self._plan_volume(handle, folders)
            if plan is not None:
                plans.append(plan)
        total = sum(len(pending) for _, _, pending in plans)
        # 文案区分「首次建库 / 重建」与「重启后的增量追平」，用户一眼知道没在重扫全盘
        incremental = any(index.doc_count > 0 for _, index, _ in plans)
        label = "正在增量更新内容索引" if incremental else "正在索引内容"
        if total:
            with self._lock:
                self._incremental = incremental
            self._set_progress(0.0, f"{label} 0 / {total:,}")
        done = 0
        slice_started = time.monotonic()
        for handle, index, pending in plans:
            for candidate in pending:
                if self._stop.is_set():
                    return  # 退出中：本轮已索引的部分由退出落盘保留，下次启动接着对齐
                doc = self._selector.document(handle, candidate)
                if doc is not None:  # 槽位在扫描后失效（删除 / 改名）：跳过，由后续事件收口
                    self._index_document(index, doc)
                done += 1
                if total and (done % _PROGRESS_STEP == 0 or done == total):
                    self._set_progress(done / total, f"{label} {done:,} / {total:,}")
                slice_started = self._breathe_if_needed(slice_started)
                if self._stop.is_set():
                    return
            with self._lock:
                if epoch == self._scope_epoch:
                    self._reconciled.add(handle.root)
            if pending:
                self._mark_dirty(handle.root)
        with self._lock:
            self._last_align_ms = (time.perf_counter() - started) * 1000
        self._end_building()

    def _breathe_if_needed(self, slice_started: float) -> float:
        """后台索引的协作让步：连续工作超过时间片就让出极短一口气。

        每篇文档处理完调用；未超过 ``_INDEX_SLICE_SECONDS`` 时只做一次单调时钟读取，
        超过后 ``Event.wait`` 休眠 ``_INDEX_BREATH_SECONDS``（可被停止信号立即唤醒）。

        Args:
            slice_started: 本时间片开始时刻（monotonic）。

        Returns:
            下一时间片的开始时刻（让出后重置）。
        """
        now = time.monotonic()
        if now - slice_started < _INDEX_SLICE_SECONDS:
            return slice_started
        self._stop.wait(_INDEX_BREATH_SECONDS)
        return time.monotonic()

    def _plan_volume(
        self, handle: VolumeHandle, folders: tuple[str, ...]
    ) -> tuple[VolumeHandle, ContentIndex, list[Candidate]] | None:
        """单卷对齐计划：摘除过期文档 + 返回需要（重新）索引的候选（不物化路径）。"""
        root = handle.root
        index = self._index_for(handle)
        has_subtree = bool(self._selector.subtree(handle, folders))
        candidates = self._selector.scan(handle, folders) if has_subtree else {}
        stamps = index.snapshot_docs()
        removed = 0
        for frn, stamp in stamps.items():
            meta = candidates.get(frn)
            if meta is None or stamp != meta.stamp:
                if index.remove(frn):
                    removed += 1
        if removed:
            self._mark_dirty(root)
        pending = [
            meta
            for frn, meta in candidates.items()
            if stamps.get(frn) != meta.stamp
        ]
        return handle, index, pending

    def _index_document(self, index: ContentIndex, doc: TextDoc) -> None:
        """读一篇文档 → 分词 → 写入倒排。单文件失败（读不到 / 二进制 / 未知编码）不抛错。

        体积上限语义（与 README / 设置一致）：超过「单文件上限」的文档跳过（记无词条
        基线，避免反复重读）；上限内的文档也只读开头 ``CONTENT_READ_LIMIT``（512KB，
        按行截断）—— 旧实现把上限（默认 10MB）直接当读取长度，单个大文件就要吃掉
        10MB 内存 + 整篇分词，首次对齐时容易拖慢系统。
        """
        if doc.size > self._max_bytes:
            index.add(doc.frn, doc.stamp, {})
            return
        limit = min(self._max_bytes, CONTENT_READ_LIMIT)
        loaded = textio.load_text(doc.path, limit)
        terms: dict[str, int] = tokenizer.tokenize(loaded[0]) if loaded is not None else {}
        index.add(doc.frn, doc.stamp, terms)

    # ------------------------------------------------------------------ 文件级增量
    def _apply_changes(self, root: str, frns: Iterable[int]) -> None:
        """按 FRN 处理一批文件变更：还在范围内且基线变了 → 重索引；不在了 → 摘除。"""
        volumes = {handle.root: handle for handle in self._selector.volumes()}
        handle = volumes.get(root)
        if handle is None:
            return  # 该卷尚未就绪：它的整卷对齐会覆盖这批变更
        index = self._index_for(handle)
        with self._lock:
            folders = self._folders
        subtree = self._selector.subtree(handle, folders)
        changed = 0
        stamps = index.snapshot_docs()
        slice_started = time.monotonic()
        for frn in frns:
            doc = self._selector.locate(handle.index, frn, subtree) if subtree else None
            if doc is None:
                if index.remove(frn):
                    changed += 1
                continue
            if stamps.get(frn) == doc.stamp:
                continue  # 只是属性变更（如被读了一次）：内容基线没变，不重读
            self._index_document(index, doc)
            changed += 1
            slice_started = self._breathe_if_needed(slice_started)
            if self._stop.is_set():
                break
        if changed:
            self._mark_dirty(root)

    # ================================================================== 落盘
    def _index_path(self, root: str, serial: int) -> str:
        letter = root[0].upper()
        return os.path.join(
            self._dir, f"{letter}_{serial:016x}{CONTENT_INDEX_SUFFIX}"
        )

    def _flush_if_due(self) -> None:
        if self._flush_seconds <= 0:
            return
        with self._lock:
            due = (
                bool(self._dirty)
                and time.monotonic() - self._last_save >= self._flush_seconds
            )
        if due:
            self._flush(force=True)

    def _flush(self, *, force: bool = False) -> None:
        """把有改动的卷写盘（``force=False`` 时遵守「0 = 只在退出时落盘」）。"""
        with self._lock:
            if not self._dirty:
                return
            if not force and self._flush_seconds <= 0:
                return
            targets = [(root, self._indexes.get(root)) for root in sorted(self._dirty)]
            self._dirty.clear()
        saved: dict[str, int] = {}
        for root, index in targets:
            if index is None:
                continue
            path = self._index_path(root, index.serial)
            try:
                saved[root] = store.save(path, index)
            except OSError as exc:
                logger.warning("内容索引写入失败 %s：%s", path, exc)
                with self._lock:
                    self._dirty.add(root)  # 下一拍再试
        with self._lock:
            self._sizes.update(saved)
            self._last_save = time.monotonic()
        self._sync_status()

    # ================================================================== 搜索
    def search(
        self,
        spec: QuerySpec,
        sort_col: str,
        desc: bool,
        offset: int = 0,
        count: int = 200,
    ) -> SearchOutcome:
        """内容搜索：分词 → 倒排求交 / 并 → 打分排序 → FRN 回查元数据 → 分页 + 命中卡片。

        Args:
            spec: 查询条件（关键词 + 结构化过滤；正则对内容搜索无效）。
            sort_col: 排序列：``rel``（相关度，默认）/ ``name`` / ``path`` / ``size`` / ``mtime``。
            desc: 是否降序。
            offset: 起始下标。
            count: 一页条数。

        Returns:
            :class:`SearchOutcome`：``rows`` 是本次区间的文档（含命中卡片与相关度分量），
            ``total`` 是全量命中数。
        """
        groups = tokenizer.parse_query(spec.keyword)
        if not groups and not spec.path:
            return SearchOutcome(rows=[], total=0)

        now = time.time()
        # 缓存键：条件 + 内容代次 + 文件名索引代次 + 当日日期（仅时间筛选时）；
        # 任一变化 → 缓存自然失效（无需手动清理）。
        base_key = (
            spec.keyword,
            spec.category,
            spec.time_range,
            spec.size_range,
            spec.exclude,
            spec.path,
            self._generation,
            self._catalog.generation,
            time.strftime("%Y-%m-%d") if spec.time_range != "any" else "",
        )
        with self._lock:
            hits = self._hit_cache.get(base_key)
        if hits is None:
            hits = self._collect_hits(groups, spec, now)
            with self._lock:
                self._hit_cache.clear()
                self._sorted_cache.clear()
                self._hit_cache[base_key] = hits
        total = len(hits)
        if not total:
            return SearchOutcome(rows=[], total=0)

        # 排序：先按相关度（命中词数优先、词频次之）；指定列时以该列为主键、
        # 稳定排序保住同列值的相关度顺序。全序结果按（条件, 排序列, 方向）缓存 ——
        # 翻页只做一次切片（几百条数组复制，微秒级）。
        order_key = (base_key, sort_col, desc)
        with self._lock:
            ordered = self._sorted_cache.get(order_key)
        if ordered is None:
            ordered = sorted(hits, key=lambda hit: (-hit[2], -hit[3]))
            if sort_col != "rel":
                ordered.sort(
                    key=lambda hit: hit[0].index.sort_key(sort_col, hit[1]),
                    reverse=desc,
                )
            elif not desc:
                ordered.reverse()
            with self._lock:
                if len(self._sorted_cache) >= 8:
                    self._sorted_cache.clear()
                self._sorted_cache[order_key] = ordered

        page = ordered[offset : offset + count]
        if not page:
            return SearchOutcome(rows=[], total=total)

        grouped: dict[str, tuple[VolumeHandle, list[int]]] = {}
        for handle, slot, _matched, _tf in page:
            entry = grouped.get(handle.root)
            if entry is None:
                grouped[handle.root] = (handle, [slot])
            else:
                entry[1].append(slot)
        items: dict[tuple[str, int], ResultItem] = {}
        for root, (handle, slot_list) in grouped.items():
            slots = array("I", slot_list)
            rows = handle.index.rows(slots)
            for slot, row in zip(slot_list, rows):
                items[(root, slot)] = to_result_item(handle.index, row)

        terms = tokenizer.flatten(groups)
        out: list[ResultItem] = []
        for handle, slot, matched_count, tf_sum in page:
            item = items[(handle.root, slot)]
            item.matched = matched_count
            item.tf = tf_sum
            item.matches = self._matches(item, terms)
            out.append(item)
        return SearchOutcome(rows=out, total=total)

    def _matches(self, item: ResultItem, terms: list[str]) -> tuple[MatchCard, ...]:
        """读文件开头一段，切出每处命中的卡片（带 LRU 缓存；读不了 / 无命中 → 空元组）。

        只有当前页的文档会进来（与旧版「摘要」同一次读取）：位置不存在索引里，
        查询期拿原文现切；失败只影响这一篇的卡片，不影响搜索本身。

        缓存键含路径 + mtime + size + 词条：文档被修改后索引会更新 mtime/size，
        键自然变化（内容代次变化也会让命中集重算）；未变化的文档在翻页 / 换排序列 /
        重复搜索时直接命中缓存，不再重复读盘与正则扫描。
        """
        if not terms:
            return ()  # 只写路径（无关键词）：无需读盘生成命中卡片
        key = (item.full_path, item.mtime, item.size, tuple(terms))
        with self._snippet_lock:
            cached = self._snippet_cache.get(key)
            if cached is not None:
                self._snippet_cache.move_to_end(key)
                return cached
        loaded = textio.load_text(item.full_path, SNIPPET_SCAN_BYTES)
        cards = find_matches(loaded[0], terms) if loaded is not None else ()
        with self._snippet_lock:
            self._snippet_cache[key] = cards
            if len(self._snippet_cache) > _SNIPPET_CACHE_SIZE:
                self._snippet_cache.popitem(last=False)
        return cards

    def _collect_hits(
        self, groups: list[list[str]], spec: QuerySpec, now: float
    ) -> list[tuple[VolumeHandle, int, int, int]]:
        """跑一次完整的内容检索：倒排求值 → FRN 回查槽位 → 结构化过滤。

        Args:
            groups: :func:`tokenizer.parse_query` 的词组（组内 AND、组间 OR）。
            spec: 查询条件（结构化过滤也来自这里）。
            now: 当前时间戳（时间范围过滤的基准）。

        Returns:
            ``[(卷句柄, 槽位, 命中词数, 词频合计), ...]``（未排序）。
        """
        with self._lock:
            indexes = dict(self._indexes)
        volumes = {handle.root: handle for handle in self._selector.volumes()}
        hits: list[tuple[VolumeHandle, int, int, int]] = []
        for root in sorted(indexes):
            handle = volumes.get(root)
            if handle is None:
                continue
            if groups:
                matched = indexes[root].match(groups)
            else:
                # 只写了前置路径（没有关键词）：列出该目录子树下已索引的全部文档
                matched = {frn: (0, 0) for frn in indexes[root].doc_frns()}
            if not matched:
                continue
            slots = array("I")
            score: dict[int, tuple[int, int]] = {}
            for frn, pair in matched.items():
                slot = handle.index.lookup_slot(frn)  # FRN → 槽位：文档 ID 回流文件名索引
                if slot is None:
                    continue
                slots.append(slot)
                score[slot] = pair
            if not slots:
                continue
            # 与文件名搜索共用同一套结构化过滤（分类 / 时间 / 大小 / 排除文件夹 / 路径限定）
            for slot in handle.index.filter_slots(slots, spec, now):
                matched_count, tf_sum = score[slot]
                hits.append((handle, slot, matched_count, tf_sum))
        return hits
