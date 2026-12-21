"""紧凑二进制编解码：LEB128 变长整数 + NTFS 时间戳 ↔ 27 位日期码。

索引文件里「宽度差异大」的数值（名字长度、共享前缀长、超过 4GB 的体积）用变长
整数编码；宽度固定的字段（FRN / 父 FRN / 体积 / 时间 / 属性）直接用原生小端数组，
加载时 ``array.frombytes`` 零解析。

约定：本模块只做纯函数编解码，不碰 IO、不含状态，可被任意层安全引用。
"""

from __future__ import annotations

#: NTFS 的 64 位时间戳起点（1601-01-01）到 Unix 纪元的秒差
FILETIME_UNIX_DELTA = 11_644_473_600

#: 日期码里「当日分钟数」占的位数（1440 分钟 < 2^11）
MINUTE_BITS = 11
MINUTE_MASK = (1 << MINUTE_BITS) - 1


def write_varint(buf: bytearray, value: int) -> None:
    """把非负整数按 LEB128 追加到 ``buf``。

    Args:
        buf: 目标缓冲区（原地追加）。
        value: 待编码的非负整数；负数会被当作无符号大数（调用方保证非负）。

    Raises:
        ValueError: ``value`` 为负数。
    """
    if value < 0:
        raise ValueError(f"varint 只接受非负整数，收到 {value}")
    while value >= 0x80:
        buf.append((value & 0x7F) | 0x80)
        value >>= 7
    buf.append(value)


def read_varint(data: bytes | bytearray | memoryview, pos: int) -> tuple[int, int]:
    """从 ``data[pos]`` 起解出一个 LEB128 变长整数。

    Args:
        data: 源缓冲区。
        pos: 起始下标。

    Returns:
        ``(value, next_pos)``：解出的整数与下一个字节的下标。

    Raises:
        IndexError: 缓冲区在整数结束前耗尽（文件被截断）。
    """
    result = 0
    shift = 0
    size = len(data)
    while True:
        if pos >= size:
            raise IndexError("varint 越界：索引文件可能被截断")
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7
        if shift > 63:
            raise ValueError("varint 过长（>63 位），索引文件可能损坏")


def common_prefix(a: bytes, b: bytes) -> int:
    """两个字节串的公共前缀长度（比逐字节比较快一倍的纯函数实现）。

    做法：取等长前缀 → 大端整数 → 异或；最高不同位的位长直接给出「不同的字节数」
    （``ceil(bit_length / 8)``），剩下的就是相同的前缀字节数。全部在 C 层完成
    （60 万对名字实测 0.69s → 0.37s），是名字前置编码（每对相邻名字一次）的热点。

    Args:
        a: 前一个字节串。
        b: 后一个字节串。

    Returns:
        公共前缀的字节数（0 ≤ 结果 ≤ min(len(a), len(b))）。
    """
    limit = len(a) if len(a) < len(b) else len(b)
    if not limit:
        return 0
    diff = int.from_bytes(a[:limit], "big") ^ int.from_bytes(b[:limit], "big")
    if not diff:
        return limit
    return limit - ((diff.bit_length() + 7) >> 3)


def filetime_to_code(filetime: int) -> int:
    """NTFS 的 100ns FILETIME → 27 位日期码（日序号 << 11 | 当日分钟数）。

    为什么用分钟精度：界面只显示到分钟，时间过滤（今天 / 本周 / 本年）按天判定，
    精度再高都是浪费；27 位能覆盖 1970-01-01 到 2149-01-01，足够任何一台机器的
    文件时间。1970 年之前的文件一律编码为 0（界面上显示为空）。

    Args:
        filetime: 自 1601-01-01 起的 100 纳秒数（MFT 里的原始值）。

    Returns:
        ``days << 11 | minutes``，始终非负，可直接存 u32。
    """
    if filetime <= 0:
        return 0
    seconds = filetime // 10_000_000 - FILETIME_UNIX_DELTA
    if seconds <= 0:
        return 0
    days = seconds // 86_400
    if days > 0xFFFF:
        return 0xFFFF << MINUTE_BITS  # 2149 年之后统一夹到上限
    return (days << MINUTE_BITS) | ((seconds % 86_400) // 60)


def code_to_seconds(code: int) -> int:
    """27 位日期码 → Unix 秒（供过滤与显示使用）。

    Args:
        code: ``filetime_to_code`` 的产物（0 表示未知 / 1970 年前）。

    Returns:
        该时刻的 Unix 时间戳秒数；``code == 0`` 时返回 0。
    """
    if not code:
        return 0
    return (code >> MINUTE_BITS) * 86_400 + (code & MINUTE_MASK) * 60


def today_code(now_seconds: int) -> int:
    """把「某个 Unix 秒」规整成当日零点的日期码，便于按天比较。

    Args:
        now_seconds: Unix 秒。

    Returns:
        当日 00:00 的日期码（分钟位为 0）。
    """
    return ((now_seconds // 86_400) << MINUTE_BITS) if now_seconds > 0 else 0