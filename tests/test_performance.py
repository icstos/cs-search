"""性能相关不变量与回归测试 —— 纯标准库 ``unittest``，无需管理员权限。

覆盖这次性能优化动过、以后最容易被改回退的几处：

1. **类型注解完整性**：``src/csearch`` 下每个函数（含方法 / 嵌套函数）的参数与返回值
   都有注解（AST 静态检查，无需第三方工具）；
2. **索引批量装载**：``from_scan`` → 落盘 → ``from_payload`` 往返后字段逐项一致
   （含 >4GiB 体积溢出表、分类位图、路径、增量后的名称序）；路径记忆化带压缩；
3. **查询与分页**：前缀 / 精确 / 子串 / 多词（含零拷贝的 ``_filter_token`` 三条分支）、
   密命中打表分支、按名称 / 大小升降序分页、单卷快速路径；
4. **编解码**：``common_prefix`` 与参考实现逐例一致；名前置编码 / 解码往返（含能走
   多字节 varint 的长名字）；
5. **命中卡片行号**：多处命中跨行时行号递增正确（线性计数，不再逐张重扫开头）；
6. **运行次数缓存**：写入（打开 +1 / 手动设次 / 重命名迁移）后缓存与数据库都一致；
7. **视图模型**：内容模式 ``row_offset`` 前缀和缓存、``on_scroll`` 不写可观测状态、
   连发滚动只起一个自动加载任务。

内容搜索的分页缓存测试在 ``tests/test_content.py::ContentEngineTests.
test_search_reuses_cached_hits_and_invalidates``（复用那里的临时文档夹具）。
"""

from __future__ import annotations

import ast
import asyncio
import os
import shutil
import sys
import tempfile
import unittest
from array import array
from pathlib import Path
from types import SimpleNamespace

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path and (_SRC / "csearch").exists():
    sys.path.insert(0, str(_SRC))

from csearch.infra.content.snippets import find_matches  # noqa: E402
from csearch.infra.mftidx import binfmt  # noqa: E402
from csearch.infra.mftidx.codec import common_prefix, read_varint, write_varint  # noqa: E402
from csearch.infra.mftidx.engine import (  # noqa: E402
    IndexManager,
    VolumeRuntime,
)
from csearch.infra.mftidx.mft import FLAG_DIR, ROOT_FRN, MftScan  # noqa: E402
from csearch.infra.mftidx.volume import CATEGORY_BITS, CAT_FOLDER, VolumeIndex  # noqa: E402
from csearch.models.constants import (  # noqa: E402
    CONTENT_CARD_COLUMNS,
    ROW_HEIGHT,
    content_item_height,
)
from csearch.models.entities import (  # noqa: E402
    EngineStatus,
    MatchCard,
    QuerySpec,
    ResultItem,
)
from csearch.viewmodel.search import SearchViewModel  # noqa: E402
from csearch.viewmodel.state import AppState  # noqa: E402

_ROOT = "C:\\"


