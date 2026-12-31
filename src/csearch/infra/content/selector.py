"""文档筛选层：从 FRN 文件名索引里筛出「内容文件夹子树 + 文本扩展名」的文件。

只回答一个问题 —— **哪些 FRN 是内容文档**；不读内容、不碰倒排。全量构建与运行期
增量更新共用本层，保证「启动对齐」与「增量更新」对候选的判断完全一致。

内容索引的文档唯一 ID 就是 FRN（卷内唯一）；这里不存任何新 ID、不拼新路径：
路径由 FRN 索引的父子链实时拼出（``EntryRef.full_path``），且只在真正需要读盘时
才物化（增量对齐时基线没变的文档不构造路径字符串）。
"""

from __future__ import annotations

from dataclasses import dataclass

from csearch.infra.content.index import make_stamp
from csearch.infra.mftidx.engine import MftIndexEngine, VolumeHandle
from csearch.infra.mftidx.volume import VolumeIndex
from csearch.models.constants import TEXT_EXTS_BYTES


@dataclass(frozen=True)
class TextDoc:
    """一篇候选文本文档（文档 ID = FRN；路径 / 大小 / 时间实时来自 FRN 索引）。"""

    frn: int
    path: str
    size: int
    mtime_code: int

    @property
    def stamp(self) -> int:
        """变更检测基线（日期码 + 体积）。"""
        return make_stamp(self.mtime_code, self.size)


@dataclass(frozen=True)
class Candidate:
    """候选文档的最小元数据：FRN、槽位、体积、日期码（不预先拼完整路径）。"""

    frn: int
    slot: int
    size: int
    mtime_code: int

    @property
    def stamp(self) -> int:
        """变更检测基线（日期码 + 体积）。"""
        return make_stamp(self.mtime_code, self.size)


class DocumentSelector:
    """文档筛选层（无状态：子树缓存落在 VolumeIndex 的目录树版本上）。"""

    def __init__(self, catalog: MftIndexEngine) -> None:
        self._catalog = catalog

    def volumes(self) -> list[VolumeHandle]:
        """当前已就绪的文件名索引卷。"""
        return self._catalog.content_volumes()

    def scan(self, handle: VolumeHandle, folders: tuple[str, ...]) -> dict[int, Candidate]:
        """该卷内全部候选文档的轻量元数据 ``{FRN: Candidate}``（按名称序，硬链接去重）。

        对齐基线只需要 FRN / 体积 / 日期码；完整路径留到确定要读盘时再物化。
        """
        return {
            frn: Candidate(frn, slot, size, mtime_code)
            for frn, slot, size, mtime_code in handle.index.text_file_meta(
                folders, TEXT_EXTS_BYTES
            )
        }

    @staticmethod
    def document(handle: VolumeHandle, candidate: Candidate) -> TextDoc | None:
        """把候选元数据物化成完整文档（路径 / 名称实时取）；槽位已失效返回 ``None``。"""
        entry = handle.index.entry(candidate.slot)
        if entry is None or entry.frn != candidate.frn:
            return None
        return TextDoc(entry.frn, entry.full_path, entry.size, entry.mtime_code)

    def candidates(self, handle: VolumeHandle, folders: tuple[str, ...]) -> list[TextDoc]:
        """该卷内全部候选文本文件（按名称序；硬链接按 FRN 去重只取一条）。"""
        docs: list[TextDoc] = []
        for candidate in self.scan(handle, folders).values():
            doc = self.document(handle, candidate)
            if doc is not None:
                docs.append(doc)
        return docs

    @staticmethod
    def subtree(handle: VolumeHandle, folders: tuple[str, ...]) -> set[int]:
        """该卷内「内容文件夹及其后代目录」的 FRN 集合（判定是否在范围内 O(1)）。"""
        return handle.index.subtree_dirs(folders)

    @staticmethod
    def locate(index: VolumeIndex, frn: int, subtree: set[int]) -> TextDoc | None:
        """单个 FRN 现在是否仍是内容文档（增量更新用）；不是 → ``None``。

        判定与 :meth:`scan` 完全同源：``lookup_slot`` 找活槽位 → 非目录 →
        父目录在内容子树里 → 扩展名在文本白名单里。
        """
        slot = index.lookup_slot(frn)
        if slot is None:
            return None
        entry = index.entry(slot)
        if entry is None or entry.is_dir or entry.parent not in subtree:
            return None
        dot = entry.name.rfind(".")
        if dot <= 0 or entry.name[dot:].lower().encode("utf-8", "replace") not in TEXT_EXTS_BYTES:
            return None
        return TextDoc(entry.frn, entry.full_path, entry.size, entry.mtime_code)
