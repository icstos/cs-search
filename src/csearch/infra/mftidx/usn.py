"""USN Change Journal：查询 / 读取 / 解析变更记录（``ctypes`` 直调 DeviceIoControl）。

为什么用 FSCTL 而不是解析 ``$UsnJrnl:$J``：``$J`` 是一个会自我覆盖的稀疏文件，边界
情况（sparse 段、被覆盖的旧记录）都要自己处理；而 ``FSCTL_QUERY_USN_JOURNAL`` +
``FSCTL_READ_USN_JOURNAL`` 由内核替你维护游标，天然「从上次的 USN 往后读」。
本模块只依赖 ``ctypes``（标准库）与 Win32 自己的结构定义。

一次读取的语义：返回 ``(next_usn, records)``。``next_usn`` 必须原样存盘，下次从这里
继续；如果日志被重建（journal id 变化）或 ``StartUsn`` 早于 ``LowestValidUsn``，
内核会直接报错，调用方据此走「全量重建」。
"""

from __future__ import annotations

import ctypes
import struct
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from ctypes import wintypes
from dataclasses import dataclass

# ------------------------------------------------------------------ Win32 常量
GENERIC_READ = 0x80000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
FILE_SHARE_DELETE = 0x00000004
OPEN_EXISTING = 3
FILE_ATTRIBUTE_NORMAL = 0x00000080
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

FSCTL_QUERY_USN_JOURNAL = 0x000900F4
FSCTL_READ_USN_JOURNAL = 0x000900BB
FSCTL_CREATE_USN_JOURNAL = 0x000900E7

#: 日志不存在 / 未激活（查询失败时尝试创建）
ERROR_JOURNAL_NOT_ACTIVE = 1179
ERROR_JOURNAL_DELETE_IN_PROGRESS = 1178

# ------------------------------------------------------------------ 变更原因位
REASON_DATA_OVERWRITE = 0x00000001
REASON_DATA_EXTEND = 0x00000002
REASON_DATA_TRUNCATION = 0x00000004
REASON_FILE_CREATE = 0x00000100
REASON_FILE_DELETE = 0x00000200
REASON_RENAME_OLD_NAME = 0x00001000
REASON_RENAME_NEW_NAME = 0x00002000
REASON_BASIC_INFO_CHANGE = 0x00008000
REASON_HARD_LINK_CHANGE = 0x00010000

#: 关注的原因位：结构变化（增删改名）为主，体积/属性变化用于刷新大小与时间
WATCHED_REASONS = (
    REASON_FILE_CREATE
    | REASON_FILE_DELETE
    | REASON_RENAME_OLD_NAME
    | REASON_RENAME_NEW_NAME
    | REASON_HARD_LINK_CHANGE
    | REASON_BASIC_INFO_CHANGE
    | REASON_DATA_EXTEND
    | REASON_DATA_TRUNCATION
)

#: 文件属性位（USN 记录里带的 $STANDARD_INFORMATION 属性）
ATTR_DIRECTORY = 0x00000010

_USN_JOURNAL_DATA = struct.Struct("<QQQQQQQ")  # id, first, next, lowest, max, size, delta
# READ_USN_JOURNAL_DATA_V0 恰好 40 字节；多带 Min/MaxVersion（V1，48B）会被
# 内核按「长度不符」拒绝（ERROR_INVALID_PARAMETER 87）。
_READ_USN_DATA = struct.Struct("<QIIQQQ")  # start, reason, on_close, timeout, wait, journal_id
_USN_RECORD_HEADER = struct.Struct("<IHHQQq q II II HH".replace(" ", ""))

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.DeviceIoControl.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
    ctypes.c_void_p,
]
_kernel32.DeviceIoControl.restype = wintypes.BOOL
_kernel32.CreateFileW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.DWORD,
    wintypes.DWORD,
    ctypes.c_void_p,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.HANDLE,
]
_kernel32.CreateFileW.restype = wintypes.HANDLE
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL


class UsnError(OSError):
    """USN 相关调用失败（无权限 / 日志不存在 / 日志已被重建）。"""