# ===================================================================== 类型注解
class TypeAnnotationTests(unittest.TestCase):
    """所有函数都带完整注解：参数逐项标注 + 返回值标注。"""

    def test_every_function_is_fully_annotated(self) -> None:
        source_root = Path(__file__).resolve().parents[1] / "src" / "csearch"
        offenders: list[str] = []
        for path in sorted(source_root.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                args = [
                    *node.args.posonlyargs,
                    *node.args.args,
                    *node.args.kwonlyargs,
                    node.args.vararg,
                    node.args.kwarg,
                ]
                missing = [
                    arg.arg
                    for arg in args
                    if arg is not None
                    and arg.arg not in {"self", "cls"}
                    and arg.annotation is None
                ]
                if node.returns is None:
                    missing.append("->")
                if missing:
                    offenders.append(
                        f"{path.name}:{node.lineno} {node.name}({', '.join(missing)})"
                    )
        self.assertEqual(offenders, [], "存在未标注类型注解的函数")


# ===================================================================== 夹具
def _scan() -> MftScan:
    """一份小型合成 MFT 扫描结果（目录树 + 大小写 / 中文 / 溢出体积 / 硬链接）。"""
    scan = MftScan()

    def add(
        frn: int,
        parent: int,
        name: str,
        is_dir: bool = False,
        size: int = 0,
        mtime: int = 1,
    ) -> None:
        scan.names.append(name)
        scan.frn.append(frn)
        scan.parent.append(parent)
        scan.size.append(size)
        scan.mtime.append(mtime)
        scan.flags.append(FLAG_DIR if is_dir else 0)

    add(100, ROOT_FRN, "Projects", is_dir=True)
    add(110, 100, "Alpha", is_dir=True)
    add(120, 110, "readme.txt", size=120, mtime=1001)
    add(121, 110, "README.md", size=80, mtime=1002)
    add(122, 110, "notes-2026.TXT", size=5, mtime=1003)
    add(123, 110, "alpha-beta.txt", size=300, mtime=1009)
    add(130, 100, "beta", is_dir=True)
    add(131, 130, "data.bin", size=binfmt.SIZE_MAX + 50, mtime=1004)
    add(132, 130, "nested_report.xlsx", size=0, mtime=1005)
    add(140, ROOT_FRN, "rootfile.log", size=3, mtime=1006)
    add(141, ROOT_FRN, "Tool.exe", size=999, mtime=1007)
    add(150, 100, "中文 文档.txt", size=7, mtime=1008)
    # 同一个 FRN 两个名字（硬链接）：体积 / 时间属于记录，两条都要被 touch 刷到
    add(160, 100, "hard-a.txt", size=42, mtime=2000)
    add(160, 130, "hard-b.txt", size=42, mtime=2000)
    return scan


def _index() -> VolumeIndex:
    return VolumeIndex.from_scan(
        _ROOT, _scan(), serial=9, journal_id=3, next_usn=321, progress=None
    )


def _spec(keyword: str, **extra: object) -> QuerySpec:
    defaults: dict[str, object] = {
        "keyword": keyword,
        "category": "all",
        "time_range": "any",
        "size_range": "any",
        "regex": False,
        "exclude": (),
        "scope": "name",
        "path": "",
    }
    defaults.update(extra)
    return QuerySpec(**defaults)  # type: ignore[arg-type]


def _names(index: VolumeIndex, hits: array) -> list[str]:
    rows = index.rows(hits)
    return [row.name for row in rows]


# ===================================================================== 索引装载 / 路径
class VolumeIndexLoadTests(unittest.TestCase):
    def test_scan_save_load_roundtrip_is_identical(self) -> None:
        built = _index()
        tmp = tempfile.mkdtemp(prefix="cs_perf_")
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "C_test.csidx")
        written = built.save(path)
        self.assertGreater(written, binfmt.HEADER_SIZE)
        payload = binfmt.load(path)
        self.assertIsNotNone(payload)
        assert payload is not None
        loaded = VolumeIndex.from_payload(_ROOT, payload)

        self.assertEqual(loaded.count, built.count)
        self.assertEqual(loaded.serial, 9)
        self.assertEqual(loaded.journal_id, 3)
        self.assertEqual(loaded.next_usn, 321)
        # 分类位图懒构建：刚加载 / 刚构建完都是 None，首次分类过滤时才生成
        self.assertIsNone(loaded._cat)  # noqa: SLF001
        cat = loaded._category_column()  # noqa: SLF001
        self.assertEqual(cat, built._category_column())  # noqa: SLF001
        self.assertEqual(loaded._flags, built._flags)  # noqa: SLF001
        slots = array("I", range(built.count))
        self.assertEqual(loaded.rows(slots), built.rows(slots))
        # 溢出体积（>4GiB）跨"落盘-加载"不丢
        data = {row.name: row for row in loaded.rows(slots)}["data.bin"]
        self.assertEqual(data.size, binfmt.SIZE_MAX + 50)
        # 分类位图：目录 = folder，xlsx = doc，bin = 无分类
        by_name = {row.name: slot for slot, row in enumerate(loaded.rows(slots))}
        self.assertEqual(cat[by_name["Alpha"]], CAT_FOLDER)
        self.assertTrue(cat[by_name["nested_report.xlsx"]] & CATEGORY_BITS["doc"])
        self.assertEqual(cat[by_name["data.bin"]], 0)
        # 懒构建前新增的槽位也要能同步进分类列（追加时维护，列长始终与 flags 一致）
        loaded.add(9999, 100, "later.XLSX", is_dir=False, size=1, mtime_code=1)
        cat = loaded._category_column()  # noqa: SLF001
        self.assertEqual(len(cat), len(loaded._flags))  # noqa: SLF001
        self.assertTrue(cat[loaded.count - 1] & CATEGORY_BITS["doc"])

    def test_load_fold_column_handles_casefold_length_change(self) -> None:
        """名字含「casefold 后字节数变化」的字符（ﬁ → fi）时，整块折叠回退逐条重建。"""
        scan = MftScan()
        for i, name in enumerate(["ﬁle.txt", "normal.txt", "中文名字.TXT", "ßeta.md"]):
            scan.names.append(name)
            scan.frn.append(1000 + i)
            scan.parent.append(ROOT_FRN)
            scan.size.append(0)
            scan.mtime.append(1)
            scan.flags.append(0)
        built = VolumeIndex.from_scan(_ROOT, scan, serial=1, journal_id=1, next_usn=0)
        tmp = tempfile.mkdtemp(prefix="cs_perf_fold_")
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "C_fold.csidx")
        built.save(path)
        payload = binfmt.load(path)
        assert payload is not None
        loaded = VolumeIndex.from_payload(_ROOT, payload)
        for attr in ("_name", "_fold", "_name_off", "_name_len", "_fold_off", "_fold_len"):  # noqa: SLF001
            self.assertEqual(getattr(loaded, attr), getattr(built, attr), attr)
        # 折叠名修正后仍能按 casefold 搜到（ﬁ → fi、非 ASCII 中文）
        for needle, expected in (("file.txt", "ﬁle.txt"), ("中文", "中文名字.TXT"), ("ßeta", "ßeta.md")):
            hits = loaded.match(_spec(needle), 0)
            assert hits is not None
            self.assertEqual(_names(loaded, hits), [expected], needle)

    def test_path_compression_caches_every_level(self) -> None:
        index = _index()
        self.assertEqual(index.dir_path(130), "C:\\Projects\\beta")
        self.assertEqual(index.dir_path(110), "C:\\Projects\\Alpha")
        # 上溯经过的每一级都被记进缓存（不只起点）
        self.assertIn(100, index._paths)  # noqa: SLF001
        self.assertIn(110, index._paths)  # noqa: SLF001
        # 目录改名 / 增删后缓存失效，子项路径跟着新父链走
        self.assertTrue(index.remove(100, "Alpha"))
        index.add(110, 100, "Renamed", is_dir=True, size=0, mtime_code=0)
        slot = index.lookup_slot(120)  # readme.txt（父目录 = 被改名的 110）
        assert slot is not None
        self.assertEqual(index.entry(slot).full_path, "C:\\Projects\\Renamed\\readme.txt")
        self.assertEqual(index.dir_path(130), "C:\\Projects\\beta")

    def test_hardlink_group_touch_updates_every_name(self) -> None:
        index = _index()
        self.assertTrue(index.touch(100, "hard-a.txt", size=777, mtime_code=5555))
        rows = index.rows(array("I", range(index.count)))
        hard = {row.name: row for row in rows if row.name.startswith("hard-")}
        self.assertEqual({row.size for row in hard.values()}, {777})
        self.assertEqual({row.mtime_code for row in hard.values()}, {5555})

    def test_to_payload_names_are_lazy_and_in_name_order(self) -> None:
        index = _index()
        payload, names = index.to_payload()
        self.assertEqual(payload.entry_count, index.count)
        self.assertEqual(len(names), index.count)
        expected = [
            row.name.encode("utf-8") for row in index.rows(array("I", index._order))  # noqa: SLF001
        ]
        self.assertEqual(list(names), expected)


