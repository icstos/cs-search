"""持久化层：内容索引 ↔ ``.csctx`` 纯二进制文件（每卷一份，与文件名索引同目录同前缀）。

布局（全部小端；变长整数复用 :mod:`csearch.infra.mftidx.codec` 的 LEB128）::

    [HEADER 128B]
    [TERMS]  前置编码词表（按词条 UTF-8 字节序排序；32 个词条一块，块内共享前缀）
    [TIDX]   每个词表块的起始偏移 u32 × (块数 + 1)
    [POST]   倒排表：逐词条 → varint(项数) + 每项 varint((FRN 增量 << 4) | 词频)
    [DOCS]   文档表（按 FRN 升序）→ varint(FRN 增量) varint(日期码) varint(体积)

为什么这样最小（改前先读）：

* **词表**是最大的一笔（每个词条至少出现一次）：按字节序排序后前置编码，相邻词条
  共享前缀（``_`` / ``pre`` / 同根词极多），实测能省三到五成；
* **倒排表**里 FRN 升序排列 → 增量几乎都是 1~2 字节的 varint；词频（饱和 ≤15）
  直接塞进同一个 varint 的低 4 位，一个倒排项只要一个 varint；
* **文档表**只存 FRN + 变更检测基线（日期码、体积），**不存路径 / 名称** —— 那是
  FRN 文件名索引的职责，搜到之后拿 FRN 回查即可；文档表因此几乎不计体积。

头部（128 字节）::

    0  8s magic  8 H version  10 H max_file_mb  12 I header_size
    16 I doc_count  20 I term_count  24 I posting_count  28 I block_count
    32 Q serial
    40 11 × (I offset, I size)   → 结束于 128（只用前 4 组，其余保留为 0）

``max_file_mb`` 是构建该索引时的单文件上限（索引配置指纹）：重启加载后与新配置
比对，变了只重算受影响文档（不再整卷重读），并把新上限随下一次落盘写回头部。

损坏 / 版本不符 / 配置缺失 / 卷序列号不匹配 → :func:`load` 返回 ``None``，由引擎走
对该卷的对齐（绝不半读半信）。
"""

from __future__ import annotations

import os
import struct
import sys
from array import array

from csearch.infra.content.index import FRN_SHIFT, ContentIndex
from csearch.infra.mftidx.codec import common_prefix, write_varint

MAGIC = b"CSCTX001"
#: 文件格式版本：与内存结构 / 配置指纹（max_file_mb）绑定，改了编码就 +1
VERSION = 2
HEADER_SIZE = 128
#: 词表每块的词条数：块首独立存储，块内只存「共享前缀长 + 后缀」。越小越好随机访问，
#: 越大越省空间 —— 与文件名索引取同一个值（32），实测够用。
TERMS_PER_BLOCK = 32

_SEC_TERMS, _SEC_TIDX, _SEC_POST, _SEC_DOCS = 0, 1, 2, 3
_SECTIONS = 11


def _array_from(data: bytes | memoryview, code: str) -> array:
    """区段字节 → 定宽数组（与 mftidx.binfmt 同一约定：小端）。"""
    arr = array(code)
    arr.frombytes(data)
    if sys.byteorder != "little":
        arr.byteswap()
    return arr


def _swapped(arr: array) -> bytes:
    copy = array(arr.typecode, arr)
    copy.byteswap()
    return copy.tobytes()


