"""MFT 全量扫描：用 ``dissect.ntfs`` 打开卷、拿到 ``$MFT`` 的物理分布，自己顺序读并解析。

为什么要「借 dissect 定位 + 自己解析字段」（改前先读）：

* 全量索引的瓶颈是逐记录解析。``dissect.ntfs`` 的 ``MftRecord.from_bytes`` 走的是
  cstruct 字段树，实测 **171 µs/记录**，1.2M 条要 3 分钟；而只取我们要的五个字段
  （FRN / 父 FRN / 名字 / 属性 / 体积 / 时间）用 ``struct`` 直读是 **2.6 µs/记录**，
  1.2M 条 7.5 秒 —— 这是「秒级全量索引」的前提。
* 定位仍然是 ``dissect.ntfs`` 的活：解析 ``$BOOT`` 拿到记录大小 / 簇大小，解开
  ``$MFT`` 的 ``$DATA`` 数据运行（dataruns）拿到物理位置。这部分是 NTFS 的疑难结构，
  自己写容易在碎片的 MFT 上翻车。

解析只保留「能成树、能搜、能显示」的最小集合：不存完整路径（路径由 FRN 父子关系
实时拼接），跳过 DOS 8.3 别名名与 NTFS 元数据文件。
"""

from __future__ import annotations

import struct
from array import array
from collections.abc import Callable
from dataclasses import dataclass, field
from threading import Event

from dissect.ntfs import NTFS
from dissect.ntfs.c_ntfs import ATTRIBUTE_TYPE_CODE

from csearch.infra.mftidx.codec import filetime_to_code
from csearch.infra.mftidx.winvol import SECTOR_SIZE, open_raw_volume

#: 进度回调：(阶段, 当前, 总数, 说明)
ProgressFn = Callable[[str, int, int | None, str], None]

#: 单次从卷上读取的字节数（8MiB，扇区对齐）
CHUNK_BYTES = 8 << 20

# ---- FILE 记录头（NTFS 3.x，1KB 记录；字段偏移不随记录大小变化）
_OFF_SEQUENCE = 16
_OFF_FLAGS = 22
_OFF_ATTR_OFFSET = 20
_OFF_BYTES_IN_USE = 24
_RECORD_IN_USE = 0x0001
_RECORD_IS_DIR = 0x0002

# ---- 属性头
_ATTR_FILE_NAME = 0x30
_ATTR_END = 0xFFFFFFFF
_ATTR_MIN_LEN = 24
_ATTR_HEADER_LEN = 16
_ATTR_NON_RESIDENT = 8  # 属性头里 FormCode 的偏移

#: 属性类型：``$STANDARD_INFORMATION`` / 未命名的 ``$DATA``
_ATTR_STANDARD_INFO = 0x10
_ATTR_DATA = 0x80
#: ``$STANDARD_INFORMATION`` 内字段偏移（顺序见 NTFS 定义：创建 / 修改 / MFT 变更 / 访问）：
#: 修改时间在 8，文件属性在 32。
_SI_MTIME = 8
_SI_ATTRS = 32
#: 非常驻属性头内的 ``RealSize``（真实体积）
_NR_REAL_SIZE = 48
#: 文件属性位：隐藏 / 系统
_ATTR_FILE_HIDDEN = 0x00000002
_ATTR_FILE_SYSTEM = 0x00000004

#: ``$FILE_NAME`` 结构内的字段偏移
_FN_PARENT = 0
_FN_MTIME = 16
_FN_SIZE = 48
_FN_NAME_LEN = 64
_FN_NAMESPACE = 65
_FN_NAME = 66
#: 名字命名空间：2 = DOS 8.3 别名（要跳过），3 = Win32+DOS（首选）
_NS_DOS = 2
_NS_WIN32_DOS = 3

#: NTFS 元数据文件（$MFT / $LogFile / $Volume / $Extend …）都占着 0~23 号记录，
#: 它们既不该出现在结果里，也不该成为任何条目的父目录 —— 唯一的例外是**根目录**
#: （记录 5）：所有盘符根下的条目都以它为父，过滤掉它会让整棵树的顶层全部悬空。
METADATA_MAX_FRN = 24
ROOT_FRN = 5

#: 目录项属性：文件夹
FLAG_DIR = 0x01
#: 目录项属性：隐藏 / 系统（保留给后续过滤，界面暂不展示）
FLAG_HIDDEN = 0x02
FLAG_SYSTEM = 0x04


@dataclass
class MftScan:
    """一次全量扫描的产物：按 MFT 记录顺序收集的条目原始数据。

    ``names`` 与各个 ``array`` 一一对应（同一下标是同一条目）。体积在保存索引时
    再压到 u32（超过 4GiB 的少数条目写进溢出表），这里先用 64 位接住原值。
    """

    names: list[str] = field(default_factory=list)
    frn: array = field(default_factory=lambda: array("I"))
    parent: array = field(default_factory=lambda: array("I"))
    size: array = field(default_factory=lambda: array("Q"))
    mtime: array = field(default_factory=lambda: array("I"))
    flags: bytearray = field(default_factory=bytearray)

    def __len__(self) -> int:
        return len(self.names)