# ===================================================================== 查询 / 分页
class VolumeQueryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.index = _index()
        self.now = 1_800_000_000.0

    def _hits(self, keyword: str, **extra: object) -> list[str]:
        hits = self.index.match(_spec(keyword, **extra), self.now)
        self.assertIsNotNone(hits)
        assert hits is not None
        return _names(self.index, hits)

    def test_prefix_exact_substring_and_filters(self) -> None:
        hits = self._hits("read*")
        self.assertEqual(len(hits), 2)
        self.assertEqual(hits, ["README.md", "readme.txt"])  # 名称序（casefold）
        self.assertEqual(self._hits('"readme.md"'), ["README.md"])
        self.assertEqual(self._hits("report"), ["nested_report.xlsx"])
        self.assertEqual(self._hits("中文"), ["中文 文档.txt"])
        # 分类 / 大小过滤（SKIP 无分类）
        self.assertEqual(
            sorted(self._hits("read*", category="doc")), ["README.md", "readme.txt"]
        )
        self.assertEqual(self._hits("read*", category="pic"), [])
        self.assertEqual(self._hits("data", category="archive"), [])

    def test_multi_token_filter_branches(self) -> None:
        # 子串 + 子串
        self.assertEqual(self._hits("read md"), ["README.md"])
        # 前缀 + 前缀（第二段走 _filter_token 的 prefix 分支）
        self.assertEqual(self._hits("alpha* alpha-b*"), ["alpha-beta.txt"])
        # 精确 + 精确（第二段走 exact 分支）
        self.assertEqual(self._hits('"readme.md" "readme.md"'), ["README.md"])
        # 没有任何共同词 → 空
        self.assertEqual(self._hits("alpha read"), [])
        # 多词结果保持名称序
        two = self._hits("read .")  # README.md 与 readme.txt
        self.assertEqual(two, ["README.md", "readme.txt"])

    def test_dense_hit_set_uses_mask_scan_and_stays_name_ordered(self) -> None:
        scan = MftScan()

        def add(frn: int, name: str) -> None:
            scan.names.append(name)
            scan.frn.append(frn)
            scan.parent.append(ROOT_FRN)
            scan.size.append(0)
            scan.mtime.append(1)
            scan.flags.append(0)

        for i in range(40):
            add(1000 + i, f"x-match-{i:02d}.txt")
        for i in range(60):
            add(2000 + i, f"other-{i:02d}.txt")
        index = VolumeIndex.from_scan(_ROOT, scan, serial=1, journal_id=1, next_usn=0)
        hits = index.match(_spec("x-match"), self.now)
        assert hits is not None
        self.assertGreater(len(hits) * 5, len(index._order))  # noqa: SLF001
        self.assertEqual(_names(index, hits), [f"x-match-{i:02d}.txt" for i in range(40)])

    def test_substring_hint_scan_matches_brute_force_with_dead_slots(self) -> None:
        """密集子串：窗口提示二分（_SLOT_HINT）与删除端口径均与暴力参考逐条一致。"""
        scan = MftScan()

        def add(frn: int, name: str) -> None:
            scan.names.append(name)
            scan.frn.append(frn)
            scan.parent.append(ROOT_FRN)
            scan.size.append(0)
            scan.mtime.append(1)
            scan.flags.append(0)

        for i in range(120):
            add(1000 + i, f"needle-{i:03d}-needle.txt")  # 名字里出现两次
        for i in range(60):
            add(3000 + i, f"other-{i:03d}.txt")
        # 跨名字边界的假命中：「abcde」+「fghij」拼成 blob 里的 “abcdefghij”，
        # 搜索 “ef” 只有跨边界那一种出现方式 — 必须不命中。
        add(4000, "abcde")
        add(4001, "fghij")
        index = VolumeIndex.from_scan(_ROOT, scan, serial=1, journal_id=1, next_usn=0)
        # 删掉一部分（制造 dead 槽位）：命中集仍要只含活条目、且保持名称序
        for i in range(0, 120, 3):
            self.assertTrue(index.remove(ROOT_FRN, f"needle-{i:03d}-needle.txt"))
        alive = index.rows(index._order)  # noqa: SLF001 —— 名称序的活条目
        for needle in ("needle", "ef", "n"):
            hits = index.match(_spec(needle), self.now)
            assert hits is not None
            got = [row.name for row in index.rows(hits)]
            self.assertEqual(got, [row.name for row in alive if needle in row.name], needle)
            self.assertEqual(len(got), len(set(got)), needle)
        self.assertEqual(len(index.match(_spec("n"), self.now) or ()), 80)  # 密集 → 走打表

    def test_prefix_fast_path_filters_dead_and_dense_order_is_stable(self) -> None:
        hits = self.index.match(_spec("read*"), self.now)
        assert hits is not None
        self.assertEqual(_names(self.index, hits), ["README.md", "readme.txt"])
        self.assertTrue(self.index.remove(110, "README.md"))
        hits = self.index.match(_spec("read*"), self.now)
        assert hits is not None
        self.assertEqual(_names(self.index, hits), ["readme.txt"])
        # 稀疏 / 密集两条整理路径（排序 vs 掩码扫）对同一集合结果一致
        slots = array("I", reversed(self.index._order))  # noqa: SLF001
        self.assertEqual(
            list(self.index._in_name_order(slots)),  # noqa: SLF001
            list(self.index._order),  # noqa: SLF001
        )

    def test_page_orders_and_slices(self) -> None:
        hits = self.index.match(_spec("read*"), self.now)
        assert hits is not None
        self.assertEqual(
            _names(self.index, self.index.page(hits, "name", False, 0, 10)["slots"]),
            ["README.md", "readme.txt"],
        )
        self.assertEqual(
            _names(self.index, self.index.page(hits, "name", True, 0, 10)["slots"]),
            ["readme.txt", "README.md"],
        )
        self.assertEqual(
            _names(self.index, self.index.page(hits, "size", True, 0, 10)["slots"]),
            ["readme.txt", "README.md"],
        )
        # 分页切片：第二页只剩 1 条
        self.assertEqual(
            _names(self.index, self.index.page(hits, "name", False, 1, 10)["slots"]),
            ["readme.txt"],
        )
        self.assertEqual(self.index.page(hits, "name", False, 5, 10)["total"], 2)

    def test_single_volume_manager_matches_direct_page(self) -> None:
        manager = IndexManager("", volumes=[], offline=True)
        manager._volumes = [  # noqa: SLF001
            VolumeRuntime(root=_ROOT, path="", serial=9, index=self.index)
        ]
        manager._status = EngineStatus(available=True, ready=True, message="", progress=1.0)  # noqa: SLF001
        spec = _spec("read*")
        outcome = manager.search(spec, "name", False, 0, 50)
        self.assertEqual(outcome.total, 2)
        self.assertEqual([row.name for row in outcome.rows], ["README.md", "readme.txt"])
        self.assertTrue(all(row.full_path.startswith("C:\\Projects\\Alpha\\") for row in outcome.rows))
        # 第二页 / 大小降序与直接走 VolumeIndex.page 一致
        page = manager.search(spec, "size", True, 0, 1)
        self.assertEqual([row.name for row in page.rows], ["readme.txt"])
        self.assertEqual(page.total, 2)


