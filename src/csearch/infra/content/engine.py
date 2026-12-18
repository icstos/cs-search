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
"""

from __future__ import annotations

import logging
import os
import threading
import time
from array import array
from collections.abc import Iterable
from dataclasses import replace

from csearch.infra.content import store, textio, tokenizer
from csearch.infra.content.index import ContentIndex
from csearch.infra.content.selector import DocumentSelector, TextDoc
from csearch.infra.content.watcher import ChangeWatcher, Work
from csearch.infra.mftidx.engine import MftIndexEngine, VolumeHandle, to_result_item
from csearch.models.constants import (
    CONTENT_DEBOUNCE_SECONDS,
    CONTENT_FLUSH_SECONDS,
    CONTENT_INDEX_SUFFIX,
    CONTENT_MAX_FILE_MB,
    SNIPPET_RADIUS,
    SNIPPET_SCAN_BYTES,
    clean_folders,
    default_index_dir,
)
from csearch.models.entities import ContentStatus, QuerySpec, ResultItem, SearchOutcome

logger = logging.getLogger(__name__)

#: 引擎标识（设置 / 状态展示用）
ENGINE_VERSION = "content-index 1.0"

#: 单文件体积上限的可配范围（MB）
_MAX_FILE_MB_LIMIT = 2048
#: 进度刷新步长（每处理这么多文档更新一次状态，避免高频 replace 状态对象）
_PROGRESS_STEP = 25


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
        # 状态（对外只读快照；任何字段变化整体替换，便于界面值比较）
        self._building = False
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
            self._folders = clean
            self._max_file_mb = mb
            self._max_bytes = mb << 20
            self._flush_seconds = seconds
            self._scope_epoch += 1
            self._reconciled.clear()
        self._sync_status()
        self._watcher.request("scope")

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
        with self._lock:
            self._building = True
            self._progress = max(0.0, min(1.0, progress))
            self._progress_text = text
        self._sync_status()

    def _end_building(self) -> None:
        with self._lock:
            self._building = False
            self._progress = -1.0
            self._progress_text = ""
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
        """加载磁盘上已有的内容索引（只读文件，不读文档内容），并对齐已就绪的卷。"""
        handles = self._selector.volumes()
        for handle in handles:
            serial = handle.index.serial
            path = self._index_path(handle.root, serial)
            index = store.load(path, handle.root)
            if index is not None and index.serial not in (0, serial):
                index = None  # 卷序列号变了（换盘 / 重格式化）：旧内容索引作废
            with self._lock:
                if index is not None:
                    self._indexes[handle.root] = index
                    try:
                        self._sizes[handle.root] = os.path.getsize(path)
                    except OSError:
                        self._sizes[handle.root] = 0
                else:
                    self._indexes.setdefault(
                        handle.root, ContentIndex(handle.root, serial)
                    )
        self._sync_status()
        if handles:
            self._reconcile_roots([h.root for h in handles])
            # 启动对齐（新增 / 改动 / 删除）后的结果立即落盘：下次启动不再重做
            self._flush(force=True)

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
        for handle in self._selector.volumes():
            with self._lock:
                self._indexes[handle.root] = ContentIndex(handle.root, handle.index.serial)
                self._sizes[handle.root] = 0
                self._reconciled.discard(handle.root)
                self._dirty.add(handle.root)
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
        plans: list[tuple[VolumeHandle, ContentIndex, list[TextDoc]]] = []
        for handle in targets:
            plan = self._plan_volume(handle, folders)
            if plan is not None:
                plans.append(plan)
        total = sum(len(pending) for _, _, pending in plans)
        self._set_progress(
            0.0,
            f"正在索引内容 0 / {total:,}" if total else "正在对齐内容索引…",
        )
        done = 0
        for handle, index, pending in plans:
            for doc in pending:
                if self._stop.is_set():
                    return  # 退出中：本轮已索引的部分由退出落盘保留，下次启动接着对齐
                self._index_document(index, doc)
                done += 1
                if done % _PROGRESS_STEP == 0 or done == total:
                    self._set_progress(
                        done / max(1, total), f"正在索引内容 {done:,} / {total:,}"
                    )
            with self._lock:
                if epoch == self._scope_epoch:
                    self._reconciled.add(handle.root)
            if pending:
                self._mark_dirty(handle.root)
        with self._lock:
            self._last_align_ms = (time.perf_counter() - started) * 1000
        self._end_building()

    def _plan_volume(
        self, handle: VolumeHandle, folders: tuple[str, ...]
    ) -> tuple[VolumeHandle, ContentIndex, list[TextDoc]] | None:
        """单卷对齐计划：摘除过期文档 + 返回需要（重新）索引的候选列表。"""
        root = handle.root
        with self._lock:
            index = self._indexes.get(root)
        if index is None:
            index = ContentIndex(root, handle.index.serial)
            with self._lock:
                self._indexes[root] = index
        subtree = self._selector.subtree(handle, folders)
        candidates = self._selector.candidates(handle, folders) if subtree else []
        by_frn = {doc.frn: doc for doc in candidates}
        removed = 0
        for frn in index.doc_frns():
            doc = by_frn.get(frn)
            if doc is None or index.stamp_of(frn) != doc.stamp:
                if index.remove(frn):
                    removed += 1
        if removed:
            self._mark_dirty(root)
        pending = [doc for doc in candidates if index.stamp_of(doc.frn) != doc.stamp]
        return handle, index, pending

    def _index_document(self, index: ContentIndex, doc: TextDoc) -> None:
        """读一篇文档 → 分词 → 写入倒排。单文件失败（读不到 / 二进制 / 未知编码）不抛错。"""
        loaded = textio.load_text(doc.path, self._max_bytes)
        terms: dict[str, int] = tokenizer.tokenize(loaded[0]) if loaded is not None else {}
        index.add(doc.frn, doc.stamp, terms)

    # ------------------------------------------------------------------ 文件级增量
    def _apply_changes(self, root: str, frns: Iterable[int]) -> None:
        """按 FRN 处理一批文件变更：还在范围内且基线变了 → 重索引；不在了 → 摘除。"""
        volumes = {handle.root: handle for handle in self._selector.volumes()}
        handle = volumes.get(root)
        if handle is None:
            return  # 该卷尚未就绪：它的整卷对齐会覆盖这批变更
        with self._lock:
            index = self._indexes.get(root)
            folders = self._folders
        if index is None:
            index = ContentIndex(root, handle.index.serial)
            with self._lock:
                self._indexes[root] = index
        subtree = self._selector.subtree(handle, folders)
        changed = 0
        for frn in frns:
            doc = self._selector.locate(handle.index, frn, subtree) if subtree else None
            if doc is None:
                if index.remove(frn):
                    changed += 1
                continue
            if index.stamp_of(frn) == doc.stamp:
                continue  # 只是属性变更（如被读了一次）：内容基线没变，不重读
            self._index_document(index, doc)
            changed += 1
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
        """内容搜索：分词 → 倒排求交 / 并 → 打分排序 → FRN 回查元数据 → 分页 + 摘要。

        Args:
            spec: 查询条件（关键词 + 结构化过滤；正则对内容搜索无效）。
            sort_col: 排序列：``rel``（相关度，默认）/ ``name`` / ``path`` / ``size`` / ``mtime``。
            desc: 是否降序。
            offset: 起始下标。
            count: 一页条数。

        Returns:
            :class:`SearchOutcome`：``rows`` 是本次区间的文档（含摘要与相关度分量），
            ``total`` 是全量命中数。
        """
        groups = tokenizer.parse_query(spec.keyword)
        if not groups:
            return SearchOutcome(rows=[], total=0)

        with self._lock:
            indexes = dict(self._indexes)
        volumes = {handle.root: handle for handle in self._selector.volumes()}
        now = time.time()
        hits: list[tuple[VolumeHandle, int, int, int]] = []  # (卷, 槽位, 命中词数, 词频合计)
        for root in sorted(indexes):
            handle = volumes.get(root)
            if handle is None:
                continue
            matched = indexes[root].match(groups)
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
            # 与文件名搜索共用同一套结构化过滤（分类 / 时间 / 大小 / 排除文件夹）
            for slot in handle.index.filter_slots(slots, spec, now):
                matched_count, tf_sum = score[slot]
                hits.append((handle, slot, matched_count, tf_sum))
        total = len(hits)
        if not total:
            return SearchOutcome(rows=[], total=0)

        # 排序：先按相关度（命中词数优先、词频次之）；指定列时以该列为主键、
        # 稳定排序保住同列值的相关度顺序。
        hits.sort(key=lambda hit: (-hit[2], -hit[3]))
        if sort_col != "rel":
            hits.sort(
                key=lambda hit: hit[0].index.sort_key(sort_col, hit[1]), reverse=desc
            )
        elif not desc:
            hits.reverse()

        page = hits[offset : offset + count]
        if not page:
            return SearchOutcome(rows=[], total=total)

        grouped: dict[str, list[int]] = {}
        for handle, slot, _matched, _tf in page:
            grouped.setdefault(handle.root, []).append(slot)
        items: dict[tuple[str, int], ResultItem] = {}
        for root, slot_list in grouped.items():
            handle = volumes[root]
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
            item.snippet = self._snippet(item.full_path, terms)
            out.append(item)
        return SearchOutcome(rows=out, total=total)

    @staticmethod
    def _snippet(path: str, terms: list[str]) -> str:
        """命中片段：读文件开头一小段，取首个命中词条前后各一段（失败返回空串）。"""
        loaded = textio.load_text(path, SNIPPET_SCAN_BYTES)
        if loaded is None:
            return ""
        text = loaded[0]
        if not text:
            return ""
        lowered = text.lower()
        best_pos = -1
        best_len = 0
        for term in terms:
            pos = lowered.find(term)
            if pos >= 0 and (best_pos < 0 or pos < best_pos):
                best_pos, best_len = pos, len(term)
        if best_pos < 0:
            return ""
        start = max(0, best_pos - 2 * SNIPPET_RADIUS)
        end = min(len(text), best_pos + best_len + 2 * SNIPPET_RADIUS)
        piece = " ".join(text[start:end].split())
        prefix = "…" if start > 0 else ""
        suffix = "…" if end < len(text) else ""
        return f"{prefix}{piece}{suffix}"