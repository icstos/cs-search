"""卷层：管理员校验、本地固定 NTFS 卷枚举、原始卷句柄（扇区对齐读取）。

为什么自己实现而不是再引入一个库：这些全是 Win32 基础调用（``GetLogicalDriveStringsW``
``GetDriveTypeW`` / ``GetVolumeInformationW`` / ``CreateFileW``），``ctypes`` 标准库就够；
真正的 NTFS 结构解析交给 ``dissect.ntfs``，本模块只负责「把卷当成一块可随机读的字节流」。
"""

from __future__ import annotations

import ctypes
import io
import os
from ctypes import wintypes

#: 卷类型：本地固定磁盘（U 盘 = 2 可移动、网络盘 = 4 远程、光驱 = 5）
DRIVE_FIXED = 3
#: 原始设备按扇区对齐读取（Windows 对非对齐读直接返回 ERROR_INVALID_PARAMETER）
SECTOR_SIZE = 512

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_shell32 = ctypes.WinDLL("shell32", use_last_error=True)

_kernel32.GetLogicalDriveStringsW.argtypes = [wintypes.DWORD, wintypes.LPWSTR]
_kernel32.GetLogicalDriveStringsW.restype = wintypes.DWORD
_kernel32.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
_kernel32.GetDriveTypeW.restype = wintypes.UINT
_kernel32.GetVolumeInformationW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.LPWSTR,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
    ctypes.POINTER(wintypes.DWORD),
    ctypes.POINTER(wintypes.DWORD),
    wintypes.LPWSTR,
    wintypes.DWORD,
]
_kernel32.GetVolumeInformationW.restype = wintypes.BOOL


