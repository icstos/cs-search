"""内存索引：名称序数组 + 二分前缀/精确 + 子串扫描 + FRN 路径实时拼接。

数据结构为什么长这样（改前先读，所有取舍都为了「毫秒级 + 增量友好」）：

* **槽位（slot）** 是追加式物理编号：FRN / 父 FRN / 体积 / 时间 / 属性 / 名字都按槽位
  存，新条目只追加、从不搬家；删除只把槽位标死（``_dead``）。这样 USN 增量永远是
  O(log n) 定位 + O(1) 写入，不需要搬动 28MB 的名字区，也不存在「删一个要改后面
  一百万个偏移」的坑。
* **名称序** 单独一个 ``_order`` 数组（槽位号，按 casefold 后的名字排序）：前缀/精确
  搜索直接在它上面 ``bisect``；翻页按名称序就是顺序取。
* **完全不存在完整路径**：路径由「父 FRN → ``_dirs``（目录 FRN → 槽位）」逐级上溯
  实时拼出来，只对真正要显示的那一页（200 条）计算，1.2M 条目也不会为路径花一个字节。

并发：后台增量线程与查询线程共享同一份数据，所有读写都在 ``_lock`` 下进行
（查询是纯内存操作，持锁时间 1~20ms 量级）。
"""

from __future__ import annotations

import bisect
import datetime as dt
import re
import threading
from array import array
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from itertools import accumulate, islice, repeat
from typing import Any

from csearch.infra.mftidx import binfmt
from csearch.infra.mftidx.codec import MINUTE_BITS
from csearch.infra.mftidx.mft import FLAG_DIR, ROOT_FRN, MftScan
from csearch.models.constants import CATEGORY_EXTS
from csearch.models.entities import QuerySpec

#: 分类位：7 个扩展名分类各占一位（1..0x40），文件夹占最高位（0x80）。
#: 必须压在一个字节里 —— 每条目只存 1 字节分类位图，分类过滤才是 O(1)。
CATEGORY_BITS: dict[str, int] = {
    name: 1 << i for i, name in enumerate(k for k in CATEGORY_EXTS if k != "folder")
}
#: 子串命中 → 槽位号时二分搜索的窗口提示（从上一处命中往后看这么多槽位）：
#: 密集命中（同名区里相邻命中只隔几槽）只需要 log2(4) 次比较，而不是 log2(全库)。
_SLOT_HINT = 4
#: 整块折叠名时找「含非 ASCII 字节的名字」：先按 64KB 分块 isascii（C 层极快），
#: 只对非 ASCII 块跑正则定位字节偏移（全量正则扫 28MB 要 100ms，分块只要 ~11ms）
_NON_ASCII = re.compile(rb"[\x80-\xff]")
_FOLD_SCAN_CHUNK = 1 << 16
CAT_FOLDER = 0x80
CAT_ALL = 0xFF

#: 小写扩展名（bytes）→ 分类位图。加载 120 万条目时每条都算一次分类，用字典查比
#: 「解码 + casefold + 遍历扩展名集合」快一个量级。
_EXT_BITS: dict[bytes, int] = {}
for _cat, _exts in CATEGORY_EXTS.items():
    _bit = CATEGORY_BITS.get(_cat, 0)
    for _ext in _exts:
        _raw = _ext.encode("utf-8")
        _EXT_BITS[_raw] = _EXT_BITS.get(_raw, 0) | _bit

#: 非名称列（大小 / 时间 / 路径）排序时「直接排序命中集」与「扫全序打表」的切换阈值。
#: 这两列的键是定宽整数或数组下标，排序本身便宜；超过阈值才改用打表（1.2M 条目实测：
#: 5.5 万命中，排序 11ms、打表 42ms）。名称序的切换阈值按库大小比例动态取，见
#: ``_in_name_order``。
_SORT_HITS_LIMIT = 200_000

#: 大小过滤区间（字节）
_SIZE_RANGES: dict[str, tuple[int, int | None]] = {
    "lt1mb": (0, 1 << 20),
    "1mb-100mb": (1 << 20, 100 << 20),
    "100mb-1gb": (100 << 20, 1 << 30),
    "gt1gb": (1 << 30, None),
}

ProgressFn = Callable[[str, int, int | None, str], None]


@dataclass(frozen=True)
class Token:
    """一个查询片段（空格分隔后的最小单位）。

    ``kind``：
    - ``sub``    —— 子串匹配（默认）
    - ``prefix`` —— 前缀匹配（``abc*``）
    - ``exact``  —— 精确匹配（``"abc.pdf"`` 带引号）
    """

    kind: str
    text: str
    folded: bytes


@dataclass(frozen=True)
class VolumeRow:
    """一条命中结果的原始字段（格式化交给引擎层，索引不掺展示逻辑）。"""

    name: str
    dir: str
    size: int
    mtime_code: int
    is_dir: bool
    ext: str


@dataclass(frozen=True)
class EntryRef:
    """按槽位 / FRN 取出的完整条目（路径由 FRN 父子链实时拼出，不存盘）。

    内容索引（倒排）只存 FRN；搜索命中后靠它回文件名索引取展示用的路径 / 大小 / 时间。
    """

    frn: int
    parent: int
    name: str
    dir: str
    full_path: str
    size: int
    mtime_code: int
    is_dir: bool


def parse_tokens(keyword: str) -> list[Token]:
    """把搜索框文本拆成查询片段。

    语义（与 Everything 的习惯一致）：空格分隔 = AND；``abc*`` = 前缀；双引号 =
    精确（**引号内的空格不切分**，所以带空格的文件名也能精确搜）；其余一律子串。

    Args:
        keyword: 用户输入。

    Returns:
        :class:`Token` 列表；空输入返回空列表。
    """
    parts: list[str] = []
    buf: list[str] = []
    in_quote = False
    for ch in keyword:
        if ch == '"':
            in_quote = not in_quote
            buf.append(ch)
        elif ch.isspace() and not in_quote:
            if buf:
                parts.append("".join(buf))
                buf.clear()
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf))

    tokens: list[Token] = []
    for raw in parts:
        kind = "sub"
        text = raw
        if len(raw) >= 2 and raw.startswith('"') and raw.endswith('"'):
            kind, text = "exact", raw[1:-1]
        elif raw.endswith("*"):
            kind, text = "prefix", raw.rstrip("*")
        if not text:
            continue
        tokens.append(
            Token(kind, text, text.casefold().encode("utf-8", "replace"))
        )
    return tokens


def fold_name(raw: bytes) -> bytes:
    """把名字折叠成「大小写不敏感」的字节串（排序键 / 二分 / 子串扫描共用）。

    纯 ASCII 名字（Windows 上绝大多数）直接用 ``bytes.lower()``（C 层实现），
    只有含非 ASCII 字符时才走 ``str.casefold()``。1.2M 条目实测：全走 str 路径
    要 1.2s，加这条快路后 0.5s。

    Args:
        raw: UTF-8 名字原始字节。

    Returns:
        折叠后的 UTF-8 字节串（长度可能与原始不同，如 ``ß`` → ``ss``）。
    """
    if raw.isascii():
        return raw.lower()
    return raw.decode("utf-8", "replace").casefold().encode("utf-8", "replace")


def _ext_of(name: str) -> str:
    """取文件名的小写扩展名（含点）；没有扩展名返回空串。"""
    dot = name.rfind(".")
    if dot <= 0:
        return ""
    return name[dot:].casefold()


def _starts(items: list[bytes]) -> array:
    """各条目的起始偏移（前缀和，不含末尾）：按槽位 O(1) 切片的依据。"""
    return array("I", islice(accumulate(map(len, items), initial=0), len(items)))


def _fold_columns(
    name: bytearray, name_off: array, name_len: array
) -> tuple[bytearray, array, array]:
    """由名字区段整块生成折叠名列（fold / fold_off / fold_len）。

    为什么这样做（改前先读）：ASCII 名字的折叠就是小写化（``bytes.lower`` 在 C 层
    整块跑 28MB 仅 18ms）——旧写法逐名字 ``isascii + lower`` 调 60 万次要 ~350ms。
    所以先整块 lower、偏移/长度直接拷贝，再只对「含 ≥0x80 字节的名字」逐个 casefold
    修正（用 ``isascii`` 按 64KB 分块扫，非 ASCII 名字按折叠序聚集，只需正则扫少数块；
    真机 60 万条里仅几百个）。只有遇到「casefold 后字节数变化」的极少数名字
    （如连字 ﬁ → fi）才退回逐条重建。

    Args:
        name: 原始名字区段（按槽位追加的 UTF-8 字节）。
        name_off: 名字起始偏移（每槽位一项）。
        name_len: 名字长度（每槽位一项）。

    Returns:
        ``(fold, fold_off, fold_len)``：与槽位一一对应的折叠名区段与索引。
    """
    fold = name.lower()
    fold_off = array("I", name_off)
    fold_len = array("H", name_len)
    if name.isascii():
        return fold, fold_off, fold_len

    bisect_right = bisect.bisect_right
    total_len = len(name)
    slots: dict[int, None] = {}
    last_slot = -1
    last_end = 0
    for start in range(0, total_len, _FOLD_SCAN_CHUNK):
        end = min(start + _FOLD_SCAN_CHUNK, total_len)
        if name[start:end].isascii():
            continue
        for match in _NON_ASCII.finditer(name, start, end):
            pos = match.start()
            if pos < last_end:
                continue  # 同一个名字里的下一个非 ASCII 字节：已经登记过
            last_slot = bisect_right(name_off, pos) - 1
            last_end = name_off[last_slot] + name_len[last_slot]
            slots[last_slot] = None
    for slot in slots:
        start = name_off[slot]
        end = start + name_len[slot]
        folded = fold_name(name[start:end])
        if len(folded) != name_len[slot]:
            break
        fold[start:end] = folded
    else:
        return fold, fold_off, fold_len
    # 慢路（极罕见：某个非 ASCII 名字 casefold 后字节数变了）：逐条重建整列
    fold = bytearray()
    fold_off = array("I")
    fold_len = array("H")
    foff_append = fold_off.append
    flen_append = fold_len.append
    fold_extend = fold.extend
    for slot in range(len(name_len)):
        start = name_off[slot]
        folded = fold_name(name[start : start + name_len[slot]])
        foff_append(len(fold))
        flen_append(len(folded))
        fold_extend(folded)
    return fold, fold_off, fold_len


