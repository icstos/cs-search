"""文件操作：全部系统原生调用，异常统一捕获并返回友好信息。

依赖注入 ``Screen`` 端口完成「窗口置前」兜底（不直接 import win32 实现）。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import subprocess
import sys
import webbrowser
from pathlib import Path

from csearch.infra.clipboard_files import set_file_clipboard
from csearch.models.constants import APP_TITLE, ELEVATED_FLAG
from csearch.models.entities import ResultItem
from csearch.models.filename import invalid_name_reason
from csearch.models.ports import Screen


def _sibling_pythonw(executable: str) -> str | None:
    """与解释器同目录的 ``pythonw.exe``（存在才返回）；非 Windows / 非 python.exe 返回 None。

    只替换名为 ``python.exe`` 的解释器：已经是 pythonw / 其它启动器（如 py.exe）
    不猜它的 GUI 版本叫什么名字。
    """
    if os.name != "nt":
        return None
    exe = Path(executable)
    if exe.name.lower() != "python.exe":
        return None
    candidate = exe.with_name("pythonw.exe")
    return str(candidate) if candidate.is_file() else None


def elevated_launch(
    *,
    executable: str,
    frozen: bool,
    main_script: Path | None,
    cwd: str,
) -> tuple[str, str, str]:
    """计算提权重启子进程的 ``(可执行文件, 参数串, 工作目录)``（纯函数，便于单测）。

    为什么优先 pythonw（改前先读）：``ShellExecuteW(..., "runas", ...)`` 拉起控制台
    子系统解释器时，Windows 会为子进程新建一个**专属控制台窗口**并常驻任务栏 ——
    界面已有一个窗口，那个 python.exe 黑框既多余，又被误关时直接硬杀进程（绕过退出
    落盘）。``pythonw.exe`` 是 GUI 子系统，压根不分配控制台，一个都不会有。
    - 开发态：同目录有 pythonw.exe 就用它；缺失时才退回 python.exe（由子进程最早处
      ``csearch._console.hide_owned_console`` 兜底藏掉专属控制台）。
    - 打包态：直接重启自身 exe（窗口子系统天然无控制台；若是控制台子系统同样被兜底）。
    - 参数：优先项目根的 ``main.py``（绝对路径加引号，路径带空格也能启动）；找不到
      再退回 ``-m csearch``。工作目录沿用调用方 ``cwd``，相对路径语义不变。
    """
    if frozen:
        return executable, ELEVATED_FLAG, cwd
    exe = _sibling_pythonw(executable) or executable
    if main_script is not None and main_script.exists():
        return exe, f'"{main_script}" {ELEVATED_FLAG}', cwd
    return exe, f"-m csearch {ELEVATED_FLAG}", cwd


#: ShellExecuteExW 的 fMask：调用 IDList 谓词（"properties" 必须带）
_SEE_MASK_INVOKEIDLIST = 0x0000000C


class _ShellExecuteInfoW(ctypes.Structure):
    """SHELLEXECUTEINFOW（ctypes.wintypes 未内置；字段顺序与 shellapi.h 一致）。"""

    _fields_ = [
        ("cbSize", wt.DWORD),
        ("fMask", wt.ULONG),
        ("hwnd", wt.HWND),
        ("lpVerb", wt.LPCWSTR),
        ("lpFile", wt.LPCWSTR),
        ("lpParameters", wt.LPCWSTR),
        ("lpDirectory", wt.LPCWSTR),
        ("nShow", ctypes.c_int),
        ("hInstApp", wt.HINSTANCE),
        ("lpIDList", ctypes.c_void_p),
        ("lpClass", wt.LPCWSTR),
        ("hkeyClass", wt.HKEY),
        ("dwHotKey", wt.DWORD),
        ("hIcon", wt.HANDLE),
        ("hProcess", wt.HANDLE),
    ]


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

    def copy_files(self, items: list[ResultItem]) -> str | None:
        """复制文件对象到剪贴板（CF_HDROP）：资源管理器 Ctrl+V 粘贴出副本。"""
        return set_file_clipboard([i.full_path for i in items], cut=False, title=APP_TITLE)

    def cut_files(self, items: list[ResultItem]) -> str | None:
        """剪切文件对象到剪贴板（CF_HDROP + 移动语义）：资源管理器粘贴时移动原文件。"""
        return set_file_clipboard([i.full_path for i in items], cut=True, title=APP_TITLE)

    def rename(self, path: str, new_name: str) -> tuple[str | None, str | None]:
        """同目录重命名（不移动）。返回 (新完整路径, 错误信息)。

        仅大小写变化（readme.txt → Readme.txt）在 NTFS 上是合法的：不能用
        ``exists(新路径)`` 拦截 — 大小写不敏感下那正是它自己。
        """
        if os.name != "nt":
            return None, "仅支持 Windows 文件系统"
        reason = invalid_name_reason(new_name)
        if reason:
            return None, reason
        parent = os.path.dirname(path)
        new_path = os.path.join(parent, new_name)
        if new_path == path:
            return path, None  # 名称未变：调用方自行判断为无操作
        try:
            if new_path.casefold() != path.casefold() and os.path.exists(new_path):
                return None, "同一文件夹下已存在同名文件或文件夹"
            os.rename(path, new_path)
        except FileNotFoundError:
            return None, "文件不存在或已被移动"
        except FileExistsError:
            return None, "同一文件夹下已存在同名文件或文件夹"
        except PermissionError:
            return None, "没有权限重命名该项目（可能正被其它程序占用）"
        except OSError as e:  # noqa: BLE001
            return None, str(e)
        return new_path, None

    def show_properties(self, path: str) -> str | None:
        """打开系统「属性」对话框（ShellExecuteExW 的 properties 谓词）。

        以主窗口为父窗口：属性页成为窗口的模态子窗，不会开在 CSearch 背后。
        在独立线程里调用时先 CoInitializeEx(STA)，否则部分属性页扩展（COM）会失败。
        """
        try:
            ole32 = ctypes.windll.ole32
            initialized = False
            try:
                if ole32.CoInitializeEx(None, 0x2) in (0, 1):  # S_OK / S_FALSE
                    initialized = True
            except Exception:  # noqa: BLE001
                pass
            try:
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                user32.FindWindowW.argtypes = [wt.LPCWSTR, wt.LPCWSTR]
                user32.FindWindowW.restype = wt.HWND
                shell32 = ctypes.WinDLL("shell32", use_last_error=True)
                shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(_ShellExecuteInfoW)]
                shell32.ShellExecuteExW.restype = wt.BOOL
                hwnd = user32.FindWindowW(None, APP_TITLE)
                sei = _ShellExecuteInfoW()
                sei.cbSize = ctypes.sizeof(sei)
                sei.fMask = _SEE_MASK_INVOKEIDLIST
                sei.hwnd = hwnd
                sei.lpVerb = "properties"
                sei.lpFile = path
                sei.nShow = 1  # SW_SHOWNORMAL
                if shell32.ShellExecuteExW(ctypes.byref(sei)):
                    return None
                return f"错误码 {ctypes.get_last_error()}"
            finally:
                if initialized:
                    ole32.CoUninitialize()
        except Exception as e:  # noqa: BLE001
            return str(e)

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
        子进程的 exe / 参数 / 工作目录由纯函数 :func:`elevated_launch` 计算：开发态优先
        换 pythonw.exe（不驻留 python.exe 控制台窗口，详见函数注释），打包态重启自身 exe。
        """
        try:
            frozen = bool(getattr(sys, "frozen", False))
            # src/csearch/infra/file_ops.py 的上三级为项目根（仅开发态需要）
            main = (
                None
                if frozen
                else Path(__file__).resolve().parents[3] / "main.py"
            )
            exe, params, workdir = elevated_launch(
                executable=sys.executable,
                frozen=frozen,
                main_script=main,
                cwd=os.getcwd(),
            )
            result = ctypes.windll.shell32.ShellExecuteW(
                None, "runas", exe, params, workdir, 1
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
