"""把文件对象写进 Windows 剪贴板（``CF_HDROP`` + ``Preferred DropEffect``）。

为什么不用 pyperclip（改前先读）：pyperclip 只能写纯文本 —— 在资源管理器按 Ctrl+V
只会贴出一行路径文字，而不是「复制 / 移动文件」。资源管理器认的是 ``CF_HDROP``
（DROPFILES 头 + 以 NUL 分隔的 UTF-16LE 路径列表）；「剪切」再靠 ``Preferred
DropEffect`` 剪贴板格式区分（DROPEFFECT_MOVE=2 表示粘贴时移动原文件，默认是复制）。
实现只用标准库 ctypes，不依赖第三方包。

两个关键细节（改前先读）：
- **剪贴板所有者必须是有效窗口句柄**：``OpenClipboard(NULL)`` + ``EmptyClipboard``
  会把所有者设为 NULL，随后 ``SetClipboardData`` 必定失败。因此优先用主窗口标题找
  我们的窗口；找不到（如独立测试进程）就建一个隐藏窗口当所有者（进程内缓存）。
- ``GlobalAlloc`` 返回的是指针宽度句柄：所有 API 必须显式声明 argtypes / restype，
  否则 64 位下会被默认的 c_int 截断。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import struct
import time
from collections.abc import Sequence
from typing import Any

CF_HDROP = 15
GMEM_MOVEABLE = 0x0002
DROPEFFECT_COPY = 1
DROPEFFECT_MOVE = 2
_PREFERRED_DROP_EFFECT = "Preferred DropEffect"

#: DROPFILES 结构体大小（DWORD pFiles + POINT pt + BOOL fNC + BOOL fWide = 4+8+4+4）
_DROPFILES_SIZE = 20

_owner_hwnd: int = 0


def build_dropfiles(paths: Sequence[str]) -> bytes:
    """``CF_HDROP`` 的数据块：DROPFILES 头 + 双 NUL 结尾的 UTF-16LE 绝对路径列表。

    头字段：pFiles=20（路径列表相对结构首字节的偏移）、pt=(0,0)、fNC=0、fWide=1。
    """
    header = struct.pack("<IiiII", _DROPFILES_SIZE, 0, 0, 0, 1)
    normalized = [os.path.normpath(p) for p in paths]
    payload = ("\0".join(normalized) + "\0\0").encode("utf-16-le")
    return header + payload


def build_drop_effect(cut: bool) -> bytes:
    """``Preferred DropEffect`` 的数据：4 字节 DWORD，剪切=移动，否则=复制。"""
    return struct.pack("<I", DROPEFFECT_MOVE if cut else DROPEFFECT_COPY)


def _apis() -> tuple[Any, Any]:
    """懒加载带完整原型的 user32 / kernel32（句柄一律 c_void_p，防 64 位截断）。"""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = ctypes.c_bool
    user32.EmptyClipboard.restype = ctypes.c_bool
    user32.CloseClipboard.restype = ctypes.c_bool
    user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.RegisterClipboardFormatW.argtypes = [ctypes.c_wchar_p]
    user32.RegisterClipboardFormatW.restype = ctypes.c_uint
    user32.CreateWindowExW.argtypes = [
        wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]
    user32.CreateWindowExW.restype = ctypes.c_void_p
    user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
    user32.FindWindowW.restype = ctypes.c_void_p
    kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = ctypes.c_bool
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.restype = ctypes.c_void_p
    return user32, kernel32


def _owner_window(user32: Any, title: str) -> int:
    """剪贴板所有者窗口：优先按标题找主窗口；找不到就建一个隐藏窗口（进程内缓存）。"""
    global _owner_hwnd
    if _owner_hwnd and ctypes.windll.user32.IsWindow(_owner_hwnd):
        return _owner_hwnd
    found = int(user32.FindWindowW(None, title) or 0)
    if found:
        _owner_hwnd = found
        return found
    # STATIC 是系统预注册类，不需要 RegisterClass；0x80000000 = WS_POPUP，0 尺寸不可见
    created = user32.CreateWindowExW(
        0, "STATIC", "CSearchClipboardOwner", 0x80000000, 0, 0, 0, 0,
        None, None, None, None,
    )
    _owner_hwnd = int(created or 0)
    return _owner_hwnd


def _set_block(user32: Any, kernel32: Any, fmt: int, data: bytes) -> bool:
    """GlobalAlloc → 拷入字节 → SetClipboardData（成功后内存归系统所有）。"""
    handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, max(1, len(data)))
    if not handle:
        return False
    pointer = kernel32.GlobalLock(handle)
    if not pointer:
        kernel32.GlobalFree(handle)
        return False
    ctypes.memmove(pointer, data, len(data))
    kernel32.GlobalUnlock(handle)
    if not user32.SetClipboardData(fmt, handle):
        kernel32.GlobalFree(handle)
        return False
    return True


def set_file_clipboard(
    paths: Sequence[str], *, cut: bool = False, title: str = ""
) -> str | None:
    """把一组文件放进剪贴板（资源管理器 Ctrl+V：复制或剪切粘贴）。

    Args:
        paths: 文件 / 文件夹的完整路径（绝对路径，顺序保持）。
        cut: True 写入「剪切」语义（``DROPEFFECT_MOVE``）。
        title: 主窗口标题（用于找剪贴板所有者窗口）。

    Returns:
        成功返回 None，失败返回可读的错误信息。
    """
    if os.name != "nt":
        return "仅支持 Windows 剪贴板"
    paths = [os.path.normpath(p) for p in paths if p]
    if not paths:
        return "没有可取的文件"
    try:
        user32, kernel32 = _apis()
        hwnd = _owner_window(user32, title)
        opened = False
        for _ in range(10):  # 剪贴板可能被其它程序短暂占用：重试约 200ms
            if user32.OpenClipboard(hwnd or None):
                opened = True
                break
            time.sleep(0.02)
        if not opened:
            return "剪贴板正被其它程序占用，请稍后重试"
        try:
            if not user32.EmptyClipboard():
                return "无法写入剪贴板"
            effect = user32.RegisterClipboardFormatW(_PREFERRED_DROP_EFFECT)
            ok = _set_block(
                user32, kernel32, CF_HDROP, build_dropfiles(paths)
            )
            if effect and not _set_block(
                user32, kernel32, effect, build_drop_effect(cut)
            ):
                ok = False
            if not ok:
                return "写入剪贴板失败"
        finally:
            user32.CloseClipboard()
    except Exception as e:  # noqa: BLE001
        return str(e)
    return None