"""单卷内容倒排索引（内存态）：文档唯一 ID = FRN。

数据结构（改前先读，取舍都为了「体积小 + 单纯用标准库就能快」）：

* **倒排表** ``_terms: term → array('Q')``：每个元素 ``(FRN << 8) | 词频``，按 FRN
  升序。定宽数组 + C 层 ``bisect`` → 求交 / 定位 / 删项都是毫秒级；词频只占低 8
  位（饱和 ≤15）。
* **文档基线** ``_docs: FRN → stamp``：``stamp = 修改时间码 << 40 | 体积``。**只有
  这一个用途** —— 判断「自上次索引后这篇文档变没变」。路径 / 名称 / 展示用的时间
  一律不存在这里（那是 FRN 文件名索引的职责）。
* **文档→词条** ``_doc_terms: FRN → (term, ...)``：只为了更新 / 删除文档时能把它
  从各倒排表里摘掉（内存结构，不落盘；加载时**懒构建** —— 只读会话不花这份时间与
  内存，首次增删时才由倒排表反推整表）。

并发：每个索引自带 ``RLock``；后台增量线程（写）与前台搜索线程（读）都经它进出，
临界区是纯内存操作（毫秒级）。
"""

from __future__ import annotations

import bisect
import threading
from array import array

from csearch.infra.content.tokenizer import is_cjk_char
from csearch.models.constants import CONTENT_MAX_FILE_MB, CONTENT_TF_MAX

#: 倒排表元素里 FRN 与词频的位划分：(frn << 8) | tf
FRN_SHIFT = 8
TF_MASK = 0xFF

#: 基线打包：``mtime_code << 40 | size``（体积 40 位 → 1TB 以内都装得下）
STAMP_SHIFT = 40
STAMP_MASK = (1 << STAMP_SHIFT) - 1


def make_stamp(mtime_code: int, size: int) -> int:
    """变更检测基线：27 位日期码 + 体积（只用于判断文档是否变过，不用于展示）。"""
    return ((mtime_code & 0xFFFFFFFF) << STAMP_SHIFT) | (size & STAMP_MASK)