# ===================================================================== 编解码
class CodecTests(unittest.TestCase):
    @staticmethod
    def _reference(a: bytes, b: bytes) -> int:
        return len(os.path.commonprefix([a, b]))

    def test_common_prefix_matches_reference(self) -> None:
        pairs = [
            (b"", b""),
            (b"", b"abc"),
            (b"abc", b""),
            (b"abc", b"abc"),
            (b"readme.md", b"readme.txt"),
            (b"abcdefghijklmnop", b"abcdefghijklmnoq"),
            ("中文名字.txt".encode(), "中文名字.TXT".encode()),
            (b"\x00\x00abc", b"\x00\x00abd"),
            (b"\x00\x01", b"\x00\x02"),
            (b"x" * 255, b"x" * 254 + b"y"),
        ]
        for a, b in pairs:
            with self.subTest(a=a, b=b):
                self.assertEqual(common_prefix(a, b), self._reference(a, b))

    def test_encode_names_matches_varint_reference_and_roundtrips(self) -> None:
        names = sorted(
            [
                b"a.txt",
                b"aa.txt",
                b"ab.txt",
                "中文名字.txt".encode("utf-8"),
                ("z" * 200 + ".txt").encode("ascii"),  # 后缀长 >127 → 多字节 varint
            ]
        )
        blob, blocks = binfmt.encode_names(names)
        # 参考实现：用 codec.write_varint 逐条重写一遍，必须逐字节一致
        ref = bytearray()
        ref_blocks = array("I")
        prev = b""
        for i, name in enumerate(names):
            if i % binfmt.NAMES_PER_BLOCK == 0:
                ref_blocks.append(len(ref))
                prev = b""
                shared = 0
            else:
                shared = self._reference(prev, name)
            write_varint(ref, shared)
            write_varint(ref, len(name) - shared)
            ref += name[shared:]
            prev = name
        ref_blocks.append(len(ref))
        self.assertEqual(blob, bytes(ref))
        self.assertEqual(blocks, ref_blocks)
        payload = binfmt.IndexPayload(
            entry_count=len(names), names_blob=blob, block_off=blocks
        )
        decoded = list(binfmt.iter_names(payload))
        self.assertEqual(decoded, names)
        # 旁证：手写 varint 与解码器互逆
        buf = bytearray()
        for value in (0, 1, 127, 128, 300, 16384, 1 << 32):
            buf.clear()
            write_varint(buf, value)
            decoded_value, pos = read_varint(bytes(buf), 0)
            self.assertEqual((decoded_value, pos), (value, len(buf)))


