"""控制台窗口处理（Windows，仅标准库）：隐藏「只属于本进程」的控制台窗口。

为什么需要（改前先读）：提权重启（``ShellExecuteW`` 的 ``runas``）时，如果子进程
仍是控制台子系统解释器（``python.exe``），Windows 会为它新建一个**专属 conhost
窗口**并常驻任务栏 —— 界面已经有一个窗口了，这个黑框既多余，又被误关时直接杀掉
进程（绕过退出落盘）。因此提权重启时优先换用 ``pythonw.exe``（GUI 子系统，压根
没有控制台，见 ``infra/file_ops.elevated_launch``）；本模块是「换不了」场景
（pythonw 缺失、打包 exe 仍是控制台子系统、从 ``csearch`` 脚本入口启动）的兜底：
在启动最早处把那个控制台藏掉。

安全边界：只在「该控制台仅附着本进程」时才动手（``GetConsoleProcessList`` 计数
== 1，即系统为本次启动新建的控制台）。从终端直接跑 ``python main.py --elevated``
时控制台还附着终端壳（计数 >= 2），藏掉等于藏掉用户整个终端窗口，绝不能做。
非 Windows / 没有控制台（pythonw、GUI 子系统）一律无操作。
"""

from __future__ import annotations

import ctypes
import os

_SW_HIDE = 0


def _owned_console_hwnd() -> int:
    """本进程独占的控制台窗口句柄；不满足条件（或非 Windows）返回 0。"""
    if os.name != "nt":
        return 0
    try:
        kernel32 = ctypes.windll.kernel32
        # HWND 走指针宽度，避免 64 位下被默认 c_int 截断（同 infra/win32.py）
        kernel32.GetConsoleWindow.restype = ctypes.c_void_p
        hwnd = kernel32.GetConsoleWindow()
        if not hwnd:
            return 0
        kernel32.GetConsoleProcessList.argtypes = [
            ctypes.POINTER(ctypes.c_uint),
            ctypes.c_uint,
        ]
        kernel32.GetConsoleProcessList.restype = ctypes.c_uint
        attached = (ctypes.c_uint * 2)()
        # 只要区分「== 1（独占）」与「>= 2（共享）」，两个槽位足够，不关心精确数
        if int(kernel32.GetConsoleProcessList(attached, 2)) != 1:
            return 0
        return int(hwnd)
    except Exception:  # noqa: BLE001 —— 隐藏失败只影响观感，绝不影响启动
        return 0


def hide_owned_console() -> bool:
    """隐藏只属于本进程的控制台窗口；返回是否真的隐藏了。可重复调用、绝不抛错。"""
    try:
        hwnd = _owned_console_hwnd()
        if not hwnd:
            return False
        user32 = ctypes.windll.user32
        user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.ShowWindow(ctypes.c_void_p(hwnd), _SW_HIDE)
        return True
    except Exception:  # noqa: BLE001
        return False