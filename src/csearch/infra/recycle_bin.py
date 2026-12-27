"""移入回收站：Win32 Shell API ``SHFileOperationW``（可撤销删除，仅标准库）。

为什么直接调 Shell API（改前先读）：cs-search 只面向 Windows 10/11，原生 Shell API
即可进入系统回收站 —— 不引入第三方回收站依赖、没有惰性导入开销、报错文案自己掌控。
这里选 ``SHFileOperationW``（FO_DELETE + FOF_ALLOWUNDO）：它接受双 NUL 结尾的
路径列表，静默执行不弹确认框；Shell 文档要求调用前在当前线程按 STA 初始化 COM
（删除在 ``asyncio.to_thread`` 工作线程里跑），并在结束时配对 ``CoUninitialize``。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
from collections.abc import Sequence

__all__ = ["DELETE_FLAGS", "build_path_block", "recycle_path"]

_FO_DELETE = 0x0003
#: 不弹确认框 / 进度条 / 错误框；FOF_ALLOWUNDO 使其进回收站（可撤销）
_FOF_SILENT = 0x0004
_FOF_NOCONFIRMATION = 0x0010
_FOF_ALLOWUNDO = 0x0040
_FOF_NOERRORUI = 0x0400
#: 进回收站且全程静默（0x0454）
DELETE_FLAGS = _FOF_ALLOWUNDO | _FOF_NOCONFIRMATION | _FOF_NOERRORUI | _FOF_SILENT

_COINIT_APARTMENTTHREADED = 0x2
_S_OK = 0
_S_FALSE = 1


class _SHFILEOPSTRUCTW(ctypes.Structure):
    """Win32 ``SHFILEOPSTRUCTW`` 的最小对应（shellapi.h，只用于 FO_DELETE）。"""

    _fields_ = [
        ("hwnd", ctypes.c_void_p),
        ("wFunc", ctypes.c_uint),
        ("pFrom", ctypes.c_void_p),
        ("pTo", ctypes.c_void_p),
        ("fFlags", ctypes.c_ushort),
        ("fAnyOperationsAborted", ctypes.c_int),
        ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", ctypes.c_void_p),
    ]


def build_path_block(paths: Sequence[str]) -> str:
    """``SHFILEOPSTRUCTW.pFrom`` 的路径块：NUL 分隔、双 NUL 结尾。"""
    return "\0".join(os.path.normpath(path) for path in paths) + "\0\0"


def recycle_path(path: str) -> None:
    """把文件或文件夹移入回收站（可恢复）；失败抛 ``OSError``。

    ``pFrom`` 要求双 NUL 结尾的 UTF-16 路径块，所以缓冲区比字符串多留终止 NUL。
    """
    if os.name != "nt":
        raise OSError("回收站仅支持 Windows")
    target = os.path.abspath(path)
    if not os.path.exists(target):
        raise FileNotFoundError("文件不存在或已被移动")
    buffer = ctypes.create_unicode_buffer(build_path_block([target]))
    operation = _SHFILEOPSTRUCTW()
    operation.wFunc = _FO_DELETE
    operation.pFrom = ctypes.addressof(buffer)
    operation.fFlags = DELETE_FLAGS

    ole32 = ctypes.WinDLL("ole32", use_last_error=True)
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wt.DWORD]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None
    initialized = ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED) in (
        _S_OK,
        _S_FALSE,
    )
    try:
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.SHFileOperationW.argtypes = [ctypes.POINTER(_SHFILEOPSTRUCTW)]
        shell32.SHFileOperationW.restype = ctypes.c_int
        result = shell32.SHFileOperationW(ctypes.byref(operation))
    finally:
        if initialized:
            ole32.CoUninitialize()
    if result != 0:
        raise OSError(f"移入回收站失败（Shell 错误码 {result}）")
    if operation.fAnyOperationsAborted:
        raise OSError("移入回收站被中止")