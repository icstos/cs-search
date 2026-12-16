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
#: ``BaseFileRecordSegment``：非 0 表示本条是「扩展记录」（属性被 ``$ATTRIBUTE_LIST``
#: 挪到这条记录里存），它的名字属于基记录那条文件，不属于自己的记录号。
_OFF_BASE_FRN = 32
_RECORD_IN_USE = 0x0001
_RECORD_IS_DIR = 0x0002

# ---- 属性头
_ATTR_FILE_NAME = 0x30
_ATTR_END = 0xFFFFFFFF
_ATTR_MIN_LEN = 24
_ATTR_HEADER_LEN = 16
_ATTR_NON_RESIDENT = 8  # 属性头里 FormCode 的偏移

#: 属性类型：``$STANDARD_INFORMATION`` / ``$ATTRIBUTE_LIST`` / 未命名的 ``$DATA``
_ATTR_STANDARD_INFO = 0x10
_ATTR_ATTRIBUTE_LIST = 0x20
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
#: 名字命名空间：2 = DOS 8.3 别名（要跳过）；0 = POSIX、1 = Win32、3 = Win32+DOS 都保留。
#: 真机实测有不少多硬链接文件的名字全是 ns=0，按「只留 ns=1/3」筛会整条漏掉。
_NS_DOS = 2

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
) -> tuple[int, list[tuple[int, str]], int, int, int, bool] | None:
    """解析一条 FILE 记录，取出建树与展示需要的字段。

    为什么把「每条记录只取一个名字」改成「取出全部名字」（改前先读，这是本文件最重要
    的一条）：NTFS 的 ``$FILE_NAME`` 是**一条硬链接一个属性**，同一条记录可以有多个：
    真机上 57% 的记录带多个 ``$FILE_NAME``（WinSxS 的组件目录与 ``System32`` 互为硬链接，
    一个系统文件常常 3~4 个名字，各自挂在不同目录下）。只保留一个名字，等于让其它
    硬链接路径彻底搜不到 —— 实测 ``System32/CodeIntegrity/driversipolicy.p7b`` 就是这样
    消失的（它的记录同时挂着 WinSxS 的两个同名链接）。所以这里返回**名字列表**，
    每个名字单独成为索引里的一条条目（Everything 也是这个语义）。

    数据来源为什么不是 ``$FILE_NAME``：``$FILE_NAME`` 里的体积与时间只在「名字相关」
    的操作里才刷新，文件被追加写、被覆盖后它常常还是旧值 —— 真机上抽样对比
    ``os.stat`` 有 40%+ 不一致。权威位置是 ``$STANDARD_INFORMATION``（修改时间 /
    属性）与 ``$DATA`` 的 ``RealSize``（体积），取不到才回退到 ``$FILE_NAME``。

    Args:
        buf: 已应用 fixup 的缓冲区。
        off: 记录起始偏移。
        rec_size: 记录字节数。

    Returns:
        ``(base_frn, names, size, mtime_code, flags, has_attr_list)``：

        * ``base_frn``：非 0 表示这是**扩展记录**（属性列表延伸出去的记录），此时
          ``names`` 里的名字属于 ``base_frn`` 那条文件，不属于本条记录号；
        * ``names``：``[(父 FRN, 名字)]``，已剔除 DOS 8.3 别名；
        * ``size``：体积；扩展记录没有 ``$DATA`` 时为 ``-1``（由调用方用基记录补齐）；
        * ``has_attr_list``：本条记录带 ``$ATTRIBUTE_LIST``（说明可能还有扩展记录）。

        记录未使用、或一个可用名字都没有时返回 ``None``。
    """
    if buf[off : off + 4] != b"FILE":
        return None
    rec_flags = buf[off + _OFF_FLAGS] | (buf[off + _OFF_FLAGS + 1] << 8)
    if not rec_flags & _RECORD_IN_USE:
        return None
    used = min(struct.unpack_from("<I", buf, off + _OFF_BYTES_IN_USE)[0], rec_size)
    base_frn = struct.unpack_from("<Q", buf, off + _OFF_BASE_FRN)[0] & 0x0000FFFFFFFFFFFF
    pos = buf[off + _OFF_ATTR_OFFSET] | (buf[off + _OFF_ATTR_OFFSET + 1] << 8)

    names: list[tuple[int, str]] = []
    fn_size = -1
    fn_mtime = 0
    si_mtime = 0
    si_attrs = 0
    data_size = -1
    has_attr_list = False
    unpack_from = struct.unpack_from

    while pos + _ATTR_HEADER_LEN <= used:
        atype, alen = unpack_from("<II", buf, off + pos)
        if alen < _ATTR_MIN_LEN or atype == _ATTR_END:
            break
        attr_end = off + pos + alen
        if atype == _ATTR_ATTRIBUTE_LIST:
            has_attr_list = True
        elif attr_end <= off + used and not buf[off + pos + _ATTR_NON_RESIDENT]:
            voff = unpack_from("<H", buf, off + pos + 20)[0]
            base = off + pos + voff
            if atype == _ATTR_FILE_NAME and base + _FN_NAME <= attr_end:
                ns = buf[base + _FN_NAMESPACE]
                # 跳过 DOS 8.3 别名（ns=2）：它是长名字的短别名，不是独立目录项
                if ns != _NS_DOS:
                    nlen = buf[base + _FN_NAME_LEN]
                    name_end = base + _FN_NAME + nlen * 2
                    if nlen and name_end <= attr_end:
                        parent = (
                            unpack_from("<Q", buf, base + _FN_PARENT)[0]
                            & 0x0000FFFFFFFFFFFF
                        )
                        names.append(
                            (
                                parent,
                                bytes(buf[base + _FN_NAME : name_end]).decode(
                                    "utf-16-le", "replace"
                                ),
                            )
                        )
                        # 多名字记录里以第一个名字的体积/时间为回退基准
                        if fn_size < 0:
                            fn_size = unpack_from("<Q", buf, base + _FN_SIZE)[0]
                            fn_mtime = unpack_from("<Q", buf, base + _FN_MTIME)[0]
            elif atype == _ATTR_STANDARD_INFO and base + _SI_ATTRS + 4 <= attr_end:
                si_mtime = unpack_from("<Q", buf, base + _SI_MTIME)[0]
                si_attrs = unpack_from("<I", buf, base + _SI_ATTRS)[0]
            elif atype == _ATTR_DATA and not buf[off + pos + 9] and data_size < 0:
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

    if not names and not has_attr_list:
        return None
    flags = FLAG_DIR if rec_flags & _RECORD_IS_DIR else 0
    if si_attrs & _ATTR_FILE_HIDDEN:
        flags |= FLAG_HIDDEN
    if si_attrs & _ATTR_FILE_SYSTEM:
        flags |= FLAG_SYSTEM
    size = data_size if data_size >= 0 else fn_size
    mtime = si_mtime or fn_mtime
    return base_frn, names, size, filetime_to_code(mtime), flags, has_attr_list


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

        #: 带 $ATTRIBUTE_LIST 的基记录 → (体积, 时间码, 属性位)：扩展记录里的名字要用
        #: 基记录的权威元数据（扩展记录通常没有 $STANDARD_INFORMATION / $DATA）。
        #: 只存这 10% 的记录，避免为全部 120 万条留一份字典。
        base_meta: dict[int, tuple[int, int, int]] = {}
        #: 扩展记录里发现的名字，留到扫描完再补齐元数据（扩展记录号一般大于基记录）
        pending: list[tuple[int, list[tuple[int, str]]]] = []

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
                    pos += rec_size
                    if got is None:
                        continue
                    base_frn, record_names, size, mtime_code, entry_flags, attr_list = got
                    owner = record_no if base_frn == 0 else base_frn
                    # 自身的记录号必须越过元数据区；父目录允许是根（记录 5），
                    # 其余父目录在元数据区内的（如 $Extend 的子项）一并跳过。
                    if owner < METADATA_MAX_FRN:
                        continue
                    if base_frn != 0:
                        # 扩展记录：名字属于基记录那条文件，元数据优先用基记录的，
                        # 基记录缺哪项（例如它自己没有 $STANDARD_INFORMATION）就用
                        # 扩展记录里 $FILE_NAME 的备份值。
                        pending.append(
                            (base_frn, record_names, size, mtime_code, entry_flags)
                        )
                        continue
                    if attr_list:
                        base_meta[record_no] = (size, mtime_code, entry_flags)
                    for parent, name in record_names:
                        if not name or name in {".", ".."}:
                            continue
                        if 0 < parent < METADATA_MAX_FRN and parent != ROOT_FRN:
                            continue
                        frn_arr.append(record_no)
                        par_arr.append(parent)
                        size_arr.append(size)
                        mtime_arr.append(mtime_code)
                        flags_arr.append(entry_flags)
                        names.append(name)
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

        for base_frn, record_names, ext_size, ext_mtime, ext_flags in pending:
            meta = base_meta.get(base_frn)
            if meta is None:
                # 基记录没带 $ATTRIBUTE_LIST（异常）或没扫到：名字仍然是真的，
                # 用扩展记录自己的值兜底，避免整条文件又消失。
                size, mtime_code, entry_flags = ext_size, ext_mtime, ext_flags
            else:
                size, mtime_code, entry_flags = meta
                if size < 0:
                    size = ext_size
                if not mtime_code:
                    mtime_code = ext_mtime
                if not entry_flags:
                    entry_flags = ext_flags
            for parent, name in record_names:
                if not name or name in {".", ".."}:
                    continue
                if 0 < parent < METADATA_MAX_FRN and parent != ROOT_FRN:
                    continue
                frn_arr.append(base_frn)
                par_arr.append(parent)
                size_arr.append(size)
                mtime_arr.append(mtime_code)
                flags_arr.append(entry_flags)
                names.append(name)

        scanned = max(scanned, buf_pos // rec_size)
        if progress is not None:
            progress(
                "scan", scanned, total_records, f"MFT 解析完成：{len(names):,} 个有效条目"
            )
        return result
    finally:
        reader.close()