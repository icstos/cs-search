"""数据目录解析的回归测试（``constants.roaming_appdata_dir`` / ``local_appdata_dir``）。

背景（一个真实 BUG）：「已配置的内容搜索文件夹搜不到内容」——根因是某些启动环境
（Git Bash / 部分终端 / 代理进程）不传 `APPDATA` 环境变量，旧兜底
``Path(os.environ.get("APPDATA", Path.home())) / "CSearch"`` 直接落到用户主目录
（``C:\\Users\\<name>\\CSearch``），于是应用读到**另一份空配置**（内容文件夹、书签、
窗口几何全丢）。兜底应为 Windows 真实目录 ``%USERPROFILE%\\AppData\\Roaming``。

这里只测纯函数（环境变量 → 路径），不碰真实配置目录。
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path and (_SRC / "csearch").exists():
    sys.path.insert(0, str(_SRC))

from csearch.models import constants  # noqa: E402


class AppDataPathTests(unittest.TestCase):
    def test_roaming_prefers_env(self) -> None:
        with mock.patch.dict(os.environ, {"APPDATA": r"D:\profiles\x\Roaming"}):
            self.assertEqual(constants.roaming_appdata_dir(), r"D:\profiles\x\Roaming")

    def test_roaming_fallback_when_env_missing(self) -> None:
        with mock.patch.dict(os.environ, {"USERPROFILE": r"C:\Users\demo"}, clear=True):
            self.assertEqual(
                constants.roaming_appdata_dir(),
                os.path.join(r"C:\Users\demo", "AppData", "Roaming"),
            )

    def test_local_fallback_and_index_dir(self) -> None:
        with mock.patch.dict(os.environ, {"USERPROFILE": r"C:\Users\demo"}, clear=True):
            local = os.path.join(r"C:\Users\demo", "AppData", "Local")
            self.assertEqual(constants.local_appdata_dir(), local)
            self.assertEqual(
                constants.default_index_dir(), os.path.join(local, "CSearch", "index")
            )

    def test_local_prefers_env(self) -> None:
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": r"D:\profiles\x\Local"}):
            self.assertEqual(constants.local_appdata_dir(), r"D:\profiles\x\Local")

    def test_fallback_never_lands_on_home_dir_itself(self) -> None:
        """旧实现会返回 ``<home>/CSearch``；正确结果是 ``<home>/AppData/Roaming`` 之下。"""
        with mock.patch.dict(os.environ, {"USERPROFILE": r"C:\Users\demo"}, clear=True):
            path = constants.roaming_appdata_dir()
            self.assertNotEqual(path, r"C:\Users\demo")
            self.assertTrue(path.replace("\\", "/").endswith("Users/demo/AppData/Roaming"))


if __name__ == "__main__":
    unittest.main()