class _Names:
    """按名称序随机访问名字的只读视图，供 ``bisect`` 使用。

    实现 ``__len__`` / ``__getitem__`` 即可被标准库 ``bisect`` 直接二分；
    ``__getitem__`` 返回 **casefold 后的字节串**，与写入时的排序键一致。
    """

    __slots__ = ("_fold", "_len", "_off", "_order")

    def __init__(self, fold: bytearray, off: array, length: array, order: array) -> None:
        self._fold = fold
        self._off = off
        self._len = length
        self._order = order

    def __len__(self) -> int:
        return len(self._order)

    def __getitem__(self, i: int) -> bytes:
        slot = self._order[i]
        start = self._off[slot]
        return bytes(self._fold[start : start + self._len[slot]])


class _OrderedNames:
    """按名称序惰性读取名字的只读视图（落盘时用，不物化百万个 bytes 对象）。

    旧实现 ``to_payload`` 会先造一个 120 万条的 ``list[bytes]``（约 120MB 峰值），
    只为把它交给 ``encode_names`` 逐条编码；这里只快照一次名字区与索引数组，
    ``encode_names`` 逐下标读取时再切出单个名字，内存峰值降为一份连续缓冲区。
    """

    __slots__ = ("_buf", "_off", "_len", "_order")

    def __init__(
        self, buf: bytearray, off: array, length: array, order: array
    ) -> None:
        self._buf = buf
        self._off = off
        self._len = length
        self._order = order

    def __len__(self) -> int:
        return len(self._order)

    def __getitem__(self, index: int) -> bytes:
        slot = self._order[index]
        start = self._off[slot]
        return bytes(self._buf[start : start + self._len[slot]])


