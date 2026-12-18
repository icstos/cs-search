"""内容索引（``infra/content``）的单元 / 集成测试 —— 纯标准库 ``unittest``，无需管理员。

运行（在项目根目录）::

    python -m unittest tests.test_content -v

覆盖：编码识别与二进制防护 → 分词 / 查询解析 → 倒排内存索引 → ``.csctx`` 读写 →
FRN 索引的内容辅助（FRN→槽位 / 子树 / 候选筛选 / 过滤）→ 内容引擎的启动对齐、
增量更新（改 / 删 / 目录事件整卷复核）、重启加载与范围变更。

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

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path and (_SRC / "csearch").exists():
    sys.path.insert(0, str(_SRC))

from csearch.infra.content import store, textio, tokenizer  # noqa: E402
from csearch.infra.content.engine import ContentIndexEngine  # noqa: E402
from csearch.infra.content.index import ContentIndex, make_stamp  # noqa: E402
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
        loaded.remove(200)  # 文档→词条 由倒排表反推，加载后仍可删
        self.assertIsNone(loaded.stamp_of(200))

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
    """只实现内容引擎用到的两个方法：``content_volumes`` / ``subscribe_changes``。"""

    def __init__(self, handle: VolumeHandle) -> None:
        self._handle = handle
        self.listeners: list = []

    def content_volumes(self) -> list[VolumeHandle]:
        return [self._handle]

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
        self.catalog = FakeCatalog(VolumeHandle(self.root, self.volume))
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
            self.assertTrue(row.snippet)
            self.assertGreaterEqual(row.matched, 1)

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


if __name__ == "__main__":
    unittest.main()