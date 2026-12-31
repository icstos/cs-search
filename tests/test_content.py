"""内容索引（``infra/content``）的单元 / 集成测试 —— 纯标准库 ``unittest``，无需管理员。

运行（在项目根目录）::

    python -m unittest tests.test_content -v

覆盖：编码识别与二进制防护 → 分词 / 查询解析 → 倒排内存索引 → ``.csctx`` 读写 →
命中卡片（snippets）/ 卡片布局（高度可复算）→ FRN 索引的内容辅助（FRN→槽位 / 子树 /
候选筛选 / 过滤）→ 内容引擎的启动对齐、增量更新（改 / 删 / 目录事件整卷复核）、
重启加载与范围变更 → 视图模型的“展开全部”状态切换。

引擎测试用 ``FakeCatalog`` 代替真实的 ``MftIndexEngine``（不需要卷句柄）：卷索引用
``VolumeIndex.from_scan`` 从一份合成 ``MftScan`` 构建，文件放在系统临时目录里。
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
import unittest
from array import array
from pathlib import Path
from unittest import mock

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path and (_SRC / "csearch").exists():
    sys.path.insert(0, str(_SRC))

from csearch.infra.content import store, textio, tokenizer  # noqa: E402
from csearch.infra.content.engine import ContentIndexEngine  # noqa: E402
from csearch.infra.content.index import ContentIndex, make_stamp  # noqa: E402
from csearch.infra.content.snippets import find_matches  # noqa: E402
from csearch.infra.mftidx.engine import VolumeHandle  # noqa: E402
from csearch.infra.mftidx.mft import FLAG_DIR, ROOT_FRN, MftScan  # noqa: E402
from csearch.infra.mftidx.volume import VolumeIndex  # noqa: E402
from csearch.models.entities import QuerySpec  # noqa: E402


# ===================================================================== 纯函数层
class TextIoTests(unittest.TestCase):
    def test_common_encodings(self) -> None:
        self.assertEqual(textio.decode_text("中文 abc".encode("utf-8")), "中文 abc")
        self.assertEqual(textio.decode_text("中文 abc".encode("gbk")), "中文 abc")
        self.assertEqual(textio.decode_text("hello".encode("utf-8-sig")), "hello")
        self.assertEqual(textio.decode_text("中文 abc".encode("utf-16")), "中文 abc")

    def test_binary_is_rejected(self) -> None:
        self.assertIsNone(textio.decode_text(bytes(range(256))))
        self.assertIsNone(textio.decode_text(b"\x00\x01\x02"))

    def test_truncated_prefix_keeps_complete_chars(self) -> None:
        raw = "第一行\n第二行\n第三行".encode("utf-8")
        cut = len("第一行\n第二行\n".encode("utf-8")) + 2  # 截在「第三行」中间
        self.assertEqual(textio.decode_text(raw[:cut], truncated=True), "第一行\n第二行\n")


class TokenizerTests(unittest.TestCase):
    def test_terms_and_stopwords(self) -> None:
        counts = tokenizer.tokenize("The quick brown fox, 文件内容搜索")
        self.assertNotIn("the", counts)  # 停用词
        self.assertIn("quick", counts)
        for term in ("文件", "内容", "搜索"):
            self.assertIn(term, counts)

    def test_query_semantics(self) -> None:
        self.assertEqual(tokenizer.parse_query("  "), [])
        self.assertEqual(tokenizer.parse_query("rust python"), [["rust", "python"]])
        self.assertEqual(tokenizer.parse_query("rust OR python"), [["rust"], ["python"]])
        self.assertEqual(tokenizer.parse_query("rust | python"), [["rust"], ["python"]])
        self.assertEqual(tokenizer.query_terms("Python python PYTHON"), ["python"])

    def test_tf_is_saturated(self) -> None:
        counts = tokenizer.tokenize("alpha " * 100)
        from csearch.models.constants import CONTENT_TF_MAX

        self.assertEqual(counts["alpha"], CONTENT_TF_MAX)


class SnippetTests(unittest.TestCase):
    """命中卡片（``snippets.find_matches``）：每处命中一张卡，重叠的并成一处。"""

    def test_each_occurrence_becomes_a_card_with_line(self) -> None:
        text = "alpha and beta\nalpha again\nalpha"
        cards = find_matches(text, ["alpha"])
        self.assertEqual([card.line for card in cards], [1, 2, 3])
        self.assertEqual([card.hit for card in cards], ["alpha"] * 3)

    def test_overlapping_cjk_bigrams_merge_into_one_card(self) -> None:
        # 「内容搜索」在词表里是 内容 / 容搜 / 搜索 三段 bigram：一次出现 = 一张卡
        cards = find_matches("前面内容搜索后面", ["内容", "容搜", "搜索"])
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0].hit, "内容搜索")
        self.assertEqual(cards[0].before, "前面")
        self.assertEqual(cards[0].after, "后面")

    def test_repeated_term_stays_two_cards(self) -> None:
        # 同一词条挨着重复（搜「搜索」碰到「搜索搜索」）是两次命中，不该并成一张
        cards = find_matches("搜索搜索", ["搜索"])
        self.assertEqual([card.hit for card in cards], ["搜索", "搜索"])
        # 两段短语连写：每段各一张（同一处不会重复收同一个词）
        cards = find_matches("内容搜索内容搜索", ["内容", "搜索"])
        self.assertEqual([card.hit for card in cards], ["内容搜索", "内容搜索"])

    def test_ascii_term_needs_word_boundary(self) -> None:
        # 索引里的 ASCII 词是整词：不能把 category 里的 cat 也算一命中
        cards = find_matches("category vs cat", ["cat"])
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0].hit, "cat")

    def test_case_insensitive_and_original_text_kept(self) -> None:
        cards = find_matches("Alpha\nalpha", ["alpha"])
        self.assertEqual([card.hit for card in cards], ["Alpha", "alpha"])

    def test_context_is_clipped_and_collapsed(self) -> None:
        text = "x" * 100 + " needle " + "y" * 100
        card = find_matches(text, ["needle"], radius=10)[0]
        self.assertTrue(card.before.startswith("…"))
        self.assertTrue(card.after.endswith("…"))
        self.assertNotIn("\n", card.text)
        self.assertIn("needle", card.text)

    def test_limit_caps_cards(self) -> None:
        self.assertEqual(len(find_matches("a a a a a", ["a"], limit=2)), 2)
        self.assertEqual(len(find_matches("a a a a a", ["a"])), 5)

    def test_empty_inputs(self) -> None:
        self.assertEqual(find_matches("", ["a"]), ())
        self.assertEqual(find_matches("abc", []), ())
        self.assertEqual(find_matches("abc", ["zzz"]), ())


class ContentCardLayoutTests(unittest.TestCase):
    """卡片的定宽网格：高度可复算（视图与滚动偏移用同一套纯函数）。"""

    def test_card_columns_follow_width(self) -> None:
        from csearch.models.constants import CONTENT_CARD_COLUMNS, content_card_columns

        self.assertEqual(content_card_columns(1040), CONTENT_CARD_COLUMNS)
        self.assertGreaterEqual(content_card_columns(760), 1)
        self.assertGreater(content_card_columns(1600), content_card_columns(1040))

    def test_visible_and_toggle_label(self) -> None:
        from csearch.models.constants import (
            CONTENT_CARD_PREVIEW,
            content_cards_visible,
            content_toggle_label,
        )

        self.assertEqual(content_cards_visible(3, False), 3)
        self.assertEqual(content_cards_visible(20, False), CONTENT_CARD_PREVIEW)
        self.assertEqual(content_cards_visible(20, True), 20)
        self.assertEqual(content_toggle_label(3, False), "")
        self.assertEqual(content_toggle_label(20, False), "展开全部 20 处")
        self.assertEqual(content_toggle_label(20, True), "收起")

    def test_item_height_matches_grid(self) -> None:
        from csearch.models.constants import (
            CONTENT_CARD_BOTTOM_GAP,
            CONTENT_CARD_GAP,
            CONTENT_CARD_HEIGHT,
            CONTENT_CARD_PREVIEW,
            CONTENT_CARD_TOP_GAP,
            ROW_HEIGHT,
            content_card_cells,
            content_item_height,
        )

        self.assertEqual(content_item_height(0, False, 3), ROW_HEIGHT)
        total = CONTENT_CARD_PREVIEW + 1  # 卡片 + 「展开」胶囊 = 7 格 → 3 行
        cells = content_card_cells(total, False)
        self.assertEqual(cells, 7)
        lines = -(-cells // 3)
        expected = (
            ROW_HEIGHT
            + CONTENT_CARD_TOP_GAP
            + lines * CONTENT_CARD_HEIGHT
            + (lines - 1) * CONTENT_CARD_GAP
            + CONTENT_CARD_BOTTOM_GAP
        )
        self.assertEqual(content_item_height(total, False, 3), expected)
        # 展开后卡片数变多 → 高度只增不减
        self.assertGreaterEqual(content_item_height(30, True, 3), expected)


class MatchToggleTests(unittest.TestCase):
    """视图模型：「展开全部」按完整路径记状态；滚动偏移与卡片网格高度一致。"""

    @staticmethod
    def _vm(results):
        from types import SimpleNamespace

        from csearch.viewmodel.search import SearchViewModel
        from csearch.viewmodel.state import AppState

        state = AppState()
        state.scope = "content"
        state.results = results
        return SimpleNamespace(state=state, services=SimpleNamespace()), SearchViewModel(
            SimpleNamespace(state=state, services=SimpleNamespace())
        )

    @staticmethod
    def _item(path: str, matches: int):
        from csearch.models.entities import MatchCard, ResultItem

        cards = tuple(
            MatchCard(line=index + 1, before="", hit="x", after="")
            for index in range(matches)
        )
        return ResultItem(
            name=os.path.basename(path),
            path=os.path.dirname(path),
            full_path=path,
            size=1,
            mtime=None,
            is_folder=False,
            ext=".txt",
            size_str="1 B",
            date_str="",
            matches=cards,
        )

    def test_toggle_matches_by_path(self) -> None:
        ns, vm = self._vm([self._item("C:/a.txt", 20), self._item("C:/b.txt", 2)])
        state = ns.state
        vm.toggle_matches(0)
        self.assertEqual(state.expanded_matches, {"C:/a.txt"})
        vm.toggle_matches(0)
        self.assertEqual(state.expanded_matches, set())
        vm.toggle_matches(9)  # 越界：无操作
        self.assertEqual(state.expanded_matches, set())

    def test_row_offset_follows_card_grid(self) -> None:
        from csearch.models.constants import content_item_height

        ns, vm = self._vm([self._item("C:/a.txt", 20), self._item("C:/b.txt", 0)])
        columns = ns.state.card_columns
        self.assertEqual(vm.row_offset(0), 0.0)
        self.assertEqual(vm.row_offset(1), content_item_height(20, False, columns))
        ns.state.expanded_matches = {"C:/a.txt"}
        self.assertEqual(vm.row_offset(1), content_item_height(20, True, columns))


class IndexStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="cs-ctx-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _sample(self) -> ContentIndex:
        index = ContentIndex("C:\\", 0x1234)
        index.add(100, make_stamp(1000, 11), tokenizer.tokenize("alpha beta 内容搜索"))
        index.add(200, make_stamp(2000, 22), tokenizer.tokenize("alpha gamma 内容"))
        index.add(300, make_stamp(3000, 33), {})  # 扫描过但无词条（如二进制）
        return index

    def test_and_or_and_remove(self) -> None:
        index = self._sample()
        self.assertEqual(index.doc_count, 3)
        self.assertEqual(index.match([["alpha"]]), {100: (1, 1), 200: (1, 1)})
        self.assertEqual(index.match([["alpha", "beta"]]), {100: (2, 2)})
        self.assertEqual(set(index.match([["beta"], ["gamma"]])), {100, 200})
        self.assertTrue(index.remove(100))
        self.assertFalse(index.remove(100))
        self.assertEqual(index.match([["alpha"]]), {200: (1, 1)})
        self.assertIsNone(index.stamp_of(100))

    def test_save_load_roundtrip(self) -> None:
        index = self._sample()
        expected_and = index.match([["alpha", "内容"]])
        path = os.path.join(self.tmp, "C_0000000000001234.csctx")
        written = store.save(path, index)
        self.assertGreater(written, 128)
        loaded = store.load(path, "C:\\")
        assert loaded is not None
        self.assertEqual(loaded.serial, 0x1234)
        self.assertEqual(loaded.doc_count, index.doc_count)
        self.assertEqual(loaded.term_count, index.term_count)
        self.assertEqual(loaded.posting_count, index.posting_count)
        self.assertEqual(loaded.match([["alpha", "内容"]]), expected_and)
        self.assertEqual(loaded.stamp_of(200), make_stamp(2000, 22))
        self.assertEqual(loaded.max_file_mb, index.max_file_mb)  # 配置指纹随文件持久化
        loaded.remove(200)  # 文档→词条 由倒排表反推（懒构建），加载后仍可删
        self.assertIsNone(loaded.stamp_of(200))

    def test_loaded_index_doc_terms_are_lazy_but_add_remove_stay_consistent(self) -> None:
        """加载后「文档→词条」表是懒构建的：只读不建；首次增删后倒排表仍然一致。"""
        index = self._sample()
        path = os.path.join(self.tmp, "C_0000000000001234.csctx")
        store.save(path, index)
        loaded = store.load(path, "C:\\")
        assert loaded is not None
        self.assertFalse(loaded._doc_terms_complete)  # noqa: SLF001
        self.assertEqual(loaded._doc_terms, {})  # noqa: SLF001
        # 只读查询不会触发构建
        self.assertEqual(loaded.match([["alpha"]]), {100: (1, 1), 200: (1, 1)})
        self.assertFalse(loaded._doc_terms_complete)  # noqa: SLF001
        # 新增文档不触发整表构建（只记这一条）；删旧文档时才一次建全
        loaded.add(400, make_stamp(4000, 44), tokenizer.tokenize("alpha delta"))
        self.assertFalse(loaded._doc_terms_complete)  # noqa: SLF001
        self.assertTrue(loaded.remove(100))
        self.assertTrue(loaded._doc_terms_complete)  # noqa: SLF001
        self.assertEqual(loaded.match([["alpha"]]), {200: (1, 1), 400: (1, 1)})
        self.assertEqual(loaded.match([["alpha", "delta"]]), {400: (2, 2)})
        self.assertTrue(loaded.remove(400))
        self.assertEqual(loaded.posting_count, 3)  # 只剩 200 的 3 项（alpha / gamma / 内容）
        self.assertIsNone(loaded.stamp_of(100))

    def test_corrupted_or_missing_returns_none(self) -> None:
        path = os.path.join(self.tmp, "C_0000000000001234.csctx")
        store.save(path, self._sample())
        with open(path, "rb") as handle:
            blob = handle.read()
        bad = os.path.join(self.tmp, "bad.csctx")
        with open(bad, "wb") as handle:
            handle.write(blob[:200])
        self.assertIsNone(store.load(bad, "C:\\"))
        with open(bad, "wb") as handle:
            handle.write(b"garbage" * 40)
        self.assertIsNone(store.load(bad, "C:\\"))
        self.assertIsNone(store.load(os.path.join(self.tmp, "missing.csctx"), "C:\\"))


# ===================================================================== FRN 索引的内容辅助
def _build_volume() -> VolumeIndex:
    """合成一棵目录树：D:\\work\\a.txt / notes\\deep\\b.md / c.py，以及卷根的 outside.txt。"""
    scan = MftScan()

    def add(frn: int, parent: int, name: str, is_dir: bool, size: int = 0, mtime: int = 1000) -> None:
        scan.names.append(name)
        scan.frn.append(frn)
        scan.parent.append(parent)
        scan.size.append(size)
        scan.mtime.append(mtime)
        scan.flags.append(FLAG_DIR if is_dir else 0)

    add(50, ROOT_FRN, "work", True)
    add(51, 50, "notes", True)
    add(52, 51, "deep", True)
    add(60, 50, "a.txt", False, 10, 100)
    add(61, 52, "b.md", False, 20, 200)
    add(62, 50, "c.py", False, 30, 300)
    add(63, ROOT_FRN, "outside.txt", False, 40, 400)
    return VolumeIndex.from_scan("D:\\", scan, serial=1, journal_id=1, next_usn=0)


class VolumeContentHelpersTests(unittest.TestCase):
    def test_lookup_entry_subtree_candidates(self) -> None:
        index = _build_volume()
        slot = index.lookup_slot(61)
        assert slot is not None
        self.assertEqual(index.entry(slot).full_path, "D:\\work\\notes\\deep\\b.md")
        self.assertIsNotNone(index.subtree_dirs(("D:\\work\\notes",)))
        exts = frozenset(e.encode() for e in (".txt", ".md", ".py"))
        files = index.list_text_files(("D:\\work",), exts)
        self.assertEqual({f.frn for f in files}, {60, 61, 62})  # 卷根的 outside.txt 不在范围内

    def test_text_file_meta_matches_list_text_files(self) -> None:
        """轻量候选元数据与完整列表同源：FRN / 体积 / 日期码一致（对齐结果可复算）。"""
        index = _build_volume()
        exts = frozenset(e.encode() for e in (".txt", ".md", ".py"))
        files = index.list_text_files(("D:\\work",), exts)
        meta = index.text_file_meta(("D:\\work",), exts)
        self.assertEqual(
            [(frn, size, mtime_code) for frn, _slot, size, mtime_code in meta],
            [(f.frn, f.size, f.mtime_code) for f in files],
        )

    def test_incremental_add_updates_frn_lookup(self) -> None:
        index = _build_volume()
        index.lookup_slot(60)  # 触发懒构建 FRN 查找索引
        index.add(70, 51, "new.txt", is_dir=False, size=5, mtime_code=500)
        slot = index.lookup_slot(70)
        self.assertIsNotNone(slot)
        self.assertEqual(index.entry(slot).full_path, "D:\\work\\notes\\new.txt")
        self.assertTrue(index.remove(51, "new.txt"))
        self.assertIsNone(index.lookup_slot(70))

    def test_filter_slots(self) -> None:
        index = _build_volume()
        slots = array("I", [index.lookup_slot(frn) for frn in (60, 61, 62)])
        now = time.time()
        self.assertEqual(len(index.filter_slots(slots, QuerySpec(keyword="x"), now)), 3)
        self.assertEqual(len(index.filter_slots(slots, QuerySpec(keyword="x", category="doc"), now)), 2)
        excluded = index.filter_slots(slots, QuerySpec(keyword="x", exclude=("D:\\work\\notes",)), now)
        self.assertEqual(len(excluded), 2)
        self.assertEqual(
            len(index.filter_slots(slots, QuerySpec(keyword="x", size_range="custom:25,100"), now)),
            1,
        )


# ===================================================================== 引擎（假目录 + 真临时文件）
class FakeCatalog:
    """只实现内容引擎用到的接口：``content_volumes`` / ``subscribe_changes`` / ``generation``。

    ``generation`` 是文件名索引的内容版本号（真实引擎每应用一批 USN 变更 +1）：
    内容搜索缓存把它算进键，用来捕获「只改名 / 改路径、内容未变」的失效。

    ``handle=None`` 可模拟真实启动时序：FRN 索引在后台加载，内容引擎线程先起步，
    卷稍后才通过 :meth:`attach` 到达并推送整卷对齐。
    """

    def __init__(self, handle: VolumeHandle | None = None) -> None:
        self._handle = handle
        self.listeners: list = []
        self.generation = 0

    def content_volumes(self) -> list[VolumeHandle]:
        return [] if self._handle is None else [self._handle]

    def attach(self, handle: VolumeHandle) -> None:
        """模拟 FRN 索引卷加载完成（之后由调用方推 rescan）。"""
        self._handle = handle

    def subscribe_changes(self, listener) -> None:
        self.listeners.append(listener)

    def push(self, root: str, frns=(), rescan: bool = False) -> None:
        """模拟 USN 增量：通知监听器（内容引擎会在防抖窗口后处理）。"""
        for listener in self.listeners:
            listener(root, frozenset(frns), rescan)


class ContentEngineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = tempfile.mkdtemp(prefix="cs-content-fixture-")
        self.addCleanup(shutil.rmtree, self.base, True)
        self.idx_dir = tempfile.mkdtemp(prefix="cs-content-idx-")
        self.addCleanup(shutil.rmtree, self.idx_dir, True)
        base = self.base
        self.root = base + os.sep
        self.docs = os.path.join(base, "docs")
        self.sub = os.path.join(self.docs, "sub")
        self.other = os.path.join(base, "other")
        os.makedirs(self.sub)
        os.makedirs(self.other)
        files = {
            "a.txt": "Python is a great language for scripting. 内容搜索测试文档\n",
            "b.md": "# 标题\nRust and python interop 内容笔记\n",
            "c.log": "ERROR: something failed in python script\r\n",
            "d.txt": "UTF-16 文本 内容搜索",
            "e.txt": "python outside content folder",
        }
        self._write(os.path.join(self.docs, "a.txt"), files["a.txt"].encode("utf-8"))
        self._write(os.path.join(self.docs, "b.md"), files["b.md"].encode("utf-8"))
        self._write(os.path.join(self.sub, "c.log"), files["c.log"].encode("gbk"))
        self._write(os.path.join(self.sub, "d.txt"), files["d.txt"].encode("utf-16"))
        self._write(os.path.join(self.docs, "bin.txt"), bytes(range(256)) * 4)  # 伪装成 .txt 的二进制
        self._write(os.path.join(self.other, "e.txt"), files["e.txt"].encode("utf-8"))

        scan = MftScan()

        def add(frn: int, parent: int, name: str, is_dir: bool, size: int = 0, mtime: int = 0) -> None:
            scan.names.append(name)
            scan.frn.append(frn)
            scan.parent.append(parent)
            scan.size.append(size)
            scan.mtime.append(mtime)
            scan.flags.append(FLAG_DIR if is_dir else 0)

        add(100, ROOT_FRN, "docs", True)
        add(101, 100, "sub", True)
        add(102, ROOT_FRN, "other", True)
        layout = [
            (110, 100, "a.txt", os.path.join(self.docs, "a.txt")),
            (111, 100, "b.md", os.path.join(self.docs, "b.md")),
            (112, 101, "c.log", os.path.join(self.sub, "c.log")),
            (113, 101, "d.txt", os.path.join(self.sub, "d.txt")),
            (114, 100, "bin.txt", os.path.join(self.docs, "bin.txt")),
            (116, 102, "e.txt", os.path.join(self.other, "e.txt")),
        ]
        for frn, parent, name, path in layout:
            add(frn, parent, name, False, os.path.getsize(path), 2000 + frn)
        self.volume = VolumeIndex.from_scan(self.root, scan, serial=42, journal_id=7, next_usn=0)
        self.handle = VolumeHandle(self.root, self.volume)
        self.catalog = FakeCatalog(self.handle)
        self.engine = ContentIndexEngine(
            self.catalog,
            index_dir=self.idx_dir,
            folders=(self.docs,),
            max_file_mb=10,
            flush_seconds=60,
        )
        self.addCleanup(self.engine.stop)
        self.status = self._wait_ready(self.engine)
        self.assertTrue(self.status.ready, self.status)

    @staticmethod
    def _write(path: str, data: bytes) -> None:
        with open(path, "wb") as handle:
            handle.write(data)

    @staticmethod
    def _wait_ready(engine: ContentIndexEngine, timeout: float = 5.0):
        deadline = time.monotonic() + timeout
        status = engine.check_status()
        while time.monotonic() < deadline:
            status = engine.check_status()
            if status.ready:
                break
            time.sleep(0.02)
        return status

    def _search(self, keyword: str, **kwargs):
        engine = self.engine
        spec = QuerySpec(keyword=keyword, scope="content", **kwargs)
        return engine.search(spec, "rel", True, 0, 50)

    def _eventually(self, predicate, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.05)
        self.fail("等待增量更新超时")

    # ------------------------------------------------------------------ 启动对齐
    def test_startup_indexes_text_documents_only(self) -> None:
        self.assertEqual(self.status.docs, 5)  # a/b/c/d + bin.txt（记基线、无词条）
        result = self._search("python")
        self.assertEqual(result.total, 3)
        self.assertEqual({row.name for row in result.rows}, {"a.txt", "b.md", "c.log"})
        for row in result.rows:
            self.assertTrue(row.matches)
            self.assertGreaterEqual(row.matched, 1)
        by_name = {row.name: row for row in result.rows}
        self.assertEqual(len(by_name["a.txt"].matches), 1)
        self.assertEqual(by_name["a.txt"].matches[0].hit, "Python")

    def test_cards_for_cjk_query(self) -> None:
        rows = {row.name: row for row in self._search("搜索").rows}
        self.assertEqual(rows["a.txt"].matches[0].hit, "搜索")
        self.assertEqual(rows["a.txt"].matches[0].line, 1)

    def test_cjk_query_and_or(self) -> None:
        self.assertEqual(self._search("内容搜索").total, 2)  # a.txt + d.txt
        self.assertEqual(self._search("搜索").total, 2)  # 单字走词表展开
        self.assertEqual(self._search("python OR rust").total, 3)

    def test_filters_and_paging(self) -> None:
        self.assertEqual(self._search("python", exclude=(self.sub,)).total, 2)
        self.assertEqual(self._search("python", category="doc").total, 3)
        page = self._search("python")
        spec = QuerySpec(keyword="python", scope="content")
        second = self.engine.search(spec, "rel", True, 1, 1)
        self.assertEqual(second.total, page.total)
        self.assertEqual(len(second.rows), 1)
        by_name = self.engine.search(spec, "name", False, 0, 50)
        self.assertEqual([r.name for r in by_name.rows], ["a.txt", "b.md", "c.log"])

    def test_path_scope(self) -> None:
        """内容搜索也认前置路径：限定到子目录后只命中其中的文档；只写路径则列出子树全部文档。"""
        self.assertEqual(self._search("python", path=self.sub).total, 1)  # 仅 sub/c.log
        self.assertEqual(self._search("python", path=self.docs).total, 3)
        self.assertEqual(self._search("python", path=self.other).total, 0)  # 不在内容文件夹内
        sub_only = self._search("", path=self.sub)
        self.assertEqual(sub_only.total, 2)
        self.assertEqual({row.name for row in sub_only.rows}, {"c.log", "d.txt"})

    def test_persisted_and_reloaded(self) -> None:
        self.engine.stop()
        self.assertTrue(os.listdir(self.idx_dir))
        again = ContentIndexEngine(
            self.catalog, index_dir=self.idx_dir, folders=(self.docs,), max_file_mb=10, flush_seconds=60
        )
        self.addCleanup(again.stop)
        status = self._wait_ready(again)
        self.assertTrue(status.ready)
        self.assertEqual(status.docs, 5)
        result = again.search(QuerySpec(keyword="python", scope="content"), "rel", True, 0, 50)
        self.assertEqual(result.total, 3)

    def _late_engine(
        self, *, max_file_mb: int = 10
    ) -> tuple[FakeCatalog, ContentIndexEngine]:
        """全新引擎 + 卷尚未就绪（真实启动时序：MFT 后台加载，内容线程先起步）。"""
        catalog = FakeCatalog(None)
        engine = ContentIndexEngine(
            catalog,
            index_dir=self.idx_dir,
            folders=(self.docs,),
            max_file_mb=max_file_mb,
            flush_seconds=60,
        )
        self.addCleanup(engine.stop)
        time.sleep(0.1)  # 让内容线程先跑完「无卷可对齐」的启动轮
        return catalog, engine

    def test_restart_with_late_volume_reuses_persisted_index(self) -> None:
        """重启后卷晚到：直接恢复 .csctx 做增量对齐，不重读 / 重分词任何未变文档。"""
        self.engine.stop()
        catalog, again = self._late_engine()
        with mock.patch.object(textio, "load_text", wraps=textio.load_text) as spy:
            catalog.attach(self.handle)
            catalog.push(self.root, rescan=True)
            status = self._wait_ready(again)
        self.assertTrue(status.ready, status)
        self.assertEqual(status.docs, 5)
        self.assertEqual(spy.call_count, 0)  # 持久化索引被复用，文档零重读
        result = again.search(QuerySpec(keyword="python", scope="content"), "rel", True, 0, 50)
        self.assertEqual(result.total, 3)

    def test_restart_with_late_volume_indexes_only_changed_document(self) -> None:
        """重启后只有改动的那篇文档被重读，其余文档沿用持久化倒排。"""
        self.engine.stop()
        b_md = os.path.join(self.docs, "b.md")
        self._write(b_md, "# 标题\nRust and typescript interop\n".encode("utf-8"))
        self.volume.touch(100, "b.md", size=os.path.getsize(b_md), mtime_code=9999)
        catalog, again = self._late_engine()
        with mock.patch.object(textio, "load_text", wraps=textio.load_text) as spy:
            catalog.attach(self.handle)
            catalog.push(self.root, rescan=True)
            status = self._wait_ready(again)
        self.assertTrue(status.ready, status)
        self.assertEqual(status.docs, 5)
        self.assertEqual(spy.call_count, 1)  # 仅 b.md 被重新读取
        self.assertEqual(again.search(QuerySpec(keyword="typescript", scope="content"), "rel", True, 0, 50).total, 1)
        self.assertEqual(again.search(QuerySpec(keyword="python", scope="content"), "rel", True, 0, 50).total, 2)

    def test_limit_change_reindexes_only_oversized_documents(self) -> None:
        """单文件上限随 .csctx 持久化：调小剔除大文件词条、调大重新索引，小文档零重读。"""
        self.engine.stop()
        big = os.path.join(self.docs, "big.txt")
        payload = ("megaword " * 120_000).encode("utf-8")  # ~1.05MB，超过 1MB 上限
        self._write(big, payload)
        self.volume.add(200, 100, "big.txt", is_dir=False, size=len(payload), mtime_code=5000)

        def start(max_file_mb: int) -> tuple[ContentIndexEngine, int]:
            catalog, engine = self._late_engine(max_file_mb=max_file_mb)
            with mock.patch.object(textio, "load_text", wraps=textio.load_text) as spy:
                catalog.attach(self.handle)
                catalog.push(self.root, rescan=True)
                status = self._wait_ready(engine)
            self.assertTrue(status.ready, status)
            return engine, spy.call_count

        # 上限 10MB：首次索引只读新加的大文件（5 篇旧文档由 .csctx 复用）
        engine1, reads1 = start(10)
        self.assertEqual(reads1, 1)
        self.assertEqual(engine1.check_status().docs, 6)
        self.assertEqual(engine1.search(QuerySpec(keyword="megaword", scope="content"), "rel", True, 0, 50).total, 1)
        engine1.stop()

        # 上限调到 1MB：只摘除大文件基线，不读任何文档；再调回 10MB：只重读受影响文档
        engine2, reads2 = start(1)
        self.assertEqual(reads2, 0)  # 超上限文档无需读盘
        self.assertEqual(engine2.check_status().docs, 6)
        self.assertEqual(engine2.search(QuerySpec(keyword="megaword", scope="content"), "rel", True, 0, 50).total, 0)
        engine2.stop()

        engine3, reads3 = start(10)
        self.assertEqual(reads3, 1)
        self.assertEqual(engine3.check_status().docs, 6)
        self.assertEqual(engine3.search(QuerySpec(keyword="megaword", scope="content"), "rel", True, 0, 50).total, 1)

        # 运行期改上限同样走增量：只重算受影响文档（配置变更 → 整卷对齐，不重读小文档）
        spec = QuerySpec(keyword="megaword", scope="content")
        engine3.configure((self.docs,), max_file_mb=1, flush_seconds=60)
        self._eventually(
            lambda: engine3.check_status().ready and engine3.search(spec, "rel", True, 0, 50).total == 0
        )
        engine3.configure((self.docs,), max_file_mb=10, flush_seconds=60)
        self._eventually(
            lambda: engine3.check_status().ready and engine3.search(spec, "rel", True, 0, 50).total == 1
        )
        engine3.stop()

    # ------------------------------------------------------------------ 增量
    def test_modify_delete_and_directory_rescan(self) -> None:
        b_md = os.path.join(self.docs, "b.md")
        self._write(b_md, "# 标题\nRust and typescript interop\n".encode("utf-8"))
        self.volume.touch(100, "b.md", size=os.path.getsize(b_md), mtime_code=9999)
        self.catalog.push(self.root, {111})
        self._eventually(lambda: self._search("typescript").total == 1)
        self.assertEqual(self._search("python").total, 2)  # b.md 不再含 python

        os.remove(os.path.join(self.sub, "c.log"))
        self.assertTrue(self.volume.remove(101, "c.log"))
        self.catalog.push(self.root, {112})
        self._eventually(lambda: self._search("failed").total == 0)

        new_file = os.path.join(self.sub, "new.txt")
        self._write(new_file, b"brand new content about kubernetes")
        self.volume.add(117, 101, "new.txt", is_dir=False, size=os.path.getsize(new_file), mtime_code=7777)
        self.catalog.push(self.root, rescan=True)  # 目录级事件 → 整卷复核
        self._eventually(lambda: self._search("kubernetes").total == 1)

    def test_change_scope_to_another_folder(self) -> None:
        self.engine.configure((self.other,), max_file_mb=10, flush_seconds=60)
        status = self._wait_ready(self.engine)
        self.assertTrue(status.ready)
        self.assertEqual(status.docs, 1)
        self.assertEqual(self._search("outside").total, 1)
        self.assertEqual(self._search("内容搜索").total, 0)  # 旧范围内的文档已随范围变更摘除

    # ------------------------------------------------------------------ 分页缓存
    def test_snippet_cache_avoids_rereading_unchanged_files(self) -> None:
        """同一页重复搜索（换排序 / 翻页 / 重查）不再重复读盘生成命中卡片。"""
        spec = QuerySpec(keyword="python", scope="content")
        self.engine.search(spec, "rel", True, 0, 50)  # 预热：命中集、排序、卡片缓存
        with mock.patch.object(textio, "load_text", wraps=textio.load_text) as spy:
            again = self.engine.search(spec, "rel", True, 0, 50)
            by_name = self.engine.search(spec, "name", False, 0, 50)
        self.assertEqual(again.total, 3)
        self.assertEqual([r.name for r in by_name.rows], ["a.txt", "b.md", "c.log"])
        self.assertTrue(all(r.matches for r in again.rows))
        self.assertEqual(spy.call_count, 0)  # 卡片全部命中 LRU 缓存

    def test_search_reuses_cached_hits_and_invalidates(self) -> None:
        """同一条件翻页 / 换排序列只求一次倒排；索引代次变 → 缓存自然失效。"""
        calls = 0
        original = ContentIndex.match

        def counting(index_self: ContentIndex, groups: list[list[str]]):
            nonlocal calls
            calls += 1
            return original(index_self, groups)

        spec = QuerySpec(keyword="python", scope="content")
        with mock.patch.object(ContentIndex, "match", counting):
            first = self.engine.search(spec, "rel", True, 0, 1)
            second = self.engine.search(spec, "rel", True, 1, 1)
            by_name = self.engine.search(spec, "name", False, 0, 50)
            self.assertEqual(calls, 1)  # 翻页、换排序列都命中缓存
            self.assertEqual(first.total, 3)
            self.assertEqual(second.total, 3)
            self.assertEqual([r.name for r in by_name.rows], ["a.txt", "b.md", "c.log"])
            self.catalog.generation += 1  # 文件名索引代次变（如改名 / 路径变化）
            self.engine.search(spec, "rel", True, 0, 1)
            self.assertEqual(calls, 2)


if __name__ == "__main__":
    unittest.main()