# --------------------------------------------------------------------- 写盘
def save(path: str, index: ContentIndex) -> int:
    """把内存索引写成 ``.csctx``（临时文件 + ``os.replace`` 原子替换）。

    Args:
        path: 目标文件路径。
        index: 单卷内容索引。

    Returns:
        写入的总字节数。

    Raises:
        OSError: 目标目录不可写 / 磁盘满。
    """
    with index._lock:  # noqa: SLF001 —— 同包持久化层，持锁做快照式编码
        terms = sorted(index._terms)
        terms_blob = bytearray()
        tidx = array("I")
        post_blob = bytearray()
        post_append = post_blob.append
        posting_count = 0
        prev = b""
        for i, term in enumerate(terms):
            raw = term.encode("utf-8")
            if i % TERMS_PER_BLOCK == 0:
                tidx.append(len(terms_blob))
                shared = 0
                prev = b""
            else:
                shared = common_prefix(prev, raw)
            write_varint(terms_blob, shared)
            write_varint(terms_blob, len(raw) - shared)
            terms_blob += raw[shared:]
            prev = raw

            arr = index._terms[term]  # noqa: SLF001
            write_varint(post_blob, len(arr))
            last = 0
            for packed in arr:
                frn = packed >> FRN_SHIFT
                # FRN 增量 << 4 | 词频（≤15）：一个倒排项就一个 varint。
                # 行内快路：单字节（<0x80）与双字节（<0x4000）直接拼字节，不调函数；
                # 值编码仍是标准 LEB128（与 write_varint 逐字节一致）。
                value = ((frn - last) << 4) | (packed & 0x0F)
                if value < 0x80:
                    post_append(value)
                elif value < 0x4000:
                    post_append((value & 0x7F) | 0x80)
                    post_append(value >> 7)
                else:
                    write_varint(post_blob, value)
                last = frn
            posting_count += len(arr)
        tidx.append(len(terms_blob))

        docs_blob = bytearray()
        last = 0
        for frn, stamp in sorted(index._docs.items()):  # noqa: SLF001
            write_varint(docs_blob, frn - last)
            last = frn
            write_varint(docs_blob, stamp >> 40)  # 日期码
            write_varint(docs_blob, stamp & ((1 << 40) - 1))  # 体积

    # 直接持有 bytearray / bytes（fh.write 接受缓冲区），不再为落盘额外复制一大份
    sections: list[bytes | bytearray] = [
        terms_blob,
        tidx.tobytes() if sys.byteorder == "little" else _swapped(tidx),
        post_blob,
        docs_blob,
    ]
    offsets: list[tuple[int, int]] = []
    pos = HEADER_SIZE
    for sec in sections:
        offsets.append((pos, len(sec)))
        pos += len(sec)

    header = bytearray(HEADER_SIZE)
    struct.pack_into(
        "<8sHHI", header, 0, MAGIC, VERSION, index.max_file_mb & 0xFFFF, HEADER_SIZE
    )
    struct.pack_into(
        "<IIII",
        header,
        16,
        len(index._docs),  # noqa: SLF001
        len(terms),
        posting_count,
        len(tidx) - 1,
    )
    struct.pack_into("<Q", header, 32, index.serial)
    for i in range(_SECTIONS):
        if i < len(offsets):
            off, size = offsets[i]
        else:
            off, size = 0, 0
        struct.pack_into("<II", header, 40 + i * 8, off, size)

    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(header)
        for sec in sections:
            fh.write(sec)
    os.replace(tmp, path)
    return pos


# --------------------------------------------------------------------- 读盘
def load(path: str, root: str) -> ContentIndex | None:
    """读取 ``.csctx`` → :class:`ContentIndex`；缺失 / 版本不符 / 损坏 → ``None``。"""
    try:
        with open(path, "rb") as fh:
            blob = fh.read()
    except OSError:
        return None
    if len(blob) < HEADER_SIZE:
        return None
    magic, version, max_file_mb, header_size = struct.unpack_from("<8sHHI", blob, 0)
    if (
        magic != MAGIC
        or version != VERSION
        or header_size != HEADER_SIZE
        or max_file_mb == 0
    ):
        return None
    doc_count, term_count, posting_count, block_count = struct.unpack_from(
        "<IIII", blob, 16
    )
    serial = struct.unpack_from("<Q", blob, 32)[0]
    # 区段用 memoryview 零拷贝切分（旧写法每个区段都复制一份 bytes，加载大索引时
    # 峰值多占一整份文件）；解码器只做下标读取，不依赖 bytes 类型
    view = memoryview(blob)

    def cut(section: int) -> memoryview:
        off, size = struct.unpack_from("<II", blob, 40 + section * 8)
        if off < HEADER_SIZE or off + size > len(blob):
            raise ValueError("区段越界")
        return view[off : off + size]

    try:
        terms_blob = cut(_SEC_TERMS)
        tidx = _array_from(cut(_SEC_TIDX), "I")
        post_blob = cut(_SEC_POST)
        docs_blob = cut(_SEC_DOCS)
        if len(tidx) != block_count + 1:
            return None
        terms = _decode_terms(terms_blob, tidx, term_count)
        if len(terms) != term_count:
            return None
        docs = _decode_docs(docs_blob, doc_count)
        if len(docs) != doc_count:
            return None
        term_postings, decoded_postings = _decode_postings(post_blob, terms)
        if decoded_postings != posting_count:
            return None
    except (IndexError, ValueError, UnicodeDecodeError, struct.error):
        return None
    index = ContentIndex(root, serial, max_file_mb=max_file_mb)
    index._install(term_postings, docs)  # noqa: SLF001
    return index


