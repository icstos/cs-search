"""搜索服务：编排「条件构建 → 分页检索 → 运行次数回填」的完整流程。

只依赖 ``SearchEngine`` / ``RunHistory`` 两个抽象端口，不感知 MFT / USN / 二进制索引
的存在。
"""

from __future__ import annotations

import asyncio

from csearch.models.constants import PAGE_SIZE
from csearch.models.entities import EngineStatus, QuerySpec, SearchOutcome
from csearch.models.ports import RunHistory, SearchEngine


class SearchService:
    """查询编排（同步端口调用统一经线程池执行，不阻塞事件循环）。"""

    def __init__(self, engine: SearchEngine, history: RunHistory) -> None:
        self._engine = engine
        self._history = history

    # ------------------------------------------------------------------ 状态
    @property
    def version(self) -> str:
        return self._engine.version

    @property
    def available(self) -> bool:
        return self._engine.available

    @property
    def error_message(self) -> str:
        return self._engine.error_message

    @property
    def generation(self) -> int:
        """索引内容版本号：变化即意味着有外部文件变更已落库。"""
        return self._engine.generation

    async def check_status(self) -> EngineStatus:
        return await asyncio.to_thread(self._engine.check_status)

    def retry(self) -> None:
        self._engine.retry()

    def stop(self) -> None:
        self._engine.stop()

    # ------------------------------------------------------------------ 查询构建
    def build_query(
        self,
        keyword: str,
        category: str,
        time_range: str,
        size_range: str,
        regex: bool = False,
        exclude: tuple[str, ...] = (),
    ) -> QuerySpec:
        return self._engine.build_query(
            keyword, category, time_range, size_range, regex, exclude
        )

    # ------------------------------------------------------------------ 分页检索
    async def search_page(
        self,
        spec: QuerySpec,
        sort_col: str,
        desc: bool,
        offset: int = 0,
        count: int = PAGE_SIZE,
    ) -> SearchOutcome:
        """一次线程池往返内完成「分页查询 + 运行次数回填」（含增量加载页）。"""
        return await asyncio.to_thread(
            self._query_page, spec, sort_col, desc, offset, count
        )

    def _query_page(
        self, spec: QuerySpec, sort_col: str, desc: bool, offset: int, count: int
    ) -> SearchOutcome:
        outcome = self._engine.search(spec, sort_col, desc, offset, count)
        counts = self._history.get_counts(r.full_path for r in outcome.rows)
        if counts:
            for row in outcome.rows:
                row.run_count = counts.get(row.full_path, 0)
        return outcome