# ===================================================================== 命中卡片行号
class SnippetLineTests(unittest.TestCase):
    def test_lines_increment_across_many_matches(self) -> None:
        text = "\n".join(
            f"line {i}: needle here and needle again" for i in range(1, 41)
        )
        cards = find_matches(text, ["needle"])
        self.assertEqual(len(cards), 80)
        self.assertEqual([c.line for c in cards], [i for i in range(1, 41) for _ in (0, 1)])

    def test_multiple_newlines_before_match(self) -> None:
        text = "first\n\n\nthird needle\n\nneedle"
        cards = find_matches(text, ["needle"])
        self.assertEqual([c.line for c in cards], [4, 6])


# ===================================================================== 运行次数缓存
class RunHistoryCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        from sqlmodel import create_engine

        from csearch.infra import run_history as rh

        self.rh = rh
        self.tmp = tempfile.mkdtemp(prefix="cs_hist_perf_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        previous = rh._engine
        self.addCleanup(setattr, rh, "_engine", previous)
        rh._engine = create_engine(
            f"sqlite:///{Path(self.tmp, 'runs.db').as_posix()}",
            connect_args={"check_same_thread": False},
        )

    def test_cache_stays_consistent_with_writes(self) -> None:
        repo = self.rh.SqliteRunHistory()
        repo.init_db()
        repo.set_count("C:\\a.txt", 3)  # 缓存尚未加载：只写库
        self.assertEqual(repo.get_counts(["C:\\a.txt"]), {"C:\\a.txt": 3})  # 首次读入缓存
        repo.increment(["C:\\a.txt", "C:\\b.txt"])  # 已有 +1、新增记 1
        self.assertEqual(
            repo.get_counts(["C:\\a.txt", "C:\\b.txt", "C:\\missing"]),
            {"C:\\a.txt": 4, "C:\\b.txt": 1},
        )
        repo.set_count("C:\\a.txt", 10)
        self.assertEqual(repo.get_counts(["C:\\a.txt"]), {"C:\\a.txt": 10})
        repo.rename_path("C:\\a.txt", "C:\\c.txt")
        self.assertEqual(repo.get_counts(["C:\\a.txt"]), {})
        self.assertEqual(repo.get_counts(["C:\\c.txt"]), {"C:\\c.txt": 10})
        # 换一个实例读库（不靠缓存）：写操作确实落盘了
        fresh = self.rh.SqliteRunHistory()
        self.assertEqual(fresh.get_counts(["C:\\c.txt", "C:\\b.txt"]), {"C:\\c.txt": 10, "C:\\b.txt": 1})


# ===================================================================== 视图模型
class EngineStatusDedupeTests(unittest.TestCase):
    def test_repeated_snapshot_does_not_rewrite_observable_state(self) -> None:
        from csearch.viewmodel.session import SessionViewModel

        class CountingState(SimpleNamespace):
            writes = 0

            def __setattr__(self, name: str, value: object) -> None:
                object.__setattr__(self, name, value)
                if name.startswith("engine_"):
                    object.__setattr__(self, "writes", self.writes + 1)

        state = CountingState(
            engine_ok=True,
            engine_ready=False,
            engine_msg="",
            engine_progress=-1.0,
            engine_action="",
            engine_count=0,
            engine_readonly=False,
        )
        toasts: list[str] = []
        services = SimpleNamespace(toast=toasts.append)
        ctx = SimpleNamespace(state=state, services=services)
        vm = SessionViewModel(ctx)  # type: ignore[arg-type]
        status = EngineStatus(
            available=True, ready=True, message="C: · 1 项", progress=1.0, action="", count=1
        )
        vm.apply_engine_status(status)
        first = state.writes
        self.assertGreater(first, 0)
        vm.apply_engine_status(status)
        self.assertEqual(state.writes, first)  # 快照未变：零赋值（observable 赋值即通知）
        vm.apply_engine_status(
            EngineStatus(
                available=True, ready=True, message="C: · 2 项", progress=1.0,
                action="", count=2,
            )
        )
        self.assertGreater(state.writes, first)


def _content_item(path: str, matches: int) -> ResultItem:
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
        matches=tuple(MatchCard(1, "a ", "hit", " b") for _ in range(matches)),
    )


