"""提权重启的回归测试：提权「不留驻 python.exe 控制台窗口」的设计。

背景：``ShellExecuteW(..., "runas", ...)`` 拉起控制台子系统解释器（python.exe）时，
Windows 会给子进程新建一个专属控制台窗口并常驻任务栏 —— 界面已有一个窗口，这个
黑框既多余，又被误关时直接硬杀进程（绕过退出落盘）。修法两层：

1. ``file_ops.elevated_launch``（纯函数）：开发态优先换同目录的 ``pythonw.exe``
   （GUI 子系统，不分配控制台）；缺失才退回 python.exe。
2. ``csearch._console.hide_owned_console``（兜底）：隐藏「仅附着本进程」的控制台
   —— 只在 ``GetConsoleProcessList == 1`` 时动手，终端里共享的控制台绝不碰。

前者测纯函数；后者用真实子进程验证（新控制台 → 隐藏成功；共享控制台 → 不动）。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path and (_SRC / "csearch").exists():
    sys.path.insert(0, str(_SRC))

from csearch.infra.file_ops import elevated_launch  # noqa: E402
from csearch.models.constants import ELEVATED_FLAG  # noqa: E402


class ElevatedLaunchTests(unittest.TestCase):
    """``elevated_launch`` 的纯函数决策表。"""

    def _fake_interp(self, *, with_pythonw: bool) -> tuple[str, Path]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        exe = root / "python.exe"
        exe.write_text("")
        if with_pythonw:
            (root / "pythonw.exe").write_text("")
        return str(exe), root

    def test_dev_prefers_pythonw_and_quotes_main(self) -> None:
        exe, root = self._fake_interp(with_pythonw=True)
        main = root / "main.py"
        main.write_text("")
        got = elevated_launch(
            executable=exe, frozen=False, main_script=main, cwd=str(root)
        )
        self.assertEqual(
            got,
            (str(root / "pythonw.exe"), f'"{main}" {ELEVATED_FLAG}', str(root)),
        )

    def test_dev_falls_back_to_python_without_pythonw(self) -> None:
        exe, root = self._fake_interp(with_pythonw=False)
        main = root / "main.py"
        main.write_text("")
        got_exe, params, _ = elevated_launch(
            executable=exe, frozen=False, main_script=main, cwd=str(root)
        )
        self.assertEqual(got_exe, exe)
        self.assertEqual(params, f'"{main}" {ELEVATED_FLAG}')

    def test_dev_without_main_uses_module_entry(self) -> None:
        exe, root = self._fake_interp(with_pythonw=True)
        got_exe, params, _ = elevated_launch(
            executable=exe,
            frozen=False,
            main_script=root / "missing.py",
            cwd=str(root),
        )
        self.assertEqual(got_exe, str(root / "pythonw.exe"))
        self.assertEqual(params, f"-m csearch {ELEVATED_FLAG}")

    def test_non_python_exe_is_not_replaced(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "pythonw.exe").write_text("")
        other = root / "py.exe"
        other.write_text("")
        got_exe, _, _ = elevated_launch(
            executable=str(other), frozen=False, main_script=None, cwd=str(root)
        )
        self.assertEqual(got_exe, str(other))

    def test_already_pythonw_is_kept(self) -> None:
        exe, root = self._fake_interp(with_pythonw=True)
        pw = str(root / "pythonw.exe")
        got_exe, _, _ = elevated_launch(
            executable=pw, frozen=False, main_script=None, cwd=str(root)
        )
        self.assertEqual(got_exe, pw)

    def test_frozen_restarts_self_exe(self) -> None:
        exe, root = self._fake_interp(with_pythonw=True)
        got = elevated_launch(
            executable=exe, frozen=True, main_script=None, cwd=str(root)
        )
        self.assertEqual(got, (exe, ELEVATED_FLAG, str(root)))


@unittest.skipUnless(os.name == "nt", "控制台隐藏只在 Windows 上有意义")
class OwnedConsoleHideTests(unittest.TestCase):
    """真实子进程验证 ``hide_owned_console`` 的独占判定。"""

    _PROBE = textwrap.dedent(
        """
        import ctypes, json, sys
        sys.path.insert(0, {src!r})
        from csearch._console import hide_owned_console

        kernel32 = ctypes.windll.kernel32
        user32 = ctypes.windll.user32
        kernel32.GetConsoleWindow.restype = ctypes.c_void_p
        user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
        user32.IsWindowVisible.restype = ctypes.c_int

        def visible():
            hwnd = kernel32.GetConsoleWindow()
            return None if not hwnd else bool(user32.IsWindowVisible(hwnd))

        before = visible()
        hid = hide_owned_console()
        after = visible()
        with open({out!r}, "w", encoding="utf-8") as f:
            json.dump({{"before": before, "hid": hid, "after": after}}, f)
        """
    )

    def _probe(self, tmp: Path) -> tuple[Path, Path]:
        out = tmp / "result.json"
        script = tmp / "probe.py"
        script.write_text(
            self._PROBE.format(src=str(_SRC), out=str(out)), encoding="utf-8"
        )
        return script, out

    def test_new_console_is_hidden(self) -> None:
        """系统为本次启动新建的专属控制台（提权子进程的处境）→ 隐藏。"""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            script, out = self._probe(tmp)
            proc = subprocess.Popen(
                [sys.executable, str(script)],
                creationflags=subprocess.CREATE_NEW_CONSOLE,
            )
            self.assertEqual(proc.wait(timeout=30), 0)
            data = json.loads(out.read_text(encoding="utf-8"))
            self.assertIs(data["before"], True)
            self.assertIs(data["hid"], True)
            self.assertIs(data["after"], False)

    def test_shared_console_is_left_alone(self) -> None:
        """与父进程共享控制台（从终端启动的处境）→ 绝不动（那是用户的终端窗口）。"""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            script, out = self._probe(tmp)
            wrapper = tmp / "wrapper.py"
            wrapper.write_text(
                "import subprocess, sys\n"
                f"sys.exit(subprocess.call([sys.executable, {str(script)!r}]))\n",
                encoding="utf-8",
            )
            proc = subprocess.Popen(
                [sys.executable, str(wrapper)],
                creationflags=subprocess.CREATE_NEW_CONSOLE,
            )
            self.assertEqual(proc.wait(timeout=30), 0)
            data = json.loads(out.read_text(encoding="utf-8"))
            self.assertIs(data["before"], True)
            self.assertIs(data["hid"], False)
            self.assertIs(data["after"], True)


if __name__ == "__main__":
    unittest.main()