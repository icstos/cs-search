"""前置路径搜索（「C:\\路径 关键词」）的回归测试 —— 纯标准库 ``unittest``。

覆盖三块：
1. ``models.querypath.split_path_prefix``：搜索框文本 → ``(路径限定, 关键词)`` 的纯解析；
2. ``QuerySpec.path`` 在 ``VolumeIndex.match`` / ``filter_slots`` 里的路径限定过滤；
3. ``IndexManager`` 入口的 ``build_query`` 正确把路径从关键词里拆出来。

不碰真卷：直接构造 ``VolumeIndex``。
"""

from __future__ import annotations

import sys
import time
import unittest
from array import array
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path and (_SRC / "csearch").exists():
    sys.path.insert(0, str(_SRC))

from csearch.infra.mftidx.engine import MftIndexEngine  # noqa: E402
from csearch.infra.mftidx.mft import FLAG_DIR, ROOT_FRN, MftScan  # noqa: E402
from csearch.infra.mftidx.volume import VolumeIndex  # noqa: E402
from csearch.models.entities import QuerySpec  # noqa: E402
from csearch.models.querypath import normalize_path, split_path_prefix  # noqa: E402

_ROOT = "C:\\"


def _volume() -> VolumeIndex:
    scan = MftScan()

    def add(frn: int, parent: int, name: str, is_dir: bool) -> None:
        scan.names.append(name)
        scan.frn.append(frn)
        scan.parent.append(parent)
        scan.size.append(0)
        scan.mtime.append(1)
        scan.flags.append(FLAG_DIR if is_dir else 0)

    add(100, ROOT_FRN, "projects", True)
    add(110, 100, "cs-music-player", True)
    add(120, 100, "cs-search", True)
    add(130, 110, "曹格 - 上海滩.flac", False)
    add(140, 120, "main.py", False)
    add(145, 120, "notes.txt", False)
    add(150, 110, "readme.txt", False)
    add(160, ROOT_FRN, "projects.txt", False)
    return VolumeIndex.from_scan(_ROOT, scan, serial=1, journal_id=1, next_usn=0)


class QueryPathParserTests(unittest.TestCase):
    def test_path_then_keyword(self) -> None:
        path, keyword = split_path_prefix(
            "C:\\Users\\Shawn\\Desktop\\cstos\\projects\\cs-music-player 上海滩"
        )
        self.assertEqual(path, "C:\\Users\\Shawn\\Desktop\\cstos\\projects\\cs-music-player")
        self.assertEqual(keyword, "上海滩")

    def test_path_only(self) -> None:
        path, keyword = split_path_prefix("C:\\Users\\Shawn\\Desktop\\cstos\\projects")
        self.assertEqual(path, "C:\\Users\\Shawn\\Desktop\\cstos\\projects")
        self.assertEqual(keyword, "")

    def test_quoted_path_with_spaces(self) -> None:
        path, keyword = split_path_prefix('"C:\\Program Files\\My App" config x')
        self.assertEqual(path, "C:\\Program Files\\My App")
        self.assertEqual(keyword, "config x")

    def test_forward_slashes_and_trailing_backslash_normalized(self) -> None:
        path, keyword = split_path_prefix("C:/Users/Shawn/projects/ 报告")
        self.assertEqual(path, "C:\\Users\\Shawn\\projects")
        self.assertEqual(keyword, "报告")

    def test_drive_root_kept(self) -> None:
        self.assertEqual(split_path_prefix("C:\\ windows"), ("C:\\", "windows"))

    def test_quoted_exact_name_not_treated_as_path(self) -> None:
        path, keyword = split_path_prefix('"My File.txt"')
        self.assertEqual(path, "")
        self.assertEqual(keyword, '"My File.txt"')

    def test_plain_keyword_untouched(self) -> None:
        self.assertEqual(split_path_prefix("上海滩"), ("", "上海滩"))
        self.assertEqual(split_path_prefix("report*.xlsx"), ("", "report*.xlsx"))

    def test_normalize_path(self) -> None:
        self.assertEqual(normalize_path(' "D:/work/notes/" '), "D:\\work\\notes")
        self.assertEqual(normalize_path("D:\\"), "D:\\")


class PathScopeMatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.index = _volume()
        self.now = time.time()

    def _frns(self, hits) -> set[int]:
        if hits is None:
            return set()
        return {self.index._frn[slot] for slot in hits}  # noqa: SLF001

    def test_keyword_restricted_to_path(self) -> None:
        spec = QuerySpec(keyword="readme", path="C:\\projects\\cs-music-player")
        self.assertEqual(self._frns(self.index.match(spec, self.now)), {150})
        # 同样的关键词换个路径：命中 rerun 也不能被命中缓存串味
        spec2 = QuerySpec(keyword="readme", path="C:\\projects\\cs-search")
        self.assertEqual(self._frns(self.index.match(spec2, self.now)), set())

    def test_path_case_insensitive(self) -> None:
        spec = QuerySpec(keyword="main", path="c:\\PROJECTS\\CS-SEARCH")
        self.assertEqual(self._frns(self.index.match(spec, self.now)), {140})

    def test_path_only_lists_whole_subtree_including_folder_itself(self) -> None:
        spec = QuerySpec(keyword="", path="C:\\projects\\cs-music-player")
        hits = self.index.match(spec, self.now)
        # 限定目录自身 + 直接文件
        self.assertEqual(self._frns(hits), {110, 130, 150})

    def test_nested_subtree(self) -> None:
        spec = QuerySpec(keyword="", path="C:\\projects")
        self.assertEqual(self._frns(self.index.match(spec, self.now)), {100, 110, 120, 130, 140, 145, 150})
        # 卷根下的 projects.txt（名字含 projects，但不在 projects 目录里）不应出现
        self.assertNotIn(160, self._frns(self.index.match(spec, self.now)))

    def test_unknown_or_other_volume_path_is_empty_not_none(self) -> None:
        for path in ("C:\\nope", "D:\\projects"):
            hits = self.index.match(QuerySpec(keyword="", path=path), self.now)
            self.assertIsNotNone(hits)
            self.assertEqual(list(hits), [])

    def test_filter_slots_also_applies_path(self) -> None:
        slots = array(
            "I",
            [self.index.lookup_slot(frn) for frn in (130, 140, 150)],
        )
        hits = self.index.filter_slots(
            slots, QuerySpec(keyword="x", path="C:\\projects\\cs-music-player"), self.now
        )
        self.assertEqual(self._frns(hits), {130, 150})

    def test_path_subtree_cache_invalidated_by_new_subdirectory(self) -> None:
        spec = QuerySpec(keyword="", path="C:\\projects\\cs-music-player")
        before = self._frns(self.index.match(spec, self.now))
        self.assertNotIn(190, before)
        self.index.add(180, 110, "nested", is_dir=True, size=0, mtime_code=0)
        self.index.add(190, 180, "song.flac", is_dir=False, size=1, mtime_code=0)
        after = self._frns(self.index.match(spec, self.now))
        self.assertEqual(after, {110, 130, 150, 180, 190})


class BuildQueryPathTests(unittest.TestCase):
    def test_build_query_splits_path_prefix(self) -> None:
        spec = MftIndexEngine.build_query(
            "C:\\Users\\Shawn\\Desktop\\cstos\\projects\\cs-music-player 上海滩",
            "all",
            "any",
            "any",
        )
        self.assertEqual(
            spec.path, "C:\\Users\\Shawn\\Desktop\\cstos\\projects\\cs-music-player"
        )
        self.assertEqual(spec.keyword, "上海滩")

    def test_build_query_without_path_keeps_keyword(self) -> None:
        spec = MftIndexEngine.build_query(" 上海滩 ", "all", "any", "any")
        self.assertEqual(spec.path, "")
        self.assertEqual(spec.keyword, "上海滩")

    def test_build_query_regex_on_remaining_pattern(self) -> None:
        spec = MftIndexEngine.build_query(
            "C:\\projects\\cs-search ^main\\.py$", "all", "any", "any", regex=True
        )
        self.assertEqual(spec.path, "C:\\projects\\cs-search")
        self.assertEqual(spec.keyword, "^main\\.py$")
        self.assertTrue(spec.regex)

    def test_build_query_path_only(self) -> None:
        spec = MftIndexEngine.build_query("C:\\projects\\cs-search", "all", "any", "any")
        self.assertEqual(spec.path, "C:\\projects\\cs-search")
        self.assertEqual(spec.keyword, "")


if __name__ == "__main__":
    unittest.main()