class VolumeIndex:
    """单个卷的内存索引：构建 / 加载 / 查询 / 增删改 / 落盘。"""

    def __init__(self, root: str) -> None:
        """初始化空索引。

        Args:
            root: 卷根（``"C:\\\\"``），用于拼接路径前缀。
        """
        self.root = root
        self.serial = 0
        self.journal_id = 0
        self.next_usn = 0
        self._lock = threading.RLock()
        # ---- 槽位数组（追加式）
        self._frn = array("I")
        self._parent = array("I")
        self._size = array("I")
        self._size_ext: dict[int, int] = {}
        self._mtime = array("I")
        self._flags = bytearray()
        #: 分类位图列：**懒构建**（``None`` = 尚未构建）。加载 60 万条目时逐条 rfind
        #: 要 ~110ms，而多数查询根本不用分类过滤 —— 第一次真用到时再算。
        self._cat: bytearray | None = bytearray()
        self._dead = bytearray()
        self._name = bytearray()
        self._name_off = array("I")
        self._name_len = array("H")
        self._fold = bytearray()
        self._fold_off = array("I")
        self._fold_len = array("H")
        # ---- 名称序 + 目录树
        self._order = array("I")
        #: 目录 FRN → 槽位（唯一的目录表：父 FRN 在 ``_parent[slot]``、名字在
        #: ``_name`` 区段里，不另存一份字符串 —— 真机 15 万目录省下 ~15MB 与 60ms 解码）
        self._dirs: dict[int, int] = {}
        self._paths: dict[int, str] = {}
        self._perm: dict[tuple[str, bool], array] = {}
        self._dead_count = 0
        #: 一个 FRN 对应多个名字（硬链接）时的槽位列表：体积/时间属于「记录」，
        #: 组内任何一条被刷新，整组都要跟着变。只给真正多名字的 FRN 建列表
        #: （真机约 3%），否则 120 万条目各建一个列表会白吃 100MB。
        #: 懒构建：首次 ``touch`` 才统计（加载 / 全量构建不在关键路径上白花 ~1s
        #: 与一份百万级 Counter 的内存峰值；只读场景永远不会构建）。
        self._multi_frn: dict[int, list[int]] | None = None
        #: 内容版本号：任何增删改 +1，用于失效「命中集缓存」与排序缓存
        self._version = 0
        self._match_cache: dict[tuple, array | None] = {}
        #: (命中集 id, 列, 方向, 版本) → 命中集的全序数组（翻页 / 滚动复用）
        self._page_cache: dict[tuple, array] = {}
        # ---- 搜索排除的文件夹（查询期过滤，索引内容不变）
        #: 上次展开用的排除配置（tuple 可直接比较）
        self._exclude_cfg: tuple[str, ...] = ()
        #: 上次展开时的目录树版本（见 ``_dirs_version``）
        self._exclude_tree_version = -1
        #: 上次路径限定展开结果（搜索通常连续沿用同一个路径，只保留最近一次）
        self._path_cfg = ""
        self._path_tree_version = -1
        self._path_dirs: set[int] = set()
        #: 被排除的目录 FRN 集合：排除目录自身 + 它的全部后代目录。命中集过滤时
        #: 只看「条目的父目录在不在这里」→ O(1) 判定，不必逐条拼路径。
        self._excluded_dirs: set[int] = set()
        #: 目录树版本：目录增 / 删（含改名）才 +1。**文件写盘触发的 touch 不 +1**——
        #: 排除集合按它缓存，若跟着 _version 走，系统一忙每次查询都要重算 45ms 的
        #: 子树展开，搜索耗时就会从 1ms 跳到 50ms。
        self._dirs_version = 0
        # ---- 内容搜索支持（以下均为懒构建 / 缓存的衍生结构，不属于落盘格式）
        #: FRN 升序数组 + 对应的槽位数组：把内容索引的文档 ID（FRN）映射回槽位。
        #: 首次被内容搜索用到时才构建（1.2M 条约 0.6s），之后由 USN 增量就地维护。
        self._frn_sorted: array | None = None
        self._frn_slots: array | None = None
        #: 内容文件夹 → 子树目录 FRN 集合（与排除列表同样的「配置 + 目录树版本」缓存）
        self._subtree_cfg: tuple[str, ...] = ()
        self._subtree_version = -1
        self._subtree_cache: set[int] = set()

    # ================================================================== 只读属性
    @property
    def count(self) -> int:
        """当前可见条目数（不含已删除但尚未压缩的槽位）。"""
        return len(self._order)

    @property
    def needs_compaction(self) -> bool:
        """是否需要重建（残留槽位过多会拖慢内存与扫描）。

        用 ``_dead_count`` 而不是「总槽位 - 可见条目」：落盘只清 ``_dead_count``
        （内容重写为压缩后的新文件），内存中的槽位数组不会搬家 —— 拿总槽位算
        的话写完仍为 True，增量循环会把索引每拍重写一次。
        """
        return self._dead_count > 4096 and self._dead_count > len(self._order) * 0.1

    # ================================================================== 构建
    @classmethod
    def from_scan(
        cls,
        root: str,
        scan: MftScan,
        *,
        serial: int,
        journal_id: int,
        next_usn: int,
        progress: ProgressFn | None = None,
    ) -> VolumeIndex:
        """用一次 MFT 扫描结果构建索引（按 casefold 名字排序）。

        Args:
            root: 卷根。
            scan: :meth:`mft.scan_volume` 的产物。
            serial: 卷序列号（用于校验索引文件与卷是否匹配）。
            journal_id: USN 日志 id。
            next_usn: 扫描时刻的 USN 游标（之后从这里增量）。
            progress: 进度回调。

        Returns:
            构建好的索引（槽位编号即名称序）。

        Raises:
            ValueError: 扫描结果内部长度不一致。
        """
        index = cls(root)
        index.serial = serial
        index.journal_id = journal_id
        index.next_usn = next_usn
        total = len(scan)
        if not (len(scan.frn) == len(scan.parent) == len(scan.size) == total):
            raise ValueError("MFT 扫描结果长度不一致")

        if progress is not None:
            progress("sort", 0, total, f"按文件名排序 {total:,} 条")
        # 名字只编码一次、只折叠一次：排序键与入库共用（旧实现先折一次、写入时再编码
        # 再折叠一次，等于把最贵的两步各白做一遍）。
        raw_names = [name.encode("utf-8", "replace") for name in scan.names]
        folds_all = list(map(fold_name, raw_names))
        order = sorted(range(total), key=folds_all.__getitem__)

        # 去重：同一「父目录 + 折叠名字」只能有一条（MFT 里理论上不会重复，但多硬链接
        # 的名字可能被基记录与扩展记录各报一次）。排序后同折叠名的项必然相邻；绝大多数
        # 名字组只有 1 条，所以只在组内真出现第 2 条时才建 set（200k 条省 ~25ms）。
        par = scan.parent
        unique: array = array("I")
        add_unique = unique.append
        group_fold: bytes | None = None
        first_parent = -1
        seen_parents: set[int] | None = None
        for src in order:
            folded = folds_all[src]
            parent = par[src]
            if folded != group_fold:
                group_fold = folded
                first_parent = parent
                seen_parents = None
                add_unique(src)
                continue
            if seen_parents is None:
                if parent == first_parent:
                    continue  # 同组同父：重复项，跳过
                seen_parents = {first_parent, parent}
                add_unique(src)
                continue
            if parent in seen_parents:
                continue
            seen_parents.add(parent)
            add_unique(src)
        total = len(unique)

        if progress is not None:
            progress("write", 0, total, f"写入条目 0 / {total:,}")
        size_scan = scan.size
        size_ext: dict[int, int] = {}
        if size_scan and max(size_scan) >= binfmt.SIZE_MAX:
            # 存在 >4GiB 的条目：逐条压到 u32，真值进溢出表
            sizes = array("I")
            append = sizes.append
            for pos, src in enumerate(unique):
                value = size_scan[src]
                if value >= binfmt.SIZE_MAX:
                    append(binfmt.SIZE_MAX)
                    size_ext[pos] = value
                else:
                    append(value)
        else:
            sizes = array("I", map(size_scan.__getitem__, unique))
        index._install_columns(
            frn=array("I", map(scan.frn.__getitem__, unique)),
            parent=array("I", map(par.__getitem__, unique)),
            size=sizes,
            mtime=array("I", map(scan.mtime.__getitem__, unique)),
            flags=bytearray(map(scan.flags.__getitem__, unique)),
            names=[raw_names[src] for src in unique],
            folds=[folds_all[src] for src in unique],
            size_ext=size_ext,
        )
        index._build_dirs()
        if progress is not None:
            progress("write", total, total, f"索引就绪：{total:,} 条")
        return index

    @classmethod
    def from_payload(
        cls, root: str, payload: binfmt.IndexPayload, *, progress: ProgressFn | None = None
    ) -> VolumeIndex:
        """从读盘的二进制区段还原索引（名字按块流式解码）。

        Args:
            root: 卷根。
            payload: :func:`binfmt.load` 的结果。
            progress: 进度回调。

        Returns:
            还原好的索引。

        Raises:
            ValueError: 名字区段损坏（解码越界）或列长度不一致。
        """
        index = cls(root)
        index.serial = payload.serial
        index.journal_id = payload.journal_id
        index.next_usn = payload.next_usn
        index._install_payload(payload, progress)
        index._build_dirs()
        if progress is not None:
            progress(
                "load", payload.entry_count, payload.entry_count,
                f"索引加载完成：{payload.entry_count:,} 条",
            )
        return index

    def _install_payload(
        self, payload: binfmt.IndexPayload, progress: ProgressFn | None
    ) -> None:
        """从 ``payload`` 流式还原各列（改前先读：峰值内存的关键）。

        旧实现先把 120 万条名字解成 ``list[bytes]``、再折叠成第二个 ``list[bytes]``，
        两个列表各约 60MB，加上拼接后的连续区就是加载峰值的大头。这里边解码边
        写入连续 ``bytearray`` 与偏移数组，定宽数组直接接管刚读盘的 payload 列
        （省去 5 份整列拷贝）。
        """
        total = payload.entry_count
        self._frn = payload.frn
        self._parent = payload.parent
        self._size = payload.size
        self._size_ext = dict(payload.size_ext) if payload.size_ext else {}
        self._mtime = payload.mtime
        self._flags = payload.flags
        if not (
            len(self._frn) == len(self._parent) == len(self._size)
            == len(self._mtime) == len(self._flags) == total
        ):
            raise ValueError("索引列长度不一致")

        name = bytearray()
        name_off = array("I")
        name_len = array("H")
        step = 100_000
        off_append = name_off.append
        len_append = name_len.append
        name_extend = name.extend
        for pos, raw in enumerate(binfmt.iter_names(payload)):
            off_append(len(name))
            len_append(len(raw))
            name_extend(raw)
            if progress is not None and pos and pos % step == 0:
                progress("load", pos, total, f"加载索引 {pos:,} / {total:,} 条")
        if len(name_len) != total:
            raise ValueError(f"名字区段条目数 {len(name_len)} 与头部 {total} 不符")
        # 名字区就位后再整块折叠（不再逐名字 lower）：60 万条 680ms → ~380ms
        fold, fold_off, fold_len = _fold_columns(name, name_off, name_len)
        self._name = name
        self._name_off = name_off
        self._name_len = name_len
        self._fold = fold
        self._fold_off = fold_off
        self._fold_len = fold_len
        self._cat = None  # 懒构建：首次分类过滤时再算
        self._dead = bytearray(total)
        self._order = array("I", range(total))
        self._dead_count = 0
        self._multi_frn = None

    def _category_column(self) -> bytearray:
        """分类位图列（懒构建：目录记 ``CAT_FOLDER``，文件查扩展名表）。

        依赖折叠后的名字（已小写）：不必再为每条名字调一次 ``lower()``。
        """
        cat = self._cat
        if cat is not None:
            return cat
        flags = self._flags
        fold = self._fold
        off = self._fold_off
        length = self._fold_len
        ext_bits = _EXT_BITS
        cat = bytearray(len(flags))
        for slot in range(len(flags)):
            if flags[slot] & FLAG_DIR:
                cat[slot] = CAT_FOLDER
                continue
            end = off[slot] + length[slot]
            dot = fold.rfind(b".", off[slot], end)
            if dot > off[slot]:
                cat[slot] = ext_bits.get(bytes(fold[dot:end]), 0)
        self._cat = cat
        return cat

    def _install_columns(
        self,
        *,
        frn: array,
        parent: array,
        size: array,
        mtime: array,
        flags: bytearray,
        names: list[bytes],
        folds: list[bytes] | None = None,
        size_ext: dict[int, int] | None = None,
    ) -> None:
        """按列一次性装入全部槽位（构建 / 读盘共用的唯一入口，改前先读）。

        为什么不逐条走 ``_append_slot``：120 万条逐条方法调用 + 逐个 ``append`` 是
        加载耗时的绝对大头（实测 60 万条 1.7s 里约 1.2s 是解释器调用开销）。这里
        按列搬运：定宽数组用 ``array(map(...))`` 一次生成，名字与折叠名各自
        ``b"".join`` 一次、偏移用前缀和，分类位图单独一趟。

        Args:
            frn: 槽位 → FRN。
            parent: 槽位 → 父目录 FRN。
            size: 槽位 → 已压缩体积（``binfmt.SIZE_MAX`` 表示真值在 ``size_ext``）。
            mtime: 槽位 → 27 位日期码。
            flags: 槽位 → 属性位。
            names: 槽位 → 原始名字（UTF-8 字节，**已按 casefold 升序**）。
            folds: 槽位 → casefold 名字；``None`` 时现算。
            size_ext: ``{槽位: 真实体积}``（仅 >4GiB 的条目）。

        Raises:
            ValueError: 各列长度不一致（索引数据损坏）。
        """
        count = len(names)
        if not (
            len(frn) == len(parent) == len(size) == len(mtime) == len(flags) == count
        ):
            raise ValueError("索引列长度不一致")
        if folds is None:
            folds = list(map(fold_name, names))
        self._frn = frn
        self._parent = parent
        self._size = size
        self._size_ext = dict(size_ext) if size_ext else {}
        self._mtime = mtime
        self._flags = flags
        self._name = bytearray(b"".join(names))
        self._name_len = array("H", map(len, names))
        self._name_off = _starts(names)
        self._fold = bytearray(b"".join(folds))
        self._fold_len = array("H", map(len, folds))
        self._fold_off = _starts(folds)
        self._cat = None  # 懒构建：首次分类过滤时再算
        self._dead = bytearray(count)
        self._order = array("I", range(count))
        self._dead_count = 0
        self._multi_frn = None

    def _append_slot(
        self,
        *,
        frn: int,
        parent: int,
        size: int,
        mtime_code: int,
        flags: int,
        name_bytes: bytes,
        fold_bytes: bytes,
        size_u32: int | None = None,
    ) -> int:
        """追加一个槽位（内部使用，不做排序）。

        Args:
            frn: 文件引用号（记录号）。
            parent: 父目录 FRN。
            size: 体积（字节）。
            mtime_code: 27 位日期码。
            flags: 属性位（bit0 = 目录）。
            name_bytes: 原始名字（UTF-8）。
            fold_bytes: casefold 后的名字（UTF-8），排序键。
            size_u32: 已压缩好的体积（读盘时直接给，避免重复计算）。

        Returns:
            新槽位号。
        """
        slot = len(self._frn)
        self._frn.append(frn & 0xFFFFFFFF)
        self._parent.append(parent & 0xFFFFFFFF)
        if size_u32 is None:
            if size >= binfmt.SIZE_MAX:
                self._size.append(binfmt.SIZE_MAX)
                self._size_ext[slot] = size
            else:
                self._size.append(size)
        else:
            self._size.append(size_u32)
            if size_u32 == binfmt.SIZE_MAX:
                self._size_ext[slot] = size
        self._mtime.append(mtime_code & 0xFFFFFFFF)
        self._flags.append(flags)
        if self._cat is not None:
            self._cat.append(self._category_bits(name_bytes, flags))
        self._dead.append(0)
        self._name_off.append(len(self._name))
        self._name_len.append(len(name_bytes))
        self._name += name_bytes
        self._fold_off.append(len(self._fold))
        self._fold_len.append(len(fold_bytes))
        self._fold += fold_bytes
        return slot

    @staticmethod
    def _category_bits(name_bytes: bytes, flags: int) -> int:
        """计算条目的分类位图（供分类过滤 O(1) 判定）。"""
        if flags & FLAG_DIR:
            return CAT_FOLDER
        dot = name_bytes.rfind(b".")
        if dot <= 0:
            return 0
        return _EXT_BITS.get(name_bytes[dot:].lower(), 0)

    def _build_dirs(self) -> None:
        """建立「目录 FRN → 槽位」映射（路径拼接的唯一依据）。

        只记槽位号：目录的父 FRN 与名字直接从槽位列读（不再逐条解码名字）。
        """
        flags = self._flags
        frn = self._frn
        dead = self._dead
        self._dirs = {
            frn[slot]: slot
            for slot in range(len(flags))
            if flags[slot] & FLAG_DIR and not dead[slot]
        }
        self._paths.clear()
        self._dirs_version += 1

    def _ensure_multi_frn(self) -> dict[int, list[int]]:
        """懒建立「一个 FRN 多个槽位」的映射（硬链接分组）。

        做法：``Counter`` 一次数出重复 FRN（C 层计数），只给重复的 FRN 建槽位列表，
        再一遍扫槽位归组（跳过已删除槽位）。既不用给每条记录留一个列表，又让
        :meth:`touch` 能整组刷新体积与时间。

        Returns:
            ``{FRN: [槽位, ...]}``（只含确实有多个活槽位的 FRN）。
        """
        multi = self._multi_frn
        if multi is not None:
            return multi
        frn_arr = self._frn
        duplicates = {frn for frn, count in Counter(frn_arr).items() if count > 1}
        multi = {}
        if duplicates:
            dead = self._dead
            for slot, value in enumerate(frn_arr):
                if value in duplicates and not dead[slot]:
                    multi.setdefault(value, []).append(slot)
        self._multi_frn = multi
        return multi

    # ================================================================== 落盘
    def to_payload(self) -> tuple[binfmt.IndexPayload, Sequence[bytes]]:
        """把当前状态压成待写盘的区段（已删除槽位在这里被剔除）。

        Returns:
            ``(payload, names)``：``names`` 是按名称序排列的原始名字惰性视图
            （快照名字区与索引数组，不物化百万个 bytes 对象）。
        """
        with self._lock:
            order = self._order
            # 按列 gather（``map(数组.__getitem__, order)`` 在 C 层转一圈，比 Python 循环
            # 逐个 append 快一个量级）。名字区做一次连续快照（C 层 memcpy），供锁外编码。
            payload = binfmt.IndexPayload(
                serial=self.serial,
                journal_id=self.journal_id,
                next_usn=self.next_usn,
                entry_count=len(order),
                frn=array("I", map(self._frn.__getitem__, order)),
                parent=array("I", map(self._parent.__getitem__, order)),
                size=array("I", map(self._size.__getitem__, order)),
                mtime=array("I", map(self._mtime.__getitem__, order)),
                flags=bytearray(map(self._flags.__getitem__, order)),
            )
            size_ext = self._size_ext
            if size_ext:
                payload.size_ext = {
                    pos: size_ext[slot]
                    for pos, slot in enumerate(order)
                    if slot in size_ext
                }
            names = _OrderedNames(
                bytearray(self._name),
                array("I", self._name_off),
                array("H", self._name_len),
                array("I", order),
            )
            return payload, names

    def save(self, path: str) -> int:
        """把索引写成二进制文件。

        Args:
            path: 目标路径。

        Returns:
            写入字节数。

        Raises:
            OSError: 目录不可写 / 磁盘满。
        """
        payload, names = self.to_payload()
        written = binfmt.save(path, payload, names)
        with self._lock:
            self._dead_count = 0
        return written

    # ================================================================== 查询
    def match(self, spec: QuerySpec, now_seconds: float) -> array | None:
        """按查询条件筛出命中槽位（**按名称序升序**）。

        Args:
            spec: 查询条件（关键词 / 分类 / 时间 / 大小 / 正则 / 排除文件夹）。
            now_seconds: 当前时间戳（时间过滤「今天 / 本周 / 本月 / 本年」的基准）。

        Returns:
            命中槽位数组；``None`` 表示「全部条目都命中」（避免物化 120 万项）。
            ``spec.exclude`` 非空时不会再返回 ``None``（排除后至少得是数组）。
        """
        with self._lock:
            key = (
                spec.keyword,
                spec.category,
                spec.time_range,
                spec.size_range,
                spec.regex,
                spec.exclude,
                spec.path,
                self._version,
            )
            if key in self._match_cache:
                return self._match_cache[key]
            if spec.regex:
                hits = self._regex_hits(spec.keyword)
            else:
                tokens = parse_tokens(spec.keyword)
                hits = self._token_hits(tokens) if tokens else None
            result = self._apply_filters(hits, spec, now_seconds)
            if spec.exclude:
                result = self._apply_excludes(result, spec.exclude)
            if spec.path:
                result = self._apply_path_scope(result, spec.path)
            # 只留最近一次：翻页 / 重绘会连续问同一个 spec，命中集不必重算
            self._match_cache.clear()
            self._match_cache[key] = result
            return result

    def _name_slice(self, slot: int) -> bytes:
        start = self._fold_off[slot]
        return bytes(self._fold[start : start + self._fold_len[slot]])

    def _token_hits(self, tokens: list[Token]) -> array:
        """多片段 AND：先取最窄的一个，再逐个过滤。"""
        ranked = sorted(
            tokens, key=lambda t: (t.kind == "sub", -len(t.folded))
        )
        first = ranked[0]
        if first.kind == "prefix":
            hits = self._hits_prefix(first.folded)
        elif first.kind == "exact":
            hits = self._hits_exact(first.folded)
        else:
            hits = self._hits_substring(first.folded)
        for token in ranked[1:]:
            if not hits:
                break
            hits = self._filter_token(hits, token)
        return hits

    def _hits_substring(self, needle: bytes) -> array:
        """子串匹配：在折叠名字区做 C 层 ``find``，命中位置映射回槽位。

        名字区「按槽位追加写」，槽位号与字节位置同向；用 ``bisect``（C 层二分）把命中
        位置映射回槽位，每条命中约 0.6µs。同一名字里多次出现只算一条，残留槽位跳过。
        循环里全是局部引用：这是热路径上唯一逐个命中走 Python 的循环。
        """
        hits = array("I")
        if not needle:
            return hits
        fold = self._fold
        off = self._fold_off
        length = self._fold_len
        dead = self._dead
        has_dead = self._dead_count > 0
        needle_len = len(needle)
        find = fold.find
        bisect_right = bisect.bisect_right
        append = hits.append
        count = len(off)
        pos = find(needle)
        lo = 0  # 上一处命中槽位 + 1：命中位置只增不减，下一个槽位必在它之后
        while pos >= 0:
            # 先用一个小窗口 [lo, lo + 4) 二分（密集命中只需 2 次比较）；
            # 落在窗口外再退回全范围二分（稀疏命中）。实测 60 万库：「windows」
            # 17.9 万命中 129ms → 92ms，稀疏命中不受影响。
            hi = lo + _SLOT_HINT
            if hi < count:
                if off[hi] <= pos:
                    slot = bisect_right(off, pos, hi) - 1
                else:
                    slot = bisect_right(off, pos, lo, hi) - 1
            else:
                slot = bisect_right(off, pos, lo) - 1
            end = off[slot] + length[slot]
            if pos + needle_len <= end and (not has_dead or not dead[slot]):
                append(slot)
            lo = slot + 1
            pos = find(needle, end)
        return self._in_name_order(hits)

    def _hits_prefix(self, prefix: bytes) -> array:
        """前缀匹配：名称序上二分出区间（``bisect``，约 21 次比较）。"""
        view = _Names(self._fold, self._fold_off, self._fold_len, self._order)
        lo = bisect.bisect_left(view, prefix)
        hi = bisect.bisect_left(view, prefix + b"\xff", lo)
        order = self._order
        if self._dead_count == 0:
            # 无残留槽位：整段命中就是名称序的一段，C 层切片直接拷出
            return order[lo:hi]
        dead = self._dead
        out = array("I")
        append = out.append
        for i in range(lo, hi):
            slot = order[i]
            if not dead[slot]:
                append(slot)
        return out

    def _hits_exact(self, name: bytes) -> array:
        """精确匹配：名称序上二分，再在等值区里挑出**完全相同**的名字。"""
        view = _Names(self._fold, self._fold_off, self._fold_len, self._order)
        lo = bisect.bisect_left(view, name)
        out = array("I")
        i = lo
        n = len(self._order)
        while i < n:
            slot = self._order[i]
            if self._name_slice(slot) != name:
                break
            if not self._dead[slot]:
                out.append(slot)
            i += 1
        return out

    def _filter_token(self, hits: array, token: Token) -> array:
        """用另一个片段过滤已有命中集（逐条看名字，无需再扫全库）。

        判定直接落在折叠名字区的字节区间上（``fold.find(text, start, end)`` /
        ``startswith(text, start, end)``）—— 不必为每个候选切一份名字副本。
        191,012 条候选的二次过滤：旧写法 83ms → 现在 41ms。
        """
        out = array("I")
        append = out.append
        text = token.folded
        fold = self._fold
        off = self._fold_off
        length = self._fold_len
        if token.kind == "exact":
            text_len = len(text)
            for slot in hits:
                start = off[slot]
                if length[slot] == text_len and fold[start : start + text_len] == text:
                    append(slot)
        elif token.kind == "prefix":
            for slot in hits:
                start = off[slot]
                if fold.startswith(text, start, start + length[slot]):
                    append(slot)
        else:
            for slot in hits:
                start = off[slot]
                if fold.find(text, start, start + length[slot]) >= 0:
                    append(slot)
        return out

    def _regex_hits(self, pattern: str) -> array:
        """正则匹配：能提取出前导字面量时先做前缀裁剪，否则全量扫一遍。

        正则作用在**原始大小写**的名字上（``re.IGNORECASE``）：用户写 ``^Report`` 时
        期望的是「按自己写的规则匹配」，而不是先被折叠。前导字面量只接受 ASCII 安全
        字符，且长度 ≥2 才用来裁剪，避免把正则的语义改掉。

        Raises:
            re.error: 正则语法错误（由调用方转成「查询失败」提示）。
        """
        compiled = re.compile(pattern.encode("utf-8", "replace"), re.IGNORECASE)
        literal = _leading_literal(pattern)
        candidates: Iterable[int]
        if literal:
            candidates = self._hits_prefix(literal.lower().encode("utf-8"))
        else:
            candidates = [slot for slot in self._order if not self._dead[slot]]
        out = array("I")
        orig = self._name
        off = self._name_off
        length = self._name_len
        for slot in candidates:
            start = off[slot]
            if compiled.search(orig[start : start + length[slot]]):
                out.append(slot)
        return out

    def _in_name_order(self, hits: array) -> array:
        """把任意顺序的槽位集合整理成名称序。

        命中少时直接按名字排序（每次取一个名字字节串当键，几千条只花几毫秒）；
        命中很密（超过全库约 1/10）时扫一遍名称序打表更快（C 层比较 + 整数打表）。
        阈值按**当前库大小**取比例而不是写死的绝对数：索引越大、掩码打表越贵，
        分界线跟着走才能两头都不吃亏（60 万库 17.9 万命中：排序 ~100ms → 打表 ~38ms）。
        """
        if len(hits) * 8 <= len(self._order):
            # 稀疏命中：按名字排序（直接切折叠名字区当键，排序量小）。
            fold = self._fold
            off = self._fold_off
            length = self._fold_len
            return array(
                "I",
                sorted(hits, key=lambda slot: fold[off[slot] : off[slot] + length[slot]]),
            )
        # 密集命中：扫一遍名称序按位图挑选（``mask[slot]`` 是 C 层下标，比排序的
        # 名字切片快得多；60 万库 17.9 万命中：排序 ~100ms → 打表 ~38ms）。
        mask = bytearray(len(self._frn))
        for slot in hits:
            mask[slot] = 1
        return array("I", (slot for slot in self._order if mask[slot]))

    def _apply_filters(
        self, hits: array | None, spec: QuerySpec, now_seconds: float
    ) -> array | None:
        """把分类 / 时间 / 大小条件叠加到命中集上。

        循环里只做「数组下标取值 + 比较」：时间阈值预先换算成 27 位日期码（过滤精度
        按天，比每条再算一遍「日 → 秒」便宜一个量级）；体积直接读定宽数组，只有真的
        超过 4GiB 的条目才查溢出表。
        """
        cat_mask, lo_code, lo_size, hi_size = _filter_bounds(spec, now_seconds)
        if cat_mask == CAT_ALL and not lo_code and lo_size == 0 and hi_size is None:
            return hits
        source: Iterable[int] = hits if hits is not None else self._order
        out = array("I")
        mtime = self._mtime
        size = self._size
        dead = self._dead
        check_dead = self._dead_count > 0
        all_cat = cat_mask == CAT_ALL
        cat: bytearray | bytes = b"" if all_cat else self._category_column()
        if hi_size is None:
            for slot in source:
                if check_dead and dead[slot]:
                    continue
                if not all_cat and not cat[slot] & cat_mask:
                    continue
                if lo_code and mtime[slot] < lo_code:
                    continue
                if lo_size and size[slot] < lo_size:
                    continue
                out.append(slot)
        else:
            for slot in source:
                if check_dead and dead[slot]:
                    continue
                if not all_cat and not cat[slot] & cat_mask:
                    continue
                if lo_code and mtime[slot] < lo_code:
                    continue
                if lo_size or hi_size is not None:
                    value = self._size_of(slot)
                    if value < lo_size or value > hi_size:
                        continue
                out.append(slot)
        return out

    # ------------------------------------------------------------------ 排除文件夹
    def _apply_excludes(
        self, hits: array | None, folders: tuple[str, ...]
    ) -> array | None:
        """从命中集里剔掉「排除文件夹」自身及其全部子项。

        为什么不逐条拼路径要比前缀：命中集动辄几十万条，拼路径一条就是一次父链
        上溯；而「某条目的父目录是不是排除目录的后代」在目录树上是**不随查询变**的
        —— 把它一次性展开成 FRN 集合，过滤时就只剩一次 set 成员判定。

        Args:
            hits: 命中槽位集（``None`` = 全部条目）。
            folders: 规范化的排除路径（别的卷的路径在这里被忽略）。

        Returns:
            剔除后的命中槽位集（名称序不变，可直接分页）；没配排除时原样返回。
        """
        self._ensure_excludes(folders)
        excluded = self._excluded_dirs
        if not excluded:
            return hits
        if ROOT_FRN in excluded:
            # 整个卷都被排除（手改配置写成 C:\）：直接空命中，不再逐条比
            return array("I")
        parent = self._parent
        frn = self._frn
        flags = self._flags
        source: Iterable[int] = self._order if hits is None else hits
        out = array("I")
        append = out.append
        for slot in source:
            if parent[slot] in excluded:
                continue
            # 排除目录自身那一条：它的父目录不一定也在被排除的子树里。
            # 只对目录查一次：文件 FRN 不可能等于目录 FRN，多一次判定白废时间。
            if flags[slot] & FLAG_DIR and frn[slot] in excluded:
                continue
            append(slot)
        return out

    def _ensure_excludes(self, folders: tuple[str, ...]) -> None:
        """按当前排除配置展开「被排除的目录 FRN 集合」（缓存到目录树变化为止）。

        展开是一次全目录树遍历（C: 20.6 万目录 ≈ 45ms），只在「用户改了排除列表」
        「目录树变了」两种情况下做 —— 文件写盘不算，见 ``_dirs_version`` 的说明。
        """
        if (
            folders == self._exclude_cfg
            and self._exclude_tree_version == self._dirs_version
        ):
            return
        roots: set[int] = set()
        for folder in folders:
            frn = self._resolve_dir_frn(folder)
            if frn is not None:
                roots.add(frn)
        self._excluded_dirs = self._expand_subtree(roots) if roots else set()
        self._exclude_cfg = folders
        self._exclude_tree_version = self._dirs_version

    # ------------------------------------------------------------------ 路径限定
    def _apply_path_scope(
        self, hits: array | None, path: str
    ) -> array | None:
        """只保留「指定目录自身 + 它的全部子项」的命中集。

        与排除列表同一套做法：目标目录子树展开成目录 FRN 集合（按「路径 + 目录树
        版本」缓存），过滤时只剩一次 set 成员判定 —— 命中集几十万条也不需要逐条拼
        路径比较前缀。

        Args:
            hits: 命中槽位集（``None`` = 全部条目）。
            path: 规范化的绝对路径（别的卷 / 不存在 / 不是目录 → 本卷无命中）。

        Returns:
            限定的命中槽位集（名称序不变）；命中为空时返回空数组
            （不能返回 ``None``：那表示「全部命中」，会把整个卷都算进去）。
        """
        scope = self._path_subtree(path)
        if not scope:
            return array("I")
        parent = self._parent
        frn = self._frn
        flags = self._flags
        source: Iterable[int] = self._order if hits is None else hits
        out = array("I")
        append = out.append
        for slot in source:
            if parent[slot] in scope:
                append(slot)
            elif flags[slot] & FLAG_DIR and frn[slot] in scope:
                # 限定目录自身（含更深层的子目录）：它们的父目录不一定也在子树里
                append(slot)
        return out

    def _path_subtree(self, path: str) -> set[int]:
        """指定目录 → 本卷内「它自己 + 全部后代目录」的 FRN 集合（懒展开 + 缓存）。"""
        if path == self._path_cfg and self._path_tree_version == self._dirs_version:
            return self._path_dirs
        frn = self._resolve_dir_frn(path)
        subtree = self._expand_subtree({frn}) if frn is not None else set()
        self._path_cfg = path
        self._path_tree_version = self._dirs_version
        self._path_dirs = subtree
        return subtree

    def _resolve_dir_frn(self, folder: str) -> int | None:
        """路径 → 本卷内该目录的 FRN；不在本卷 / 找不到 → ``None``。

        排除列表、路径限定、内容文件夹共用：沿路径逐级下钻 —— 每一级用
        「父 FRN + 名字」在名称序里二分（``_find_slot``），所以判定只花几微秒，
        不用遍历目录树。路径大小写不敏感（Windows 语义）。

        Args:
            folder: 规范化后的绝对路径（如 ``D:\\cstos\\projects``）。

        Returns:
            目录 FRN；卷根返回 ``ROOT_FRN``。
        """
        root_key = self.root.rstrip("\\").casefold()  # "C:\\" -> "c:"
        key = folder.casefold()
        if key == root_key or key == root_key + "\\":
            return ROOT_FRN
        prefix = root_key + "\\"
        if not key.startswith(prefix):
            return None
        parent = ROOT_FRN
        for part in key[len(prefix) :].split("\\"):
            if not part:
                continue
            slot = self._find_slot(parent, part.encode("utf-8", "replace"))
            if slot is None or not (self._flags[slot] & FLAG_DIR):
                return None
            parent = self._frn[slot]
        return parent

    def _expand_subtree(self, roots: set[int]) -> set[int]:
        """把排除根目录 FRN 扩成「子树里全部目录 FRN」（含根自身）。

        做法：单趟把 ``_dirs``（目录 FRN → 槽位）读成「父 → 子列表」，
        再从根做一次 BFS。只走目录（20 万级），不碰 120 万条文件名。

        Args:
            roots: 排除根目录的 FRN 集合。

        Returns:
            根自身 + 所有后代目录的 FRN 集合。
        """
        children: dict[int, list[int]] = {}
        parent_of = self._parent
        for frn, slot in self._dirs.items():
            children.setdefault(parent_of[slot], []).append(frn)
        out: set[int] = set()
        stack = list(roots)
        while stack:
            cur = stack.pop()
            if cur in out:
                continue
            out.add(cur)
            stack.extend(children.get(cur, ()))
        return out

    def _size_of(self, slot: int) -> int:
        stored = self._size[slot]
        if stored == binfmt.SIZE_MAX:
            return self._size_ext.get(slot, stored)
        return stored

    # ------------------------------------------------------------------ 排序分页
    def permutation(self, column: str, desc: bool) -> array:
        """按某列排序的槽位序列（整库全序，缓存到下次变更）。

        Args:
            column: ``size`` / ``mtime`` / ``path``；``name`` 直接返回名称序。
            desc: 是否降序。

        Returns:
            槽位数组（长度 = 可见条目数）。
        """
        with self._lock:
            if column == "name":
                if desc:
                    out = array("I", self._order)
                    out.reverse()
                    return out
                return self._order
            cache_key = (column, desc)
            cached = self._perm.get(cache_key)
            if cached is not None:
                return cached
            if column in {"size", "mtime", "path"}:
                perm = sorted(self._order, key=self._column_key(column), reverse=desc)
            else:
                return self._order
            out = array("I", perm)
            self._perm[cache_key] = out
            return out

    def _column_key(self, column: str) -> Callable[[int], Any]:
        """列 → 排序键函数（直接取数组元素，C 层调用，不在键里做任何计算）。"""
        if column == "size":
            return self._size_of if self._size_ext else self._size.__getitem__
        if column == "mtime":
            return self._mtime.__getitem__
        if column == "path":
            return self._dir_path_ranks().__getitem__
        return self._name_slice

    def _dir_path_ranks(self) -> array:
        """每个**槽位**的「目录路径字典序名次」（路径列排序用，按需构建并缓存）。

        先给目录 FRN 排名次（几万个目录，一次 O(d log d)），再把名次摊到槽位上
        （定宽数组，排序时直接 ``__getitem__``）。同一目录下的条目名次相同，
        稳定排序后它们自然保持名称序。
        """
        cached = self._perm.get(("pathrank", False))
        if cached is not None:
            return cached
        paths = {frn: self._dir_path(frn).casefold() for frn in self._dirs}
        ordered = sorted(paths.items(), key=lambda kv: kv[1])
        rank_of = {frn: rank for rank, (frn, _path) in enumerate(ordered)}
        # ``map(get, parent, repeat(0))`` 全程在 C 层跑（600k 槽位 54ms → 32ms）
        ranks = array("I", map(rank_of.get, self._parent, repeat(0)))
        self._perm[("pathrank", False)] = ranks
        # 排完就把路径备忘录放掉：一次快排会把全部目录路径（15 万条约 28MB）都
        # 记进去，而排序只需要名次数组；后续显示一页（200 条）重算路径很便宜。
        self._paths.clear()
        return ranks

    def page(
        self,
        hits: array | None,
        column: str,
        desc: bool,
        offset: int,
        count: int,
    ) -> dict[str, object]:
        """取一页结果的槽位（不构造字符串，纯整数搬运）。

        Args:
            hits: 命中槽位集合；``None`` 表示全部。
            column: 排序列。
            desc: 是否降序。
            offset: 起始下标。
            count: 条数。

        Returns:
            ``{"slots": array, "total": int}``。
        """
        with self._lock:
            if hits is None:
                total = len(self._order)
            else:
                total = len(hits)
            if total == 0 or offset >= total:
                return {"slots": array("I"), "total": total}
            need = offset + count
            if column == "name" and not desc:
                # ``match`` / ``filter_slots`` 的契约：命中集已是名称序 → 直接切片
                # （不必再走 ``_ordered_hits`` 重新按名字排序，密集命中时这一下就是
                # 几十毫秒）。
                if hits is None:
                    return {"slots": self._order[offset:need], "total": total}
                return {"slots": hits[offset:need], "total": total}
            if hits is None:
                return {
                    "slots": self.permutation(column, desc)[offset:need],
                    "total": total,
                }
            return {"slots": self._ordered_hits(hits, column, desc)[offset:need],
                    "total": total}

    def _ordered_hits(self, hits: array, column: str, desc: bool) -> array:
        """命中集按某列排好的**全序数组**（翻页复用，只算一次）。

        两条路：命中数远小于全库 → 直接给命中集排序（几千条几十微秒）；命中很密 →
        扫一遍全库序打表（O(n) 但只用整数比较）。选择结果连同命中集本身一起缓存，
        于是「翻页 / 滚动加载」不再重复付这笔钱。
        """
        key = (id(hits), column, desc, self._version)
        cached = self._page_cache.get(key)
        if cached is not None:
            return cached
        if column == "name":
            # 命中集本身已按名称序 → 降序只需反序（不重算 17 万次名字切片）
            ordered = array("I", hits)
            if desc:
                ordered.reverse()
        elif len(hits) <= _SORT_HITS_LIMIT:
            ordered = array("I", sorted(hits, key=self._column_key(column), reverse=desc))
        else:
            mask = bytearray(len(self._frn))
            for slot in hits:
                mask[slot] = 1
            ordered = array(
                "I",
                (slot for slot in self.permutation(column, desc) if mask[slot]),
            )
        self._page_cache.clear()
        self._page_cache[key] = ordered
        return ordered

    def rows(self, slots: array) -> list[VolumeRow]:
        """把槽位翻译成结果字段（名字 + 目录路径 + 体积 + 时间）。

        Args:
            slots: 槽位序列（通常只有一页，200 个）。

        Returns:
            :class:`VolumeRow` 列表，顺序与入参一致。
        """
        out: list[VolumeRow] = []
        with self._lock:
            for slot in slots:
                start = self._name_off[slot]
                name = self._name[start : start + self._name_len[slot]].decode(
                    "utf-8", "replace"
                )
                out.append(
                    VolumeRow(
                        name=name,
                        dir=self._dir_path(self._parent[slot]),
                        size=self._size_of(slot),
                        mtime_code=self._mtime[slot],
                        is_dir=bool(self._flags[slot] & FLAG_DIR),
                        ext=_ext_of(name),
                    )
                )
        return out

    def sort_key(self, column: str, slot: int) -> Any:
        """某一列在跨卷合并时的排序键（同列类型必须一致，否则无法比较）。

        Args:
            column: ``name`` / ``size`` / ``mtime`` / ``path``。
            slot: 槽位号。

        Returns:
            名字列 → 折叠后的字节串；体积/时间列 → 整数；路径列 → ``(目录, 名字)``。
        """
        with self._lock:
            if column == "size":
                return self._size_of(slot)
            if column == "mtime":
                return self._mtime[slot]
            if column == "path":
                return (self._dir_path(self._parent[slot]).casefold(), self._name_slice(slot))
            return self._name_slice(slot)

    def dir_path(self, frn: int) -> str:
        """目录 FRN → 路径字符串（对外入口，USN 增量里拼路径用）。"""
        with self._lock:
            return self._dir_path(frn)

    def _dir_path(self, frn: int) -> str:
        """由父 FRN 逐级上溯拼出目录路径（带记忆化 + 路径压缩）。

        上溯途中把经过的**每一级**目录路径都记进缓存（不只是起点）：首次排序或批量
        拼路径时，后续目录大多能在父链上直接命中缓存， 15 万目录不必各走上 96 遍。

        Args:
            frn: 目录的 FRN；条目自己的父目录。

        Returns:
            形如 ``C:\\Windows\\System32`` 的路径；根目录返回 ``C:\\``。

        Note:
            找不到父链（例如父目录已被删除）时返回已经拼到的部分，不会死循环。
        """
        cached = self._paths.get(frn)
        if cached is not None:
            return cached
        chain: list[int] = []
        labels: list[str] = []
        current = frn
        prefix: str | None = None
        guard = 0
        parent_of = self._parent
        name = self._name
        off = self._name_off
        length = self._name_len
        while guard < 96:
            hit = self._paths.get(current)
            if hit is not None:
                prefix = hit + "\\"
                break
            slot = self._dirs.get(current)
            if slot is None:
                break
            parent = parent_of[slot]
            start = off[slot]
            label = name[start : start + length[slot]].decode("utf-8", "replace")
            chain.append(current)
            labels.append(label)
            if parent == current:
                break
            current = parent
            guard += 1
        base = prefix if prefix is not None else self.root
        path = self.root
        for node, label in zip(reversed(chain), reversed(labels)):
            path = base + label
            if len(self._paths) < 200_000:
                self._paths[node] = path
            base = path + "\\"
        return path

    # ================================================================== 内容搜索支持
    def lookup_slot(self, frn: int) -> int | None:
        """FRN → 一个存活的槽位；不存在（已删 / 不在本卷）返回 ``None``。

        为什么另建索引（改前先读）：内容索引的文档唯一 ID 就是 FRN，每次内容搜索
        命中都要「拿 FRN 回文件名索引取路径 / 大小 / 时间」。线性扫 120 万条 FRN
        每条要几十毫秒；``FRN → 槽位`` 排序数组只要 4+4 字节/条（C: 约 9.6MB），
        二分查找 ~0.5µs。它是**懒构建**的（只在真的搜过内容之后才有），且构建之后
        的 USN 增量（``add``）会就地插入，不需要重建。
        """
        with self._lock:
            self._ensure_frn_index()
            sorted_frn = self._frn_sorted
            slots = self._frn_slots
            assert sorted_frn is not None and slots is not None
            pos = bisect.bisect_left(sorted_frn, frn)
            total = len(sorted_frn)
            while pos < total and sorted_frn[pos] == frn:
                slot = slots[pos]
                if not self._dead[slot]:
                    return slot
                pos += 1
            return None

    def _ensure_frn_index(self) -> None:
        """懒构建 FRN 排序查找索引（调用方必须已持锁）。"""
        if self._frn_sorted is not None:
            return
        order = sorted(range(len(self._frn)), key=self._frn.__getitem__)
        self._frn_sorted = array("I", (self._frn[i] for i in order))
        self._frn_slots = array("I", order)

    def entry(self, slot: int) -> EntryRef | None:
        """取槽位对应的完整条目（已删除 / 越界返回 ``None``）。"""
        with self._lock:
            if slot < 0 or slot >= len(self._frn) or self._dead[slot]:
                return None
            start = self._name_off[slot]
            name = self._name[start : start + self._name_len[slot]].decode(
                "utf-8", "replace"
            )
            directory = self._dir_path(self._parent[slot])
            base = directory if directory.endswith("\\") else directory + "\\"
            return EntryRef(
                frn=self._frn[slot],
                parent=self._parent[slot],
                name=name,
                dir=directory,
                full_path=base + name,
                size=self._size_of(slot),
                mtime_code=self._mtime[slot],
                is_dir=bool(self._flags[slot] & FLAG_DIR),
            )

    def subtree_dirs(self, folders: tuple[str, ...]) -> set[int]:
        """内容文件夹 → 本卷内「这些目录及其全部后代目录」的 FRN 集合。

        与排除列表的 ``_ensure_excludes`` 同一套思路：子树展开只做一次（结果按
        「配置 + 目录树版本」缓存，文件写盘不使缓存失效），之后判定「某个 FRN 在
        不在内容文件夹里」就只剩一次 set 成员判定。
        """
        with self._lock:
            if folders == self._subtree_cfg and self._subtree_version == self._dirs_version:
                return self._subtree_cache
            roots = {
                frn for f in folders if (frn := self._resolve_dir_frn(f)) is not None
            }
            self._subtree_cache = self._expand_subtree(roots) if roots else set()
            self._subtree_cfg = folders
            self._subtree_version = self._dirs_version
            return self._subtree_cache

    def _text_file_slots(
        self, folders: tuple[str, ...], exts: frozenset[bytes]
    ) -> list[tuple[int, int]]:
        """候选文本文件的 ``(FRN, 槽位)``（调用方必须已持锁；按名称序，硬链接去重）。

        文档筛选的唯一扫描实现：:meth:`list_text_files` 与 :meth:`text_file_meta`
        共用它，保证「全量列出」与「增量对齐」对候选的判定完全一致。
        """
        subtree = self.subtree_dirs(folders)
        if not subtree:
            return []
        out: list[tuple[int, int]] = []
        seen: set[int] = set()
        flags = self._flags
        parent = self._parent
        frn_arr = self._frn
        name = self._name
        off = self._name_off
        length = self._name_len
        for slot in self._order:
            if flags[slot] & FLAG_DIR or parent[slot] not in subtree:
                continue
            start = off[slot]
            raw = name[start : start + length[slot]]
            dot = raw.rfind(b".")
            if dot <= 0 or bytes(raw[dot:]).lower() not in exts:
                continue
            frn = frn_arr[slot]
            if frn in seen:
                continue
            seen.add(frn)
            out.append((frn, slot))
        return out

    def text_file_meta(
        self, folders: tuple[str, ...], exts: frozenset[bytes]
    ) -> list[tuple[int, int, int, int]]:
        """候选文本文件的最小元数据 ``[(FRN, 槽位, 体积, 日期码), ...]``（按名称序）。

        与 :meth:`list_text_files` 同源，但不解码文件名、不拼完整路径：内容索引启动
        对齐时绝大多数文档基线没变，只有真正需要（重新）索引的文档才用槽位取
        :meth:`entry` 物化路径。
        """
        with self._lock:
            return [
                (frn, slot, self._size_of(slot), self._mtime[slot])
                for frn, slot in self._text_file_slots(folders, exts)
            ]

    def list_text_files(
        self, folders: tuple[str, ...], exts: frozenset[bytes]
    ) -> list[EntryRef]:
        """文档筛选层：内容文件夹子树里「扩展名在 ``exts`` 里」的文件。

        硬链接：同一个 FRN 可能有多条槽位（多个路径）；内容文档以 FRN 为唯一 ID，
        所以每个 FRN 只取第一条 —— 同一份内容不会被重复索引。

        Args:
            folders: 内容文件夹（规范化绝对路径，别的卷的路径会被忽略）。
            exts: 小写扩展名（含点）的字节集合（热路径免解码）。

        Returns:
            按名称序排列的 :class:`EntryRef` 列表（含实时拼出的完整路径）。
        """
        with self._lock:
            out: list[EntryRef] = []
            for frn, slot in self._text_file_slots(folders, exts):
                start = self._name_off[slot]
                text = self._name[start : start + self._name_len[slot]].decode(
                    "utf-8", "replace"
                )
                parent = self._parent[slot]
                directory = self._dir_path(parent)
                base = directory if directory.endswith("\\") else directory + "\\"
                out.append(
                    EntryRef(
                        frn=frn,
                        parent=parent,
                        name=text,
                        dir=directory,
                        full_path=base + text,
                        size=self._size_of(slot),
                        mtime_code=self._mtime[slot],
                        is_dir=False,
                    )
                )
            return out

    def filter_slots(self, slots: array, spec: QuerySpec, now_seconds: float) -> array:
        """把外部给定的槽位集合套上查询条件里的结构化过滤（分类 / 时间 / 大小 / 排除）。

        内容搜索的命中是「FRN 集合」，与文件名搜索共用同一套谓词 —— 「文档 +
        本周 + 大于 1MB + 排除文件夹 + 路径限定」这些筛选在两种范围下行为完全一致。
        """
        with self._lock:
            hits = self._apply_filters(slots, spec, now_seconds)
            if spec.exclude:
                hits = self._apply_excludes(hits, spec.exclude)
            if spec.path:
                hits = self._apply_path_scope(hits, spec.path)
            return hits

    # ================================================================== 增量
    def add(
        self,
        frn: int,
        parent: int,
        name: str,
        *,
        is_dir: bool,
        size: int,
        mtime_code: int,
    ) -> None:
        """插入（或替换同名同父的）一条记录。

        由 USN 增量线程调用：``FILE_CREATE`` / ``RENAME_NEW_NAME`` 都走这里。

        Args:
            frn: 记录号。
            parent: 父目录记录号。
            name: 文件名（原始大小写）。
            is_dir: 是否目录。
            size: 体积（字节）。
            mtime_code: 27 位日期码。
        """
        with self._lock:
            folded = fold_name(name.encode("utf-8", "replace"))
            existing = self._find_slot(parent, folded)
            if existing is not None:
                self._drop_slot(existing)
            flags = FLAG_DIR if is_dir else 0
            slot = self._append_slot(
                frn=frn,
                parent=parent,
                size=size,
                mtime_code=mtime_code,
                flags=flags,
                name_bytes=name.encode("utf-8", "replace"),
                fold_bytes=folded,
            )
            pos = bisect.bisect_left(
                _Names(self._fold, self._fold_off, self._fold_len, self._order), folded
            )
            self._order.insert(pos, slot)
            if self._multi_frn is not None:
                self._multi_frn.setdefault(frn, []).append(slot)
            if self._frn_sorted is not None:
                # FRN 查找索引已建：就地插入（同一 FRN 的多条硬链接槽位自然相邻）
                stored_frn = self._frn[slot]
                at = bisect.bisect_right(self._frn_sorted, stored_frn)
                self._frn_sorted.insert(at, stored_frn)
                assert self._frn_slots is not None
                self._frn_slots.insert(at, slot)
            if is_dir:
                self._dirs[frn] = slot
                self._paths.clear()
                self._dirs_version += 1  # 目录树变了：排除子树缓存失效
            self._perm.clear()
            self._match_cache.clear()
            self._version += 1

    def remove(self, parent: int, name: str) -> bool:
        """删除一条记录（``FILE_DELETE`` / ``RENAME_OLD_NAME``）。

        Args:
            parent: 父目录记录号。
            name: 文件名（旧名）。

        Returns:
            True 表示确实删掉了一条；False 表示索引里本来就没有。
        """
        with self._lock:
            folded = fold_name(name.encode("utf-8", "replace"))
            slot = self._find_slot(parent, folded)
            if slot is None:
                return False
            self._drop_slot(slot)
            return True

    def touch(self, parent: int, name: str, *, size: int, mtime_code: int) -> bool:
        """就地刷新体积与修改时间（内容写盘触发，名字没变）。

        Args:
            parent: 父目录记录号。
            name: 文件名。
            size: 新的体积。
            mtime_code: 新的日期码。

        Returns:
            True 表示找到并更新了。
        """
        with self._lock:
            folded = fold_name(name.encode("utf-8", "replace"))
            slot = self._find_slot(parent, folded)
            if slot is None:
                return False
            # 体积/时间属于「记录」而不是「名字」：同一个文件的多条硬链接条目要一起
            # 刷新，否则从另一个链接路径看过去，体积会一直停在旧值。分组表只含真正
            # 多名字的 FRN，绝大多数情况下这里就是 [slot] 一条。
            targets = self._ensure_multi_frn().get(self._frn[slot]) or (slot,)
            for target in targets:
                if size >= binfmt.SIZE_MAX:
                    self._size[target] = binfmt.SIZE_MAX
                    self._size_ext[target] = size
                else:
                    self._size[target] = size
                    self._size_ext.pop(target, None)
                self._mtime[target] = mtime_code & 0xFFFFFFFF
            self._match_cache.clear()
            self._version += 1
            self._perm.pop(("pathrank", False), None)
            self._perm.pop(("size", True), None)
            self._perm.pop(("size", False), None)
            self._perm.pop(("mtime", True), None)
            self._perm.pop(("mtime", False), None)
            return True

    def _find_slot(self, parent: int, folded: bytes) -> int | None:
        """按「父目录 + 折叠名字」定位槽位（名字二分 + 等值区线性扫）。"""
        view = _Names(self._fold, self._fold_off, self._fold_len, self._order)
        pos = bisect.bisect_left(view, folded)
        n = len(self._order)
        while pos < n:
            slot = self._order[pos]
            if self._name_slice(slot) != folded:
                return None
            if self._parent[slot] == parent:
                return slot
            pos += 1
        return None

    def _drop_slot(self, slot: int) -> None:
        """逻辑删除一个槽位（从名称序摘掉 + 标死，不搬数据）。"""
        folded = self._name_slice(slot)
        pos = bisect.bisect_left(
            _Names(self._fold, self._fold_off, self._fold_len, self._order), folded
        )
        n = len(self._order)
        while pos < n:
            if self._order[pos] == slot:
                del self._order[pos]
                break
            pos += 1
        self._dead[slot] = 1
        self._dead_count += 1
        if self._multi_frn is not None:
            group = self._multi_frn.get(self._frn[slot])
            if group is not None and slot in group:
                group.remove(slot)
        self._version += 1
        self._match_cache.clear()
        frn = self._frn[slot]
        if self._flags[slot] & FLAG_DIR and self._dirs.get(frn) == slot:
            # 同一个目录 FRN 可能刚被改名/移动（新槽位已写入 _dirs），此时再删旧槽位
            # 不能把新名字对应的目录映射一起删掉，否则它的子项路径会全部断链。
            del self._dirs[frn]
            self._paths.clear()
            self._dirs_version += 1  # 目录树变了：排除子树缓存失效
        self._perm.clear()