class ContentIndex:
    """单个卷的内容倒排索引（内存态）。"""

    def __init__(
        self,
        root: str,
        serial: int = 0,
        *,
        max_file_mb: int = CONTENT_MAX_FILE_MB,
    ) -> None:
        """初始化空索引。

        Args:
            root: 卷根（如 ``C:\\``）。
            serial: 卷序列号（与 ``.csidx`` 一致；换盘 / 重格式化后旧索引作废）。
            max_file_mb: 构建该索引时的单文件上限（MB）。写入 ``.csctx`` 文件头，
                重启时据此判断上限是否变化，只重算受影响文档（见引擎 ``_adopt_limit``）。
        """
        self.root = root
        self.serial = serial
        self.max_file_mb = max_file_mb
        self._lock = threading.RLock()
        self._terms: dict[str, array] = {}
        self._docs: dict[int, int] = {}
        #: 文档 → 词条：只为更新 / 删除文档时能把它从各倒排表里摘掉（不落盘，由倒排表反推）。
        #: 加载后**懒构建**（``_doc_terms_complete = False``）：一个会话若只读不写，
        #: 这份百万项级的内存表就永远不用建（省时间也省内存）；首次真需要时由
        #: :meth:`_ensure_doc_terms` 一次建全。
        self._doc_terms: dict[int, tuple[str, ...]] = {}
        self._doc_terms_complete = True
        self._posting_count = 0

    # ================================================================== 只读属性
    @property
    def doc_count(self) -> int:
        """已索引文档数（含扫描过但无词条的文档，如二进制 / 空文件）。"""
        return len(self._docs)

    @property
    def term_count(self) -> int:
        """词表大小（不同词条数）。"""
        return len(self._terms)

    @property
    def posting_count(self) -> int:
        """倒排表项数（文档-词条对总数）。"""
        return self._posting_count

    def doc_frns(self) -> list[int]:
        """当前全部文档 FRN 的快照（整卷对齐时遍历用）。"""
        with self._lock:
            return list(self._docs)

    def snapshot_docs(self) -> dict[int, int]:
        """文档基线表的浅拷贝快照（整卷对齐 / 批量增量一次持锁，避免逐条加锁）。"""
        with self._lock:
            return dict(self._docs)

    def stamp_of(self, frn: int) -> int | None:
        """文档基线；未索引返回 ``None``。"""
        with self._lock:
            return self._docs.get(frn)

    def has_doc(self, frn: int) -> bool:
        with self._lock:
            return frn in self._docs

    # ================================================================== 增 / 删
    def add(self, frn: int, stamp: int, terms: dict[str, int]) -> None:
        """写入（或整体替换）一篇文档：基线 + 倒排项。

        Args:
            frn: 文档唯一 ID（NTFS 文件引用号）。
            stamp: :func:`make_stamp` 的基线。
            terms: 词条 → 词频（空字典 = 已扫描但无词条，只记基线以免反复重读）。
        """
        with self._lock:
            self.remove(frn)
            self._docs[frn] = stamp
            keys = tuple(terms)
            self._doc_terms[frn] = keys
            base = frn << FRN_SHIFT
            for term, tf in terms.items():
                # 词频饱和到 CONTENT_TF_MAX（≤15）：磁盘格式只用低 4 位装它，内存也保持
                # 同一口径（否则刚建好的索引与重新加载后的打分不一样）
                if tf < 1:
                    tf = 1
                elif tf > CONTENT_TF_MAX:
                    tf = CONTENT_TF_MAX
                value = base | tf
                arr = self._terms.get(term)
                if arr is None:
                    arr = array("Q")
                    self._terms[term] = arr
                arr.insert(bisect.bisect_left(arr, base), value)
                self._posting_count += 1

    def remove(self, frn: int) -> bool:
        """从全部倒排表里摘除该文档（含基线）；返回它是否曾经存在。"""
        with self._lock:
            if frn not in self._docs:
                return False
            if frn not in self._doc_terms and not self._doc_terms_complete:
                self._ensure_doc_terms()
            terms = self._doc_terms.pop(frn, None)
            if terms is None:
                terms = ()
            self._docs.pop(frn, None)
            base = frn << FRN_SHIFT
            for term in terms:
                arr = self._terms.get(term)
                if arr is None:
                    continue
                pos = bisect.bisect_left(arr, base)
                if pos < len(arr) and (arr[pos] >> FRN_SHIFT) == frn:
                    del arr[pos]
                    self._posting_count -= 1
                    if not arr:
                        del self._terms[term]
            return True

    def clear(self) -> None:
        """清空（重建内容索引时用）。"""
        with self._lock:
            self._terms.clear()
            self._docs.clear()
            self._doc_terms.clear()
            self._doc_terms_complete = True
            self._posting_count = 0

    # ================================================================== 查询
    def match(self, groups: list[list[str]]) -> dict[int, tuple[int, int]]:
        """倒排求值：**组内 AND、组间 OR**。

        Args:
            groups: :func:`tokenizer.parse_query` 的输出（每个组是一组必须同时命中的词条）。

        Returns:
            ``{FRN: (命中词数, 词频合计)}`` —— 两个维度就是相关度打分的依据
            （词数优先，词频次之）。
        """
        with self._lock:
            if len(groups) == 1:
                # 最常见的单组查询（无 OR）直接返回，不必再建一个合并字典
                return self._match_group(groups[0])
            out: dict[int, tuple[int, int]] = {}
            for group in groups:
                partial = self._match_group(group)
                for frn, (matched, tf) in partial.items():
                    prev = out.get(frn)
                    if prev is None or matched > prev[0] or (matched == prev[0] and tf > prev[1]):
                        out[frn] = (matched, tf)
            return out

    def _match_group(self, terms: list[str]) -> dict[int, tuple[int, int]]:
        """一个 AND 组：先取最短的倒排表当候选，再逐个与其它词条求交。"""
        if len(terms) == 1:
            arr = self._postings(terms[0])
            if arr is None:
                return {}
            # 单词项快路径：一趟字典推导（省掉中间 {frn: tf} 字典 + 再拷一遍）
            return {packed >> FRN_SHIFT: (1, packed & TF_MASK) for packed in arr}
        maps: list[dict[int, int]] = []
        for term in terms:
            arr = self._postings(term)
            if arr is None:
                return {}  # 有词条不在词表里 → 整个 AND 组不可能命中
            maps.append({packed >> FRN_SHIFT: packed & TF_MASK for packed in arr})
        maps.sort(key=len)
        current: dict[int, tuple[int, int]] = {
            frn: (1, tf) for frn, tf in maps[0].items()
        }
        for other in maps[1:]:
            nxt: dict[int, tuple[int, int]] = {}
            for frn, (matched, tf) in current.items():
                other_tf = other.get(frn)
                if other_tf is not None:
                    nxt[frn] = (matched + 1, tf + other_tf)
            current = nxt
            if not current:
                break
        return current

    def _postings(self, term: str) -> array | None:
        """词条 → 倒排表；单字中文走「词表里含该字的词条并集」。"""
        arr = self._terms.get(term)
        if arr is not None:
            return arr
        if len(term) == 1 and is_cjk_char(term):
            return self._single_cjk(term)
        return None

    def _single_cjk(self, char: str) -> array | None:
        """单字中文查询：把词表里所有含该字的词条的倒排表合并成一张（tf 取最大）。

        为什么单字不入索引：一个「的」字几乎出现在每篇中文文档里，入库会让倒排表
        暴涨而毫无区分度。改成查询期展开 —— 词表只有几万条时扫一遍只要几毫秒。
        """
        merged: dict[int, int] = {}
        for term, arr in self._terms.items():
            if char not in term:
                continue
            for packed in arr:
                frn = packed >> FRN_SHIFT
                tf = packed & TF_MASK
                prev = merged.get(frn)
                if prev is None or tf > prev:
                    merged[frn] = tf
        if not merged:
            return None
        return array("Q", ((frn << FRN_SHIFT) | tf for frn, tf in sorted(merged.items())))

    # ================================================================== 载入（持久化层调用）
    def _install(self, terms: dict[str, array], docs: dict[int, int]) -> None:
        """装入持久化层解出的倒排表与文档表（「文档→词条」表留待首次增删时再建）。"""
        with self._lock:
            self._terms = terms
            self._docs = docs
            self._doc_terms = {}
            self._doc_terms_complete = False
            self._posting_count = sum(len(arr) for arr in terms.values())

    def _ensure_doc_terms(self) -> None:
        """从倒排表反推「文档 → 词条」整表（懒构建；调用方必须已持锁）。

        代价与文档量×词条数成正比，所以只在首次需要摘除 / 整表已有文档时一次建全。
        """
        doc_terms: dict[int, list[str]] = {frn: [] for frn in self._docs}
        get_bucket = doc_terms.get
        for term, arr in self._terms.items():
            for packed in arr:
                bucket = get_bucket(packed >> FRN_SHIFT)
                if bucket is not None:
                    bucket.append(term)
        self._doc_terms = {frn: tuple(bucket) for frn, bucket in doc_terms.items()}
        self._doc_terms_complete = True