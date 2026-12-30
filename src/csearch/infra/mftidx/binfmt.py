"""纯二进制索引文件：128 字节头 + 定宽数组 + 前置编码名字块。

为什么这么排（改前先读，体积预算见 ``tools/bench``）：

* **名字是最大的一笔开销**。1.2M 条目的人均名字长度约 24 字节（UTF-8），原样存要
  28.6MB，直接撑爆 30MB 预算。名字按 **casefold 排序** 后相邻项共享前缀极多
  （实测共享率 72.6%），所以按 32 个名字一块做前置编码（块首名字独立存储，块内
  只存「共享长度 + 后缀」）。块索引只占 4 字节 / 32 个名字。
* **数值字段宽度固定**：FRN / 父 FRN / 体积 / 时间 / 属性各占定宽数组，加载时
  ``array.frombytes`` 零解析（1.2M 条目也能瞬间就位）。超过 4GiB 的极少数体积
  单独进溢出表（变长整数对），不影响主体。
* **时间只存分钟精度**（27 位日期码，见 :mod:`codec`）：界面显示到分钟、过滤按天，
  多存的精度全是浪费。

布局::

    [HEADER 128B]
    [NAMES]  前置编码名字块（按 casefold 排序）
    [BIDX]   每块起始偏移 u32（块数 + 1）
    [FRN]    条目 FRN            u32 × n
    [PARENT] 父目录 FRN          u32 × n
    [SIZE]   体积（0xFFFFFFFF=溢出）u32 × n
    [MTIME]  27 位日期码          u32 × n
    [FLAGS]  属性位               u8  × n
    [SEXT]   溢出体积：变长整数对（下标, 体积）

下标一律是「名称序」——同一个下标在以上所有区段里指同一条目。
"""

from __future__ import annotations

import os
import struct
import sys
from array import array
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field

from csearch.infra.mftidx.codec import read_varint, write_varint

MAGIC = b"CSIDX001"
#: 索引格式版本。**2**：条目语义从「一条 MFT 记录一条条目」改成「一个 $FILE_NAME 一条
#: 条目」（多硬链接文件在每个链接目录下都要能搜到）。**3**：修复 USN 批量回放丢条目/
#: 目录映射断链的旧索引 —— 旧文件里可能缺目录（子项路径缺层级）或缺新文件，读到版本
#: 不符会返回 None，由引擎自动走全量重建 —— 这是升级后第一次启动需要管理员的原因。
VERSION = 3
HEADER_SIZE = 128
#: 每个名字块包含的名字数：块内前置编码，块首独立（越小越好随机访问，越大越省空间）
NAMES_PER_BLOCK = 32
#: 体积超过 32 位就落溢出表（4GiB 以上的文件在个人机上极少）
SIZE_MAX = 0xFFFFFFFF

#: 区段槽位（头部里的 8 组 (offset, size)）
_SEC_NAMES, _SEC_BIDX, _SEC_FRN, _SEC_PARENT = 0, 1, 2, 3
_SEC_SIZE, _SEC_MTIME, _SEC_FLAGS, _SEC_SEXT = 4, 5, 6, 7

@dataclass
class IndexPayload:
    """待写盘 / 刚读盘的一份索引数据（未展开名字，只含区段原始字节）。"""

    serial: int = 0
    journal_id: int = 0
    next_usn: int = 0
    entry_count: int = 0
    frn: array = field(default_factory=lambda: array("I"))
    parent: array = field(default_factory=lambda: array("I"))
    size: array = field(default_factory=lambda: array("I"))
    mtime: array = field(default_factory=lambda: array("I"))
    flags: bytearray = field(default_factory=bytearray)
    #: 下标 → 真实体积（仅 >4GiB 的条目）
    size_ext: dict[int, int] = field(default_factory=dict)
    #: 前置编码后的名字区段与块索引（读盘时来自文件，写盘时由 :func:`save` 生成）
    names_blob: bytes = b""
    block_off: array = field(default_factory=lambda: array("I"))


