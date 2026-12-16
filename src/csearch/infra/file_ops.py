"""文件操作：全部系统原生调用，异常统一捕获并返回友好信息。

依赖注入 ``Screen`` 端口完成「窗口置前」兜底（不直接 import win32 实现）。
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import webbrowser
from pathlib import Path

from csearch.models.constants import ELEVATED_FLAG
from csearch.models.entities import ResultItem
from csearch.models.ports import Screen


class SystemFileOps:
    """FileOps 端口的系统实现。"""

    def __init__(self, screen: Screen) -> None:
        self._screen = screen

    def open_items(self, items: list[ResultItem]) -> list[str]:
        """系统默认程序打开（多选批量）。返回错误列表。

        用 ShellExecute 启动的窗口可能因 Windows 前台锁定开在背后：启动前快照可见
        顶层窗口，启动后轮询新出现/被恢复的窗口并强制置前。
        """
        if not items:
            return []
        errors: list[str] = []
        before = self._screen.visible_top_windows()
        for item in items:
            try:
                os.startfile(item.full_path)  # type: ignore[attr-defined]
            except Exception as e:  # noqa: BLE001
                errors.append(f"{item.name}: {e}")
        if len(errors) < len(items):
            self._screen.raise_new_window(before)
        return errors

    def reveal_items(self, items: list[ResultItem]) -> list[str]:
        """资源管理器中打开并高亮选中。返回错误列表。"""
        errors: list[str] = []
        for item in items:
            try:
                subprocess.Popen(
                    ["explorer.exe", "/select,", os.path.normpath(item.full_path)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception as e:  # noqa: BLE001
                errors.append(f"{item.name}: {e}")
        return errors

    def copy_paths(self, items: list[ResultItem]) -> str | None:
        """复制完整路径到剪贴板（多选换行拼接）。返回错误信息或 None。"""
        return self._copy_to_clipboard("\n".join(i.full_path for i in items))

    def copy_names(self, items: list[ResultItem]) -> str | None:
        """仅复制文件名到剪贴板。返回错误信息或 None。"""
        return self._copy_to_clipboard("\n".join(i.name for i in items))

    def delete_to_trash(self, items: list[ResultItem]) -> tuple[list[str], list[str]]:
        """删除选中项到回收站（无需确认，可恢复）。返回 (成功删除的路径, 错误信息)。"""
        deleted: list[str] = []
        errors: list[str] = []
        try:
            from send2trash import send2trash  # 惰性导入（约 60ms）
        except Exception as e:  # noqa: BLE001
            return deleted, [f"回收站组件不可用: {e}"]
        for item in items:
            try:
                send2trash(item.full_path)
                deleted.append(item.full_path)
            except Exception as e:  # noqa: BLE001
                errors.append(f"{item.name}: {e}")
        return deleted, errors

    def open_folder(self, path: str) -> str | None:
        """用资源管理器打开文件夹。返回错误信息或 None。"""
        try:
            before = self._screen.visible_top_windows()
            os.startfile(path)  # type: ignore[attr-defined]
            self._screen.raise_new_window(before)
            return None
        except Exception as e:  # noqa: BLE001
            return str(e)

    def open_url(self, url: str) -> None:
        """用系统默认浏览器打开链接（失败静默）。"""
        try:
            webbrowser.open(url)
        except Exception:  # noqa: BLE001
            pass

    def relaunch_elevated(self) -> bool:
        """以管理员身份重新启动本程序（NTFS 索引构建/刷新需要卷句柄权限）。

        用 ShellExecuteW 的 ``runas`` 触发 UAC；返回 False 表示未拉起（用户可能取消）。
        打包态直接重启 exe，开发态重新执行 ``main.py``（项目根定位见 __file__ 层级）。
        """
        try:
            if getattr(sys, "frozen", False):
                exe, params = sys.executable, ELEVATED_FLAG
            else:
                exe = sys.executable
                root = Path(__file__).resolve().parents[3]
                main = root / "main.py"
                target = f'"{main}"' if main.exists() else "-m csearch"
                params = f"{target} {ELEVATED_FLAG}"
            result = ctypes.windll.shell32.ShellExecuteW(
                None, "runas", exe, params, os.getcwd(), 1
            )
            return int(result) > 32
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------------------------------ 内部
    @staticmethod
    def _copy_to_clipboard(text: str) -> str | None:
        """写剪贴板（惰性导入 pyperclip）。返回错误信息或 None。"""
        try:
            import pyperclip

            pyperclip.copy(text)
            return None
        except Exception as e:  # noqa: BLE001
            return str(e)