def _apply_fixup(buf: bytearray, off: int, rec_size: int) -> None:
    """就地应用更新序列数组（多扇区记录每个扇区末尾 2 字节被换成 USN）。

    记录是 1KB 而扇区 512B，所以每条记录有 2 个「尾巴」需要还原；不还原的话，
    刚好跨扇区边界的字段会读到前一条记录的残留字节。

    Args:
        buf: 含整条记录的缓冲区（原地修改）。
        off: 记录起始偏移。
        rec_size: 记录字节数。
    """
    usa_off = buf[off + 4] | (buf[off + 5] << 8)
    usa_cnt = buf[off + 6] | (buf[off + 7] << 8)
    if usa_cnt < 2 or usa_off + usa_cnt * 2 > rec_size:
        return
    base = off + usa_off
    for i in range(1, usa_cnt):
        tail = off + i * SECTOR_SIZE - 2
        rep = buf[base + i * 2 : base + i * 2 + 2]
        buf[tail] = rep[0]
        buf[tail + 1] = rep[1]


def _parse_record(
    buf: bytearray, off: int, rec_size: int
) -> tuple[int, int, int, str, int] | None:
    """解析一条 FILE 记录，只取建树与展示需要的字段。

    数据来源为什么不是 ``$FILE_NAME``（改前先读）：``$FILE_NAME`` 里的体积与时间只在
    「名字相关」的操作里才刷新，文件被追加写、被覆盖后它常常还是旧值 —— 真机上抽样
    对比 ``os.stat`` 有 40%+ 不一致。权威位置是 ``$STANDARD_INFORMATION``（修改时间 /
    属性）与 ``$DATA`` 的 ``RealSize``（体积），所以这里一次遍历同时取三处，取不到的
    字段才回退到 ``$FILE_NAME``。

    Args:
        buf: 已应用 fixup 的缓冲区。
        off: 记录起始偏移。
        rec_size: 记录字节数。

    Returns:
        ``(parent_frn, size, mtime_code, name, flags)``；记录未使用、没有可用文件名
        （例如只有 DOS 8.3 别名）或属于 NTFS 元数据时返回 ``None``。
    """
    if buf[off : off + 4] != b"FILE":
        return None
    rec_flags = buf[off + _OFF_FLAGS] | (buf[off + _OFF_FLAGS + 1] << 8)
    if not rec_flags & _RECORD_IN_USE:
        return None
    used = min(struct.unpack_from("<I", buf, off + _OFF_BYTES_IN_USE)[0], rec_size)
    pos = buf[off + _OFF_ATTR_OFFSET] | (buf[off + _OFF_ATTR_OFFSET + 1] << 8)

    best_ns = -1
    fn: tuple[int, int, int, str] | None = None  # (parent, size, mtime, name)
    si_mtime = 0
    si_attrs = 0
    data_size = -1
    unpack_from = struct.unpack_from

    while pos + _ATTR_HEADER_LEN <= used:
        atype, alen = unpack_from("<II", buf, off + pos)
        if alen < _ATTR_MIN_LEN or atype == _ATTR_END:
            break
        attr_end = off + pos + alen
        if attr_end <= off + used:
            if not buf[off + pos + _ATTR_NON_RESIDENT]:
                voff = unpack_from("<H", buf, off + pos + 20)[0]
                base = off + pos + voff
                if atype == _ATTR_FILE_NAME and base + _FN_NAME <= attr_end:
                    ns = buf[base + _FN_NAMESPACE]
                    if ns != _NS_DOS and ns > best_ns:
                        nlen = buf[base + _FN_NAME_LEN]
                        name_end = base + _FN_NAME + nlen * 2
                        if nlen and name_end <= attr_end:
                            name = bytes(buf[base + _FN_NAME : name_end]).decode(
                                "utf-16-le", "replace"
                            )
                            best_ns = ns
                            fn = (
                                unpack_from("<Q", buf, base + _FN_PARENT)[0]
                                & 0x0000FFFFFFFFFFFF,
                                unpack_from("<Q", buf, base + _FN_SIZE)[0],
                                unpack_from("<Q", buf, base + _FN_MTIME)[0],
                                name,
                            )
                elif atype == _ATTR_STANDARD_INFO and base + _SI_ATTRS + 4 <= attr_end:
                    si_mtime = unpack_from("<Q", buf, base + _SI_MTIME)[0]
                    si_attrs = unpack_from("<I", buf, base + _SI_ATTRS)[0]
                elif (
                    atype == _ATTR_DATA
                    and not buf[off + pos + 9]
                    and data_size < 0
                ):
                    # 未命名的 $DATA（文件本体）：常驻取长度，非常驻取 RealSize
                    data_size = unpack_from("<I", buf, off + pos + 16)[0]
            elif (
                atype == _ATTR_DATA
                and not buf[off + pos + 9]
                and data_size < 0
                and off + pos + _NR_REAL_SIZE + 8 <= attr_end <= off + used
            ):
                data_size = unpack_from("<Q", buf, off + pos + _NR_REAL_SIZE)[0]
        pos += alen

    if fn is None:
        return None
    parent, fn_size, fn_mtime, name = fn
    if not name or name in {".", ".."}:
        return None
    size = data_size if data_size >= 0 else fn_size
    mtime = si_mtime or fn_mtime
    flags = 0
    if rec_flags & _RECORD_IS_DIR:
        flags |= FLAG_DIR
    if si_attrs & _ATTR_FILE_HIDDEN:
        flags |= FLAG_HIDDEN
    if si_attrs & _ATTR_FILE_SYSTEM:
        flags |= FLAG_SYSTEM
    return parent, size, filetime_to_code(mtime), name, flags


