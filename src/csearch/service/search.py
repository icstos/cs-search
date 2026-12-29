"""搜索服务：编排「条件构建 → 分页检索 → 运行次数回填」的完整流程。

只依赖 ``SearchEngine`` / ``ContentEngine`` / ``RunHistory`` 三个抽象端口，不感知
MFT / USN / 二进制索引 / 倒排的存在。查询按 ``spec.scope`` 分发：

* ``name``    —— 文件名搜索（FRN 文件名索引，原有行为）；
* ``content`` —— 文本文档内容搜索（内容倒排；命中后再拿 FRN 回文件名索引取元数据）。
"""

from __future__ import annotations

import asyncio

from csearch.models.constants import PAGE_SIZE
from csearch.models.entities import EngineStatus, QuerySpec, SearchOutcome
from csearch.models.errors import EngineUnavailableError
from csearch.models.ports import ContentEngine, RunHistory, SearchEngine


class SearchService:
    """查询编排（同步端口调用统一经线程池执行，不阻塞事件循环）。"""

    def __init__(
        self,
        engine: SearchEngine,
        history: RunHistory,
        content: ContentEngine | None = None,
    ) -> None:
        self._engine = engine
        self._history = history
        self._content = content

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

    def check_status_now(self) -> EngineStatus:
        """同步读取引擎状态快照（纯内存锁读，无 IO，供界面轮询用）。

        轮询每 600ms 一次，走线程池只会平白制造一次线程切换；状态快照本身只是
        一个不可变 dataclass 的读取。
        """
        return self._engine.check_status()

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
        scope: str = "name",
    ) -> QuerySpec:
        return self._engine.build_query(
            keyword, category, time_range, size_range, regex, exclude, scope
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
        if spec.scope == "content":
            if self._content is None:
                raise EngineUnavailableError("内容搜索不可用")
            outcome = self._content.search(spec, sort_col, desc, offset, count)
        else:
            outcome = self._engine.search(spec, sort_col, desc, offset, count)
        counts = self._history.get_counts(r.full_path for r in outcome.rows)
        if counts:
            for row in outcome.rows:
                row.run_count = counts.get(row.full_path, 0)
        return outcome