class SearchViewModelPerfTests(unittest.TestCase):
    def _vm(self) -> tuple[SearchViewModel, AppState, SimpleNamespace]:
        state = AppState()
        services = SimpleNamespace(
            wheel_acc=0.0,
            max_extent=0.0,
            viewport=0.0,
            window=SimpleNamespace(viewport_size=lambda: (0.0, 0.0)),
        )
        ctx = SimpleNamespace(state=state, services=services)
        return SearchViewModel(ctx), state, services  # type: ignore[arg-type]

    def test_content_row_offset_uses_prefix_cache(self) -> None:
        vm, state, _services = self._vm()
        state.scope = "content"
        state.card_columns = CONTENT_CARD_COLUMNS
        state.results = [
            _content_item("C:\\a.txt", 0),
            _content_item("C:\\b.txt", 7),
            _content_item("C:\\c.txt", 10),
        ]
        expanded = {"C:\\c.txt"}
        state.expanded_matches = expanded
        expected = 0
        for i, item in enumerate(state.results):
            self.assertEqual(vm.row_offset(i), float(expected))
            expected += content_item_height(
                len(item.matches), item.full_path in expanded, CONTENT_CARD_COLUMNS
            )
        self.assertEqual(vm.row_offset(3), float(expected))  # 末项之后 = 总高度
        first = vm._content_offsets()  # noqa: SLF001
        self.assertIs(vm._content_offsets(), first)  # noqa: SLF001 —— 输入未变：同一缓存对象
        # 收起最后一篇（它变矮）→ 前缀和重算：总高度变小，前面几行的偏移不变
        state.expanded_matches = set()
        self.assertLess(vm.row_offset(3), float(expected))
        self.assertEqual(vm.row_offset(2), first[2])
        self.assertEqual(vm.row_offset(0), 0.0)
        # 文件名模式仍是定高
        state.scope = "name"
        self.assertEqual(vm.row_offset(3), float(3 * ROW_HEIGHT))

    def test_on_scroll_writes_runtime_not_observable_state(self) -> None:
        vm, state, services = self._vm()
        state.results = [_content_item(f"C:\\r{i}.txt", 0) for i in range(20)]
        state.total = 20
        state.last_query = _spec("a")
        vm.on_scroll(120.0, 480.0, 360.0)
        self.assertEqual(services.wheel_acc, 120.0)  # 20*30+8-360=248，120 在范围内
        self.assertEqual(services.max_extent, 480.0)
        self.assertEqual(services.viewport, 360.0)
        self.assertFalse(hasattr(state, "max_ext"))

    def test_scroll_burst_starts_only_one_load_task(self) -> None:
        vm, state, _services = self._vm()
        # 内容高 = 50*30 + 8 = 1508，视口 360 → 可滚 1148；900+360 已进入触底阈值
        state.results = [_content_item(f"C:\\r{i}.txt", 0) for i in range(50)]
        state.total = 1000
        state.last_query = _spec("a")
        started = 0

        async def slow_load() -> None:
            nonlocal started
            started += 1
            await asyncio.sleep(0.05)

        vm.load_more = slow_load  # type: ignore[method-assign]

        async def burst() -> None:
            for _ in range(5):
                vm.on_scroll(900.0, 1000.0, 360.0)
            await asyncio.sleep(0.01)

        asyncio.run(burst())
        self.assertEqual(started, 1)


if __name__ == "__main__":
    unittest.main()