@dataclass(frozen=True)
class JournalInfo:
    """USN 日志当前状态。"""

    journal_id: int
    first_usn: int
    next_usn: int
    lowest_valid_usn: int
    max_usn: int


@dataclass(frozen=True)
class UsnRecord:
    """一条 USN 变更记录（USN_RECORD_V2）。"""

    frn: int
    parent: int
    usn: int
    reason: int
    attributes: int
    name: str

    @property
    def is_dir(self) -> bool:
        return bool(self.attributes & ATTR_DIRECTORY)

    @property
    def deleted(self) -> bool:
        return bool(self.reason & REASON_FILE_DELETE)

    @property
    def renamed(self) -> bool:
        return bool(self.reason & REASON_RENAME_NEW_NAME)

    @property
    def old_name(self) -> bool:
        return bool(self.reason & REASON_RENAME_OLD_NAME)


def _device_path(root: str) -> str:
    return "\\\\.\\" + root.rstrip("\\")


@contextmanager
def open_volume_handle(root: str) -> Iterator[int]:
    """打开卷句柄（读 USN 需要管理员权限）。

    Args:
        root: 卷根，如 ``"C:\\\\"``。

    Yields:
        可用于 ``DeviceIoControl`` 的句柄。

    Raises:
        UsnError: 打开失败（没有管理员权限时 WinError 5）。
    """
    handle = _kernel32.CreateFileW(
        _device_path(root),
        GENERIC_READ,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        None,
        OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if handle in (None, INVALID_HANDLE_VALUE):
        err = ctypes.get_last_error()
        raise UsnError(err, f"无法打开卷 {root}（USN 读取需要管理员权限）")
    try:
        yield handle
    finally:
        _kernel32.CloseHandle(handle)


#: 每个线程复用的 DeviceIoControl 输出缓冲区（按字节数分桶）。
#: 索引增量线程每 0.4s 读一次 USN，旧实现每次都 ``create_string_buffer(256KB)``
#: （清零 + 分配 + 释放），空转时也在持续制造 256KB 垃圾；复用后同一线程只分配一次。
_TLS = threading.local()


def _output_buffer(out_size: int) -> ctypes.Array[ctypes.c_char]:
    """取当前线程复用的输出缓冲区（按尺寸分桶；仅当前线程访问，无需加锁）。"""
    buffers: dict[int, ctypes.Array[ctypes.c_char]] | None = getattr(
        _TLS, "out_buffers", None
    )
    if buffers is None:
        buffers = {}
        _TLS.out_buffers = buffers
    buf = buffers.get(out_size)
    if buf is None:
        buf = ctypes.create_string_buffer(out_size)
        buffers[out_size] = buf
    return buf


def _ioctl(handle: int, code: int, inbuf: bytes, out_size: int) -> bytes:
    """调用一次 DeviceIoControl，返回输出缓冲区的前 ``returned`` 字节。"""
    in_buf = ctypes.create_string_buffer(inbuf, len(inbuf))
    out_buf = _output_buffer(out_size)
    returned = wintypes.DWORD(0)
    ok = _kernel32.DeviceIoControl(
        handle,
        code,
        ctypes.cast(in_buf, ctypes.c_void_p),
        len(inbuf),
        ctypes.cast(out_buf, ctypes.c_void_p),
        out_size,
        ctypes.byref(returned),
        None,
    )
    if not ok:
        err = ctypes.get_last_error()
        raise UsnError(err, "DeviceIoControl 失败")
    # 只复制本次内核实际写入的字节（空闲时通常只有 8 字节游标），不复制整个 256KB
    return out_buf.raw[: returned.value]


def create_journal(handle: int, *, max_size: int = 32 << 20, delta: int = 4 << 20) -> None:
    """在卷上创建 USN 日志（已存在会返回「已激活」错误，可安全忽略）。

    Args:
        handle: 卷句柄。
        max_size: 日志最大字节数。
        delta: 每次扩展的字节数。
    """
    inbuf = struct.pack("<QQQII", max_size, delta, 0, 0, 0)
    try:
        _ioctl(handle, FSCTL_CREATE_USN_JOURNAL, inbuf, 0)
    except UsnError as e:
        if e.errno not in {ERROR_JOURNAL_NOT_ACTIVE, 87, 5}:
            raise


def query_journal(handle: int) -> JournalInfo:
    """查询日志状态。

    Args:
        handle: 卷句柄。

    Returns:
        :class:`JournalInfo`。

    Raises:
        UsnError: 日志不存在或已被删除。
    """
    raw = _ioctl(handle, FSCTL_QUERY_USN_JOURNAL, b"", _USN_JOURNAL_DATA.size)
    if len(raw) < _USN_JOURNAL_DATA.size:
        raise UsnError(0, "USN 日志查询返回数据过短")
    jid, first, nxt, lowest, mx, _size, _delta = _USN_JOURNAL_DATA.unpack_from(raw)
    return JournalInfo(jid, first, nxt, lowest, mx)


def query_journal_of(root: str) -> JournalInfo:
    """打开卷并查询日志状态（便捷入口，出错自动关闭句柄）。"""
    with open_volume_handle(root) as handle:
        return query_journal(handle)


def read_journal(
    handle: int,
    start_usn: int,
    *,
    journal_id: int,
    max_records: int = 4096,
    buffer_bytes: int = 1 << 18,
) -> tuple[int, list[UsnRecord]]:
    """从 ``start_usn`` 往后读取一批变更记录。

    Args:
        handle: 卷句柄。
        start_usn: 起始 USN（上次保存的 ``next_usn``）。
        journal_id: 日志 id（``query_journal`` 的 ``journal_id``）。必须传真实 id：
            实测传 0 会被内核按「参数非法」拒绝（WinError 87）；同时它也是
            「日志是否被重建」的判据。
        max_records: 单次最多返回的记录条数（攒够即返回，剩下的下次再读）。
        buffer_bytes: 底层输出缓冲区大小。

    Returns:
        ``(next_usn, records)``。``next_usn`` 是这批记录之后的游标，必须存盘。

    Raises:
        UsnError: 起始 USN 早于日志最旧记录（日志被覆盖）或日志已被重建 ——
            调用方需要全量重建索引。
    """
    inbuf = _READ_USN_DATA.pack(start_usn, WATCHED_REASONS, 0, 0, 0, journal_id)
    raw = _ioctl(handle, FSCTL_READ_USN_JOURNAL, inbuf, buffer_bytes)
    if len(raw) < 8:
        return start_usn, []
    next_usn = struct.unpack_from("<Q", raw, 0)[0]
    records: list[UsnRecord] = []
    pos = 8
    size = len(raw)
    while pos + _USN_RECORD_HEADER.size <= size:
        (rec_len, major, _minor, frn, parent, usn, _ts, reason, _src, _sid, attrs, nlen, noff) = (
            _USN_RECORD_HEADER.unpack_from(raw, pos)
        )
        if rec_len < 60 or pos + rec_len > size:
            break
        if major == 2 and nlen:
            raw_name = raw[pos + noff : pos + noff + nlen]
            name = raw_name.decode("utf-16-le", "replace")
            records.append(
                UsnRecord(
                    frn=frn & 0x0000FFFFFFFFFFFF,
                    parent=parent & 0x0000FFFFFFFFFFFF,
                    usn=usn,
                    reason=reason,
                    attributes=attrs,
                    name=name,
                )
            )
        pos += rec_len
    if len(records) > max_records:
        # 截断时必须把游标退回到「第一条没处理的记录」的 USN，否则这批之后的
        # 记录会被永久跳过（内核返回的 next 是整批的末尾）。
        next_usn = records[max_records].usn
        del records[max_records:]
    return next_usn, records


def read_journal_of(
    root: str,
    start_usn: int,
    *,
    journal_id: int,
    max_records: int = 4096,
) -> tuple[int, list[UsnRecord]]:
    """打开卷、读一批变更、关闭（便捷入口）。"""
    with open_volume_handle(root) as handle:
        return read_journal(
            handle, start_usn, journal_id=journal_id, max_records=max_records
        )