def is_admin() -> bool:
    """当前进程是否具备管理员权限（读 MFT / USN 的前提）。

    Returns:
        True 表示已提权；任何异常都按「没有权限」处理，绝不误报可用。
    """
    try:
        return bool(_shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def _drive_roots() -> list[str]:
    """枚举本机所有逻辑盘根（形如 ``C:\\``）。"""
    length = _kernel32.GetLogicalDriveStringsW(0, None)
    if not length:
        return []
    buf = ctypes.create_unicode_buffer(length + 1)
    if not _kernel32.GetLogicalDriveStringsW(length + 1, buf):
        return []
    return [part for part in buf[:length].split("\x00") if part]


def volume_info(root: str) -> tuple[int, str, int] | None:
    """读取卷信息：``(序列号, 文件系统名, 簇大小)``，失败返回 ``None``。

    Args:
        root: 卷根，如 ``"C:\\\\"``。

    Returns:
        ``(serial, fs_name, cluster_bytes)``；非 NTFS / 无权限 / 未就绪时返回 ``None``。
    """
    serial = wintypes.DWORD(0)
    max_len = wintypes.DWORD(0)
    flags = wintypes.DWORD(0)
    fs_buf = ctypes.create_unicode_buffer(64)
    ok = _kernel32.GetVolumeInformationW(
        root,
        None,
        0,
        ctypes.byref(serial),
        ctypes.byref(max_len),
        ctypes.byref(flags),
        fs_buf,
        len(fs_buf),
    )
    if not ok:
        return None
    cluster = 0
    try:
        sectors = wintypes.DWORD(0)
        bytes_per_sector = wintypes.DWORD(0)
        free_clusters = wintypes.DWORD(0)
        total_clusters = wintypes.DWORD(0)
        if _kernel32.GetDiskFreeSpaceW(
            root,
            ctypes.byref(sectors),
            ctypes.byref(bytes_per_sector),
            ctypes.byref(free_clusters),
            ctypes.byref(total_clusters),
        ):
            cluster = int(sectors.value) * int(bytes_per_sector.value)
    except (AttributeError, OSError):
        cluster = 0
    return int(serial.value), fs_buf.value, cluster


def fixed_ntfs_volumes() -> list[str]:
    """本机所有「本地固定磁盘 + NTFS」卷根，系统盘排在第一位。

    Returns:
        形如 ``["C:\\\\", "D:\\\\"]`` 的列表；非 NTFS（如 FAT32 的 U 盘、ReFS）会被跳过，
        因为索引依赖 $MFT 与 USN 日志，其他文件系统没有这两个结构。
    """
    system = (os.environ.get("SystemDrive", "C:") + "\\").upper()
    fixed: list[str] = []
    for root in _drive_roots():
        try:
            if int(_kernel32.GetDriveTypeW(root)) != DRIVE_FIXED:
                continue
        except (AttributeError, OSError):
            continue
        info = volume_info(root)
        if info is None:
            continue
        if info[1].upper() != "NTFS":
            continue
        fixed.append(root)
    fixed.sort(key=lambda r: (r.upper() != system, r.upper()))
    return fixed


class AlignedReader(io.RawIOBase):
    """原始卷读句柄：满足任意 ``seek`` / ``read``，底层按扇区对齐分块读取。

    Windows 只允许对 ``\\\\.\\C:`` 这类设备句柄做「扇区对齐 + 长度对齐」的读，
    ``file.read(1)`` 会直接 ``OSError(22)``；而 dissect.ntfs 是按字段零散读的，
    所以这一层负责把零散请求翻译成对齐的大块读并缓存，双方都不必妥协。
    """

    def __init__(self, handle: io.FileIO, block_size: int = 1 << 20) -> None:
        """初始化。

        Args:
            handle: 已打开的原始设备句柄（``open("\\\\.\\C:", "rb", buffering=0)``）。
            block_size: 单次底层读取的字节数，必须是扇区整数倍；越大越省系统调用。
        """
        super().__init__()
        self._handle = handle
        self._block = max(SECTOR_SIZE, block_size - block_size % SECTOR_SIZE)
        self._pos = 0
        self._base = -1
        self._buf = b""

    # ------------------------------------------------------------------ io 协议
    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            self._pos = offset
        elif whence == io.SEEK_CUR:
            self._pos += offset
        else:
            raise ValueError("原始卷不支持从末尾定位")
        return self._pos

    def close(self) -> None:
        try:
            self._handle.close()
        finally:
            super().close()

    # ------------------------------------------------------------------ 读取
    def _fill(self, start: int) -> None:
        aligned = start - start % SECTOR_SIZE
        self._handle.seek(aligned)
        self._buf = self._handle.read(self._block)
        self._base = aligned

    def read(self, size: int | None = -1) -> bytes:
        """读取 ``size`` 字节；``size`` 为负表示读到卷尾。"""
        if size is None or size < 0:
            chunks: list[bytes] = []
            while True:
                chunk = self.read(1 << 20)
                if not chunk:
                    return b"".join(chunks)
                chunks.append(chunk)
        want = size
        out = bytearray()
        while want > 0:
            pos = self._pos
            if self._base < 0 or pos < self._base or pos >= self._base + len(self._buf):
                self._fill(pos)
                if pos >= self._base + len(self._buf):
                    break
            chunk = self._buf[pos - self._base : pos - self._base + want]
            out += chunk
            self._pos += len(chunk)
            want -= len(chunk)
        return bytes(out)


def open_raw_volume(root: str, *, block_size: int = 1 << 20) -> AlignedReader:
    """打开卷的原始设备句柄。

    Args:
        root: 卷根，如 ``"C:\\\\"``。
        block_size: 内部分块读取的字节数。

    Returns:
        可按任意偏移读取的字节流。

    Raises:
        PermissionError: 没有管理员权限，或卷正被独占访问。
        OSError: 设备不存在（盘符被移除）。
    """
    device = "\\\\.\\" + root.rstrip("\\")
    # 句柄必须活得比本函数久（交给 AlignedReader 持有），所以不能套 with
    handle = open(device, "rb", buffering=0)  # noqa: SIM115
    return AlignedReader(handle, block_size)