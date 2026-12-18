"""内容索引服务：视图模型可见的内容索引能力（状态 / 配置 / 重建 / 停止）。

只依赖 ``ContentEngine`` 抽象端口（见 ``csearch.models.ports``），不感知倒排、分词、
``.csctx`` 的存在 —— 换实现不改调用方。
"""

from __future__ import annotations

import asyncio

from csearch.models.entities import ContentStatus
from csearch.models.ports import ContentEngine


class ContentService:
    """内容索引的业务入口（写操作直接转发，状态探测走线程池）。"""

    def __init__(self, engine: ContentEngine) -> None:
        self._engine = engine

    @property
    def version(self) -> str:
        return self._engine.version

    def status_now(self) -> ContentStatus:
        """同步取状态快照（纯内存读，视图模型轮询用）。"""
        return self._engine.check_status()

    async def check_status(self) -> ContentStatus:
        return await asyncio.to_thread(self._engine.check_status)

    def configure(
        self, folders: tuple[str, ...], *, max_file_mb: int, flush_seconds: int
    ) -> None:
        """应用内容搜索设置（幂等；变了才触发后台重新对齐）。"""
        self._engine.configure(
            folders, max_file_mb=max_file_mb, flush_seconds=flush_seconds
        )

    def rebuild(self) -> None:
        """丢弃现有内容索引并在后台重建。"""
        self._engine.rebuild()

    def stop(self) -> None:
        """退出：停后台线程并落盘。"""
        self._engine.stop()