# --------------------------------------------------------------------- 名字编解码
def encode_names(names: Sequence[bytes]) -> tuple[bytes, array]:
    """把**已排序**的名字列表前置编码成名字区段 + 块索引。

    热路径是每对相邻名字的「公共前缀长 + 后缀」：这里把 ``common_prefix`` 的
    位运算内联在循环里（省去 60 万次函数调用与重复的 len 计算），且当共享前缀
    与后缀都 <128（几乎恒成立）时两个长度一个字节写完（与 ``write_varint`` 逐字节
    一致）。60 万名字实测 565ms → 463ms。

    Args:
        names: 按 casefold 排序后的名字（UTF-8 字节串；可为惰性视图，只需
            ``len`` + 逐下标取 ``bytes``）。

    Returns:
        ``(names_blob, block_off)``：前者是全部名字块，后者是每块起始字节偏移
        （长度 = 块数 + 1，末位等于区段总长度）。
    """
    out = bytearray()
    blocks = array("I")
    append = out.append
    extend = out.extend
    add_block = blocks.append
    from_bytes = int.from_bytes
    per_block = NAMES_PER_BLOCK
    prev = b""
    prev_len = 0
    for i in range(len(names)):
        name = names[i]
        nlen = len(name)
        if i % per_block == 0:
            add_block(len(out))
            prev = b""
            prev_len = 0
            shared = 0
        else:
            # 与 codec.common_prefix 同一算法（取等长前缀 → 大端整数 → 异或，最高
            # 不同位给出相同字节数），只是不调函数。
            limit = prev_len if prev_len < nlen else nlen
            if limit:
                diff = from_bytes(prev[:limit], "big") ^ from_bytes(name[:limit], "big")
                shared = limit if not diff else limit - ((diff.bit_length() + 7) >> 3)
            else:
                shared = 0
        suffix = nlen - shared
        # 行内单字节快路径：名字长度与共享前缀几乎恒 <128（共享前缀必 <128，否则
        # 走慢路）；值编码本身仍是标准 LEB128。
        if shared < 0x80 and suffix < 0x80:
            append(shared)
            append(suffix)
        else:
            value = shared
            while value >= 0x80:
                append((value & 0x7F) | 0x80)
                value >>= 7
            append(value)
            value = suffix
            while value >= 0x80:
                append((value & 0x7F) | 0x80)
                value >>= 7
            append(value)
        extend(name[shared:])
        prev = name
        prev_len = nlen
    add_block(len(out))
    if sys.byteorder != "little":
        blocks.byteswap()
    return bytes(out), blocks


def iter_names(payload: IndexPayload) -> Iterator[bytes]:
    """按名称序逐条还原名字（块内前缀重建）。

    Args:
        payload: 含 ``names_blob`` / ``block_off`` / ``entry_count`` 的索引数据。

    Yields:
        每条名字的 UTF-8 字节串。

    Raises:
        IndexError: 名字区段被截断（文件损坏）。
    """
    blob = payload.names_blob
    blocks = payload.block_off
    total = payload.entry_count
    idx = 0
    nblocks = len(blocks) - 1
    slow_varint = read_varint
    for blk in range(nblocks):
        pos = blocks[blk]
        prev = b""
        for _ in range(NAMES_PER_BLOCK):
            if idx >= total:
                return
            # 行内单字节快路径（共享前缀 / 后缀长几乎恒 <128）：60 万名字里
            # 120 万次 varint 解码从「函数调用」降为「一次下标 + 比较」。
            head = blob[pos]
            if head < 0x80:
                shared = head
                pos += 1
            else:
                shared, pos = slow_varint(blob, pos)
            head = blob[pos]
            if head < 0x80:
                suffix_len = head
                pos += 1
            else:
                suffix_len, pos = slow_varint(blob, pos)
            name = prev[:shared] + blob[pos : pos + suffix_len]
            pos += suffix_len
            prev = name
            idx += 1
            yield name


# --------------------------------------------------------------------- 写盘
def save(path: str, payload: IndexPayload, names: Sequence[bytes]) -> int:
    """把索引写成单个二进制文件（临时文件 + 原子替换）。

    Args:
        path: 目标文件路径。
        payload: 定宽数组与元数据（体积需已压到 u32，溢出项放在 ``size_ext``）。
        names: **按 casefold 排序**的名字列表（UTF-8），与 ``payload`` 下标一一对应。

    Returns:
        写入的总字节数。

    Raises:
        OSError: 目标目录不可写 / 磁盘满。
        ValueError: 名字数量与条目数不一致。
    """
    if len(names) != payload.entry_count:
        raise ValueError(f"名字数 {len(names)} 与条目数 {payload.entry_count} 不一致")

    names_blob, block_off = encode_names(names)
    sections: list[bytes] = [
        names_blob,
        block_off.tobytes() if sys.byteorder == "little" else _swapped(block_off),
        payload.frn.tobytes(),
        payload.parent.tobytes(),
        payload.size.tobytes(),
        payload.mtime.tobytes(),
        bytes(payload.flags),
        _encode_size_ext(payload.size_ext),
    ]

    offsets: list[tuple[int, int]] = []
    pos = HEADER_SIZE
    for sec in sections:
        offsets.append((pos, len(sec)))
        pos += len(sec)

    header = bytearray(HEADER_SIZE)
    # 0  8s magic      8  H version      10 H flags
    # 12 I  header_size   16 I entry_count  20 I block_count
    # 24 Q  serial        32 Q journal_id   40 q next_usn
    # 48 I  overflow      52 I reserved
    # 56 8 × (I offset, I size)
    struct.pack_into("<8sHHI", header, 0, MAGIC, VERSION, 0, HEADER_SIZE)
    struct.pack_into("<III", header, 16, payload.entry_count, len(block_off) - 1, 0)
    struct.pack_into(
        "<QQq", header, 24, payload.serial, payload.journal_id, payload.next_usn
    )
    struct.pack_into("<I", header, 48, len(payload.size_ext))
    for i, (off, size) in enumerate(offsets):
        struct.pack_into("<II", header, 56 + i * 8, off, size)

    tmp = path + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(header)
        for sec in sections:
            fh.write(sec)
    os.replace(tmp, path)
    return pos