def scan_volume(
    root: str,
    *,
    progress: ProgressFn | None = None,
    cancel: Event | None = None,
) -> MftScan:
    """读取整个 ``$MFT``，产出「FRN + 父 FRN + 名字 + 属性」全集。

    Args:
        root: 卷根，如 ``"C:\\\\"``；必须是 NTFS 且当前进程有管理员权限。
        progress: 进度回调，按 ~50 万记录一次的频率调用。
        cancel: 置位即提前结束（返回已扫描到的部分，由调用方丢弃）。

    Returns:
        :class:`MftScan`：名字列表与四个并行数组，长度一致。

    Raises:
        PermissionError: 没有管理员权限或卷不可读。
        OSError: 卷被移除 / 读到设备末尾。
        ValueError: 卷不是 NTFS（``dissect`` 解析 ``$BOOT`` 失败）。
    """
    reader = open_raw_volume(root)
    try:
        fs = NTFS(reader)
        rec_size = fs._record_size
        cluster = fs.cluster_size
        mft = fs.mft.get(0)
        data_attr = mft.attributes[ATTRIBUTE_TYPE_CODE.DATA]
        runs = data_attr.dataruns()
        total_records = max(1, data_attr.size() // rec_size)
        result = MftScan()
        names = result.names
        frn_arr, par_arr, size_arr, mtime_arr, flags_arr = (
            result.frn,
            result.parent,
            result.size,
            result.mtime,
            result.flags,
        )

        if progress is not None:
            progress(
                "scan",
                0,
                total_records,
                f"读取 {root} 的 MFT（{total_records:,} 条记录）",
            )

        buf = bytearray()
        buf_pos = 0  # buf[0] 在「MFT 流」里的绝对字节偏移
        scanned = 0
        next_report = 0
        vcn = 0
        for lcn, clusters in runs:
            if cancel is not None and cancel.is_set():
                break
            run_bytes = clusters * cluster
            if lcn is None:
                # 稀疏段：整段是空洞，MFT 里不会出现，跳过并推进流位置
                vcn += clusters
                buf_pos += run_bytes
                continue
            stream = vcn * cluster
            offset = lcn * cluster
            left = run_bytes
            while left > 0:
                if cancel is not None and cancel.is_set():
                    break
                want = min(left, CHUNK_BYTES)
                reader.seek(offset)
                data = reader.read(want)
                if not data:
                    left = 0
                    break
                if not buf:
                    buf_pos = stream
                buf += data
                stream += len(data)
                offset += len(data)
                left -= len(data)
                # 只处理完整记录；不足一条的尾巴留到下一块（跨块记录的记录号
                # 由 buf_pos 推出，因此永远不需要「计数器」这种会漂移的东西）
                usable = len(buf) - len(buf) % rec_size
                pos = 0
                while pos < usable:
                    _apply_fixup(buf, pos, rec_size)
                    record_no = (buf_pos + pos) // rec_size
                    got = _parse_record(buf, pos, rec_size)
                    if got is not None:
                        parent, size, mtime_code, name, entry_flags = got
                        # 自身的记录号必须越过元数据区；父目录允许是根（记录 5），
                        # 其余父目录在元数据区内的（如 $Extend 的子项）一并跳过。
                        if record_no >= METADATA_MAX_FRN and not (
                            0 < parent < METADATA_MAX_FRN and parent != ROOT_FRN
                        ):
                            frn_arr.append(record_no)
                            par_arr.append(parent)
                            size_arr.append(size)
                            mtime_arr.append(mtime_code)
                            flags_arr.append(entry_flags)
                            names.append(name)
                    pos += rec_size
                del buf[:usable]
                buf_pos += usable
                scanned = (buf_pos) // rec_size
                if scanned >= next_report:
                    next_report = scanned + 500_000
                    if progress is not None:
                        progress(
                            "scan",
                            scanned,
                            total_records,
                            f"MFT 已解析 {scanned:,} / {total_records:,} 条",
                        )
            vcn += clusters
        scanned = max(scanned, buf_pos // rec_size)
        if progress is not None:
            progress(
                "scan", scanned, total_records, f"MFT 解析完成：{len(names):,} 个有效条目"
            )
        return result
    finally:
        reader.close()