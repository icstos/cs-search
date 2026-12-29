"""后台线程优先级：把索引 / 内容索引线程降到「低于正常」避免与前台程序抢 CPU。

为什么需要（改前先读）：全量建库与首次内容对齐是持续数秒的 CPU + 磁盘密集任务。
Windows 默认给同优先级线程轮转时间片；后台线程把 CPU 吃满时，前台应用（浏览器、
编辑器、甚至本程序自己的 UI 渲染线程）都会被明显拖慢。把后台工作线程设为
``THREAD_PRIORITY_BELOW_NORMAL`` 后，系统调度器会优先满足前台线程，空闲核心仍可
被后台线程用满 —— 吞吐基本不变，交互卡顿显著减少。

只依赖标准库 ``ctypes``；非 Windows / 调用失败时静默返回 ``False``，绝不影响主流程。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes

#: THREAD_PRIORITY_BELOW_NORMAL = -1
_THREAD_PRIORITY_BELOW_NORMAL = -1

if hasattr(ctypes, "WinDLL"):  # Windows
    _kernel32: ctypes.WinDLL | None = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.GetCurrentThread.argtypes = []
    _kernel32.GetCurrentThread.restype = wintypes.HANDLE
    _kernel32.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
    _kernel32.SetThreadPriority.restype = wintypes.BOOL
else:  # 非 Windows（开发 / 测试环境）：保留空实现，不阻断导入
    _kernel32 = None


def lower_current_thread_priority() -> bool:
    """把调用线程的优先级设为「低于正常」（幂等；失败静默）。

    Returns:
        True 表示设置成功；非 Windows 或系统调用失败返回 False。
    """
    if _kernel32 is None:
        return False
    try:
        handle = _kernel32.GetCurrentThread()
        return bool(_kernel32.SetThreadPriority(handle, _THREAD_PRIORITY_BELOW_NORMAL))
    except Exception:  # noqa: BLE001 —— 平台能力，失败不拖垮业务线程
        return False
