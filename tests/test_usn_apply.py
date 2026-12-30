"""USN 增量回放（``IndexManager._apply_records``）的回归测试 —— 纯标准库 ``unittest``。

背景（一个真实 BUG）：「新建/移动后的文件搜不到，或结果路径异常（打开文件夹失败
WinError 2，中间少文件夹层级）」。旧实现先在整批记录前给每个 FRN 全局挑一个最长的
CREATE/RENAME_NEW 名字（本意是去掉 8.3 短名/长名重复），于是同一批里「先用长名字
创建、随后改名成较短名字」时，RENAME_NEW 被当成重复跳过、RENAME_OLD 又把刚插入的
长名字删掉 —— 文件/目录从索引里彻底消失；目录消失后它的子项还在索引里，拼路径时
父链断掉，显示成缺层级 / 打开文件夹报 WinError 2。

这里不碰真卷：直接构造 ``VolumeIndex`` 与 ``UsnRecord`` 调 ``_apply_records``。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path and (_SRC / "csearch").exists():
    sys.path.insert(0, str(_SRC))

from csearch.infra.mftidx.engine import IndexManager  # noqa: E402
from csearch.infra.mftidx.mft import FLAG_DIR, ROOT_FRN, MftScan  # noqa: E402
from csearch.infra.mftidx.usn import (  # noqa: E402
    REASON_FILE_CREATE,
    REASON_FILE_DELETE,
    REASON_RENAME_NEW_NAME,
    REASON_RENAME_OLD_NAME,
    UsnRecord,
)
from csearch.infra.mftidx.volume import VolumeIndex  # noqa: E402
from csearch.models.entities import QuerySpec  # noqa: E402

_ATTR_DIR = 0x10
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
    return VolumeIndex.from_scan(_ROOT, scan, serial=1, journal_id=1, next_usn=0)


def _rec(
    frn: int,
    parent: int,
    name: str,
    reason: int,
    *,
    is_dir: bool = False,
) -> UsnRecord:
    return UsnRecord(
        frn=frn,
        parent=parent,
        usn=0,
        reason=reason,
        attributes=_ATTR_DIR if is_dir else 0,
        name=name,
    )


class UsnApplyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.manager = IndexManager("", volumes=[], offline=True)
        self.index = _volume()

    def _apply(self, records: list[UsnRecord]) -> tuple[int, set[int], bool]:
        return self.manager._apply_records(self.index, records)

    def _alive_names(self, frn: int) -> list[str]:
        names: list[str] = []
        for slot in range(len(self.index._frn)):  # noqa: SLF001
            if self.index._frn[slot] != frn or self.index._dead[slot]:  # noqa: SLF001
                continue
            start = self.index._name_off[slot]  # noqa: SLF001
            length = self.index._name_len[slot]  # noqa: SLF001
            names.append(bytes(self.index._name[start : start + length]).decode())  # noqa: SLF001
        return names

    # ---- 根因场景
    def test_create_long_then_rename_shorter_in_same_batch(self) -> None:
        """先创建成长临时名，同批里再改名成短名字：最终条目必须保留。"""
        records = [
            _rec(110, 100, "very-long-temp-folder-name", REASON_FILE_CREATE, is_dir=True),
            _rec(120, 110, "another-long-temp-folder-name", REASON_FILE_CREATE, is_dir=True),
            _rec(130, 120, "song_temp_long_download_name_1234567890.flac", REASON_FILE_CREATE),
            _rec(110, 100, "very-long-temp-folder-name", REASON_RENAME_OLD_NAME, is_dir=True),
            _rec(110, 100, "music", REASON_RENAME_NEW_NAME, is_dir=True),
            _rec(120, 110, "another-long-temp-folder-name", REASON_RENAME_OLD_NAME, is_dir=True),
            _rec(120, 110, "重复文件夹", REASON_RENAME_NEW_NAME, is_dir=True),
            _rec(130, 120, "song_temp_long_download_name_1234567890.flac", REASON_RENAME_OLD_NAME),
            _rec(130, 120, "曹格 - 上海滩.flac", REASON_RENAME_NEW_NAME),
        ]
        self._apply(records)
        self.assertEqual(self._alive_names(110), ["music"])
        self.assertEqual(self._alive_names(120), ["重复文件夹"])
        self.assertEqual(self._alive_names(130), ["曹格 - 上海滩.flac"])
        slot = self.index.lookup_slot(130)
        self.assertIsNotNone(slot)
        assert slot is not None
        self.assertEqual(
            self.index.entry(slot).full_path,
            "C:\\projects\\music\\重复文件夹\\曹格 - 上海滩.flac",
        )
        hits = self.index.match(QuerySpec(keyword="上海滩"), 0)
        self.assertEqual(list(hits), [slot])

    def test_move_directory_in_same_batch_fixes_child_path(self) -> None:
        """目录移动（改名）后，已存在的子项路径必须跟着新父链走，不能断链。"""
        self._apply(
            [
                _rec(110, 100, "old", REASON_FILE_CREATE, is_dir=True),
                _rec(130, 110, "child.txt", REASON_FILE_CREATE),
            ]
        )
        self._apply(
            [
                _rec(120, 100, "music", REASON_FILE_CREATE, is_dir=True),
                _rec(110, 100, "old", REASON_RENAME_OLD_NAME, is_dir=True),
                _rec(110, 120, "重复文件夹", REASON_RENAME_NEW_NAME, is_dir=True),
            ]
        )
        slot = self.index.lookup_slot(130)
        self.assertIsNotNone(slot)
        assert slot is not None
        self.assertEqual(
            self.index.entry(slot).full_path,
            "C:\\projects\\music\\重复文件夹\\child.txt",
        )

    # ---- 8.3 长短名去重仍要生效
    def test_short_alias_after_long_name_is_skipped(self) -> None:
        self._apply(
            [
                _rec(140, 100, "My Long Document Name.txt", REASON_FILE_CREATE),
                _rec(140, 100, "MYLONG~1.TXT", REASON_FILE_CREATE),
            ]
        )
        self.assertEqual(self._alive_names(140), ["My Long Document Name.txt"])

    def test_short_alias_before_long_name_is_replaced(self) -> None:
        self._apply(
            [
                _rec(140, 100, "MYLONG~1.TXT", REASON_FILE_CREATE),
                _rec(140, 100, "My Long Document Name.txt", REASON_FILE_CREATE),
            ]
        )
        self.assertEqual(self._alive_names(140), ["My Long Document Name.txt"])

    # ---- 同一批里的连续改名
    def test_chained_renames_all_in_one_batch(self) -> None:
        self._apply([_rec(150, 100, "a.txt", REASON_FILE_CREATE)])
        self._apply(
            [
                _rec(150, 100, "a.txt", REASON_RENAME_OLD_NAME),
                _rec(150, 100, "b.txt", REASON_RENAME_NEW_NAME),
                _rec(150, 100, "b.txt", REASON_RENAME_OLD_NAME),
                _rec(150, 100, "c.txt", REASON_RENAME_NEW_NAME),
            ]
        )
        self.assertEqual(self._alive_names(150), ["c.txt"])
        self.assertIsNone(self.index.lookup_slot(150) and self.index._find_slot(100, b"b.txt"))  # noqa: SLF001

    # ---- 创建后同批删除 / 短名-长名-改名混合
    def test_create_then_delete_in_same_batch(self) -> None:
        self._apply(
            [
                _rec(160, 100, "temp.txt", REASON_FILE_CREATE),
                _rec(160, 100, "temp.txt", REASON_FILE_DELETE),
            ]
        )
        self.assertIsNone(self.index.lookup_slot(160))

    def test_alias_pair_then_rename_to_shorter(self) -> None:
        self._apply(
            [
                _rec(170, 100, "LONG ALIAS NAME.TXT", REASON_FILE_CREATE),
                _rec(170, 100, "LONGAL~1.TXT", REASON_FILE_CREATE),
                _rec(170, 100, "LONG ALIAS NAME.TXT", REASON_RENAME_OLD_NAME),
                _rec(170, 100, "LONGAL~1.TXT", REASON_RENAME_OLD_NAME),
                _rec(170, 100, "final.txt", REASON_RENAME_NEW_NAME),
                _rec(170, 100, "FINAL~1.TXT", REASON_RENAME_NEW_NAME),
            ]
        )
        self.assertEqual(self._alive_names(170), ["final.txt"])

    # ---- 旧槽位删除不误伤同 FRN 的新目录映射
    def test_removing_stale_dir_slot_keeps_new_dir_mapping(self) -> None:
        self.index.add(200, ROOT_FRN, "old", is_dir=True, size=0, mtime_code=0)
        self.index.add(200, 100, "new", is_dir=True, size=0, mtime_code=0)
        self.assertEqual(self.index.dir_path(200), "C:\\projects\\new")
        self.assertTrue(self.index.remove(ROOT_FRN, "old"))
        self.assertEqual(self.index.dir_path(200), "C:\\projects\\new")
        self.assertEqual(self.index._dirs.get(200), self.index._find_slot(100, b"new"))  # noqa: SLF001


if __name__ == "__main__":
    unittest.main()