def _swapped(arr: array) -> bytes:
    copy = array(arr.typecode, arr)
    copy.byteswap()
    return copy.tobytes()


def _encode_size_ext(size_ext: dict[int, int]) -> bytes:
    """溢出体积表：``(下标增量, 体积)`` 变长整数对。"""
    out = bytearray()
    last = 0
    for index in sorted(size_ext):
        write_varint(out, index - last)
        write_varint(out, size_ext[index])
        last = index
    return bytes(out)


# --------------------------------------------------------------------- 读盘
def load(path: str) -> IndexPayload | None:
    """读取索引文件。

    Args:
        path: 索引文件路径。

    Returns:
        :class:`IndexPayload`；文件不存在、版本不符或结构损坏时返回 ``None``
        （调用方据此走全量重建，绝不半读半信）。
    """
    try:
        with open(path, "rb") as fh:
            blob = fh.read()
    except OSError:
        return None
    if len(blob) < HEADER_SIZE:
        return None
    magic, version, _flags, header_size = struct.unpack_from("<8sHHI", blob, 0)
    if magic != MAGIC or version != VERSION or header_size != HEADER_SIZE:
        return None
    count, block_count, _res = struct.unpack_from("<III", blob, 16)
    serial, journal_id, next_usn = struct.unpack_from("<QQq", blob, 24)
    overflow = struct.unpack_from("<I", blob, 48)[0]
    secs = [struct.unpack_from("<II", blob, 56 + i * 8) for i in range(8)]
    # 大区段走 memoryview 零拷贝切分：数组直接 frombytes 从文件缓冲区搬运，
    # 不再先把每个区段各复制一份（旧写法峰值多占一整份索引）
    view = memoryview(blob)

    def cut(index: int) -> memoryview:
        off, size = secs[index]
        if off < HEADER_SIZE or off + size > len(blob):
            return view[0:0]
        return view[off : off + size]

    if len(cut(_SEC_FRN)) != count * 4 or len(cut(_SEC_FLAGS)) != count:
        return None
    if len(cut(_SEC_BIDX)) != (block_count + 1) * 4:
        return None

    payload = IndexPayload(
        serial=serial,
        journal_id=journal_id,
        next_usn=next_usn,
        entry_count=count,
        names_blob=bytes(cut(_SEC_NAMES)),
        block_off=_array_from(cut(_SEC_BIDX), "I"),
        frn=_array_from(cut(_SEC_FRN), "I"),
        parent=_array_from(cut(_SEC_PARENT), "I"),
        size=_array_from(cut(_SEC_SIZE), "I"),
        mtime=_array_from(cut(_SEC_MTIME), "I"),
        flags=bytearray(cut(_SEC_FLAGS)),
    )
    if overflow:
        payload.size_ext = _decode_size_ext(cut(_SEC_SEXT), overflow)
    return payload


def _array_from(data: bytes | memoryview, code: str) -> array:
    arr = array(code)
    arr.frombytes(data)
    if sys.byteorder != "little":
        arr.byteswap()
    return arr


def _decode_size_ext(data: bytes, expected: int) -> dict[int, int]:
    out: dict[int, int] = {}
    pos = 0
    last = 0
    try:
        for _ in range(expected):
            delta, pos = read_varint(data, pos)
            value, pos = read_varint(data, pos)
            last += delta
            out[last] = value
    except (IndexError, ValueError):
        return out
    return out