# --------------------------------------------------------------------- 过滤条件
#: 正则前导字面量允许出现的字符（出现其他字符立刻停止取字面量）
_LITERAL_SAFE = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
)


def _leading_literal(pattern: str) -> str:
    """从正则表达式里提取安全的前导字面量（用于先做前缀裁剪）。

    Args:
        pattern: 用户输入的正则。

    Returns:
        前导字面量；不足 2 个字符（收益太小 / 可能是纯元字符）时返回空串。
    """
    body = pattern.removeprefix("^")
    out: list[str] = []
    for ch in body:
        if ch in _LITERAL_SAFE:
            out.append(ch)
        else:
            break
    return "".join(out) if len(out) >= 2 else ""


def _time_threshold(time_range: str, now_seconds: float) -> float:
    """「今天 / 本周 / 本月 / 本年」的起点时间戳（本地时区）。

    Args:
        time_range: ``today`` / ``week`` / ``month`` / ``year``。
        now_seconds: 当前时间戳。

    Returns:
        起点时间戳（Unix 秒）；未知取值返回 0（不过滤）。
    """
    now = dt.datetime.fromtimestamp(now_seconds)
    midnight = dt.datetime.combine(now.date(), dt.time.min)
    match time_range:
        case "today":
            return midnight.timestamp()
        case "week":
            return (midnight - dt.timedelta(days=now.weekday())).timestamp()
        case "month":
            return midnight.replace(day=1).timestamp()
        case "year":
            return midnight.replace(month=1, day=1).timestamp()
        case _:
            return 0.0


