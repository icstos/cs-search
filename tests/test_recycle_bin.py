"""回收站删除：Win32 Shell API 负载与 ``SystemFileOps.delete_to_trash`` 汇总行为。

不真正移入回收站（避免污染用户回收站）；真实 Shell 调用由独立验证脚本执行。
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path and (_SRC / "csearch").exists():
    sys.path.insert(0, str(_SRC))

from csearch.infra.file_ops import SystemFileOps  # noqa: E402
from csearch.infra.recycle_bin import (  # noqa: E402
    DELETE_FLAGS,
    build_path_block,
    recycle_path,
)
from csearch.models.entities import ResultItem  # noqa: E402


def _item(path: str) -> ResultItem:
    name = os.path.basename(path)
    return ResultItem(
        name=name,
        path=os.path.dirname(path),
        full_path=path,
        size=1,
        mtime=None,
        is_folder=False,
        ext="",
        size_str="1 B",
        date_str="",
        run_count=0,
    )


class RecycleBinPayloadTests(unittest.TestCase):
    def test_delete_flags_are_silent_and_undoable(self) -> None:
        # FOF_SILENT | FOF_NOCONFIRMATION | FOF_ALLOWUNDO | FOF_NOERRORUI
        self.assertEqual(DELETE_FLAGS, 0x0454)
        self.assertTrue(DELETE_FLAGS & 0x0040)

    def test_path_block_is_double_nul_terminated(self) -> None:
        self.assertEqual(build_path_block(["C:\\a\\b.txt"]), "C:\\a\\b.txt\0\0")
        self.assertEqual(
            build_path_block(["C:\\a\\b.txt", "C:\\c\\d.txt"]),
            "C:\\a\\b.txt\0C:\\c\\d.txt\0\0",
        )
        self.assertEqual(build_path_block(["C:\\a\\\\b.txt"]), "C:\\a\\b.txt\0\0")

    def test_missing_path_raises_filenotfound(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cs_recycle_") as tmp:
            missing = os.path.join(tmp, "ghost.txt")
            with self.assertRaises(FileNotFoundError):
                recycle_path(missing)


class DeleteToTrashSummaryTests(unittest.TestCase):
    def test_collects_successes_and_per_item_errors(self) -> None:
        ops = SystemFileOps(None)  # type: ignore[arg-type]
        items = [_item("C:\\a\\ok.txt"), _item("C:\\a\\busy.txt")]

        def fake_recycle(path: str) -> None:
            if path.endswith("busy.txt"):
                raise OSError("文件正被其它程序占用")

        with mock.patch(
            "csearch.infra.file_ops.recycle_path", side_effect=fake_recycle
        ):
            deleted, errors = ops.delete_to_trash(items)

        self.assertEqual(deleted, ["C:\\a\\ok.txt"])
        self.assertEqual(errors, ["busy.txt: 文件正被其它程序占用"])

    def test_empty_items_returns_empty_lists(self) -> None:
        ops = SystemFileOps(None)  # type: ignore[arg-type]
        self.assertEqual(ops.delete_to_trash([]), ([], []))


if __name__ == "__main__":
    unittest.main()