def _decode_terms(blob: bytes | memoryview, tidx: array, total: int) -> list[str]:
    """前置编码词表 → 词条列表（按原序，即字节序）。"""
    terms: list[str] = []
    slow = _read_varint
    for blk in range(len(tidx) - 1):
        pos = tidx[blk]
        prev = b""
        for _ in range(TERMS_PER_BLOCK):
            if len(terms) >= total:
                return terms
            head = blob[pos]
            if head < 0x80:
                shared = head
                pos += 1
            else:
                shared, pos = slow(blob, pos)
            head = blob[pos]
            if head < 0x80:
                suffix_len = head
                pos += 1
            else:
                suffix_len, pos = slow(blob, pos)
            if pos + suffix_len > len(blob):
                raise ValueError("词表区段被截断")
            raw = prev[:shared] + bytes(blob[pos : pos + suffix_len])
            pos += suffix_len
            prev = raw
            terms.append(raw.decode("utf-8"))
    return terms


def _decode_docs(blob: bytes | memoryview, total: int) -> dict[int, int]:
    """文档表 → ``{FRN: stamp}``。"""
    docs: dict[int, int] = {}
    pos = 0
    frn = 0
    slow = _read_varint
    for _ in range(total):
        delta, pos = slow(blob, pos)
        mtime_code, pos = slow(blob, pos)
        size, pos = slow(blob, pos)
        frn += delta
        docs[frn] = (mtime_code << 40) | size
    return docs


def _decode_postings(
    blob: bytes | memoryview, terms: list[str]
) -> tuple[dict[str, array], int]:
    """倒排表区段 → ``{词条: array('Q')}`` 与解出的总项数。

    解 varint 直写在循环里（此处是全文件最大热路径：几十万到几百万倒排项）：
    单字节值一条下标 + 比较就解完，不再逐项调函数；截断由 ``blob[pos]`` 自然抛
    ``IndexError``（由 :func:`load` 统一转成「索引作废」）。
    """
    out: dict[str, array] = {}
    pos = 0
    total = 0
    for term in terms:
        # 词条项数（varint）
        byte = blob[pos]
        pos += 1
        if byte < 0x80:
            count = byte
        else:
            count = byte & 0x7F
            shift = 7
            while True:
                byte = blob[pos]
                pos += 1
                count |= (byte & 0x7F) << shift
                if byte < 0x80:
                    break
                shift += 7
                if shift > 63:
                    raise ValueError("varint 过长（>63 位），索引文件可能损坏")
        arr = array("Q")
        append = arr.append
        last = 0
        for _ in range(count):
            byte = blob[pos]
            pos += 1
            if byte < 0x80:
                value = byte
            else:
                value = byte & 0x7F
                shift = 7
                while True:
                    byte = blob[pos]
                    pos += 1
                    value |= (byte & 0x7F) << shift
                    if byte < 0x80:
                        break
                    shift += 7
                    if shift > 63:
                        raise ValueError("varint 过长（>63 位），索引文件可能损坏")
            last += value >> 4
            append((last << FRN_SHIFT) | (value & 0x0F))
        total += count
        if arr:
            out[term] = arr
    return out, total


def _read_varint(blob: bytes | memoryview, pos: int) -> tuple[int, int]:
    """LEB128 解码（热路径：200 万倒排项逐项调 ``read_varint`` 太慢，这里内联快路）。"""
    byte = blob[pos]
    pos += 1
    if byte < 0x80:
        return byte, pos
    result = byte & 0x7F
    shift = 7
    while True:
        byte = blob[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if byte < 0x80:
            return result, pos
        shift += 7
        if shift > 63:
            raise ValueError("varint 过长（>63 位），索引文件可能损坏")