def _parse_custom_size(text: str) -> tuple[int, int | None]:
    """解析 ``custom:<最小>,<最大>``（单位字节，空表示不限制）。"""
    body = text.split(":", 1)[1] if ":" in text else ""
    lo_text, _, hi_text = body.partition(",")

    def to_int(value: str) -> int | None:
        value = value.strip()
        if not value:
            return None
        try:
            return max(0, int(float(value)))
        except ValueError:
            return None

    lo = to_int(lo_text)
    hi = to_int(hi_text)
    return (lo or 0, hi)


def _filter_bounds(
    spec: QuerySpec, now_seconds: float
) -> tuple[int, int, int, int | None]:
    """把结构化条件翻译成可直接比较的阈值。

    Args:
        spec: 查询条件。
        now_seconds: 当前时间戳。

    Returns:
        ``(分类位图, 时间下界日期码, 体积下界, 体积上界)``；上界 ``None`` 表示不限。
    """
    cat_mask = CAT_ALL
    if spec.category == "folder":
        cat_mask = CAT_FOLDER
    elif spec.category in CATEGORY_BITS:
        cat_mask = CATEGORY_BITS[spec.category]

    lo_code = 0
    if spec.time_range != "any":
        # 阈值换算成 27 位日期码（按天）：过滤循环里就只剩一次整数比较
        lo_code = (int(_time_threshold(spec.time_range, now_seconds)) // 86_400) << MINUTE_BITS

    if spec.size_range.startswith("custom:"):
        lo_size, hi_size = _parse_custom_size(spec.size_range)
    else:
        lo_size, hi_size = _SIZE_RANGES.get(spec.size_range, (0, None))
    return cat_mask, lo_code, lo_size, hi_size
