"""会话视图模型：应用初始化编排与后台事件桥消费循环。

- ``init``：拉起后台服务、探测引擎、加载书签、接线索引监听、启动即搜索；
- ``bridge_loop``：把后台线程事件翻译为对其它 ViewModel 的调用（GUI 全程在主线程）。
"""

from __future__ import annotations

import asyncio
import os
from typing import TYPE_CHECKING

from csearch.models.constants import ELEVATED_ENV, INDEX_STATUS_TICK_MS
from csearch.models.entities import EngineStatus
from csearch.models.enums import BridgeEventType

if TYPE_CHECKING:
    from csearch.viewmodel.context import AppContext

#: 启动即搜索：设置该环境变量可在启动时自动执行一次搜索（默认展示书签面板）
INIT_QUERY_ENV = "CSEARCH_QUERY"


class SessionViewModel:
    """应用会话编排（初始化 + 事件桥）。"""

    def __init__(self, ctx: AppContext) -> None:
        self._ctx = ctx
        self._s = ctx.services
        self.state = ctx.state
        #: 只读模式的提示只弹一次，避免每次状态轮询都打扰
        self._readonly_hinted = False

    # ------------------------------------------------------------------ 初始化
    async def init(self) -> None:
        """组件挂载后的一次性初始化（幂等性由调用方保证）。"""
        # 延迟校验窗口位置：多显示器布局变化时保存的坐标可能失效
        asyncio.create_task(self._ctx.window.ensure_on_screen_later())

        status = await self._s.session.start_background()
        self.apply_engine_status(status)
        config = self._s.config.load()
        self.state.engine_version = self._s.search.version
        self.state.bookmarks = self._s.bookmarks.load()
        self.state.theme_mode = config.theme
        # 设置项从配置回填：实时搜索开关与排除列表（排除列表进 QuerySpec → 内核过滤）
        self.state.realtime_search = config.realtime_search
        self.state.exclude_folders = list(config.exclude_folders)
        # 内容搜索：文件夹 / 选项回填，并同步给内容引擎（引擎已按配置初始化，幂等）
        self.state.content_folders = list(config.content_folders)
        self.state.content_max_file_mb = config.content_max_file_mb
        self.state.content_flush_seconds = config.content_flush_seconds
        self.state.content_max_mb_text = str(config.content_max_file_mb)
        self.state.content_flush_text = str(config.content_flush_seconds)
        if self._s.content is not None:
            self._s.content.configure(
                tuple(self.state.content_folders),
                max_file_mb=config.content_max_file_mb,
                flush_seconds=config.content_flush_seconds,
            )
            self.state.content = self._s.content.status_now()

        # 只读模式（有索引但拿不到卷句柄）→ **主动以管理员重启一次**。
        #
        # 为什么必须在启动时做（改前先读）：读不了 USN 就意味着索引永远停在落盘时刻，
        # 用户新建/改名/删除的文件都不会出现 —— 而界面既不报错也不提示，用户只会
        # 认为「搜索坏了」。这是本软件在普通权限下最容易被当成 BUG 的行为。
        # ``ELEVATED_ENV`` 防止「用户点了 UAC 的取消 → 重启后仍非管理员 → 再弹」的死循环。
        already_tried = bool(os.environ.get(ELEVATED_ENV))
        if (
            self.state.engine_readonly
            and config.elevate_on_start
            and not already_tried
            and self._s.files.relaunch_elevated()
        ):
            self._s.toast("正在以管理员身份重启，以启用实时同步…")
            asyncio.create_task(self._ctx.window.quit())
            return

        # 索引构建是后台线程：这里常驻轮询进度，直到就绪（就绪后降为低频刷新计数）。
        asyncio.create_task(self.watch_index())

        # 启动即搜索（环境变量 CSEARCH_QUERY；默认空 = 展示书签面板）
        init_query = os.environ.get(INIT_QUERY_ENV, "").strip()
        if init_query:
            self._ctx.search.set_query(init_query, run=False)  # 程序化回填搜索框
        if status.ready:
            await self._ctx.search.run_search()

    # ------------------------------------------------------------------ 索引状态
    def apply_engine_status(self, status: EngineStatus) -> None:
        """把引擎状态快照落到 UI 状态（字段整体替换触发状态栏/结果区重绘）。

        只读模式（``ready`` 且 ``action == "elevate"``）会一次性提示用户：索引能搜，
        但不跟随文件系统变更 —— 新建的文件不会出现，除非以管理员重启。
        """
        self.state.engine_ok = status.available
        self.state.engine_ready = status.ready
        self.state.engine_msg = status.message
        self.state.engine_progress = status.progress
        self.state.engine_action = status.action
        self.state.engine_count = status.count
        self.state.engine_readonly = status.ready and status.action == "elevate"
        if self.state.engine_readonly and not self._readonly_hinted:
            self._readonly_hinted = True
            self._s.toast("索引为只读模式：新建的文件不会自动出现，点状态栏可提权重启")

    async def watch_index(self) -> None:
        """轮询索引构建进度；就绪的那一刻补一次搜索。

        注意必须**无条件**补一次：索引就绪前那次查询会被内核以「尚未就绪」直接跳过
        （不报错），此时搜索框可能是空的 —— 只给「有输入才搜」补一次的话，空搜索框
        会永远停在「共 0 个结果」。首次全量建库要几秒，这个空窗一定会被用户看到。
        """
        was_ready = self.state.engine_ready
        while not self.state.quitting:
            await asyncio.sleep(INDEX_STATUS_TICK_MS / 1000)
            status = await self._s.search.check_status()
            self.apply_engine_status(status)
            if status.ready and not was_ready:
                self._s.toast("索引已就绪，开始搜索")
                asyncio.create_task(self._ctx.search.run_search())
            was_ready = status.ready
            self.refresh_content_status()

    def refresh_content_status(self) -> None:
        """轮询内容索引状态（纯内存读）：变了才回写状态；刚就绪且有输入 → 补一次搜索。

        为什么就绪后要补搜索：内容对齐（首次建库 / 范围变更 / 重建）期间，内容模式的
        查询会在 ``content_searchable()`` 处直接返回（界面展示构建卡片）；对齐完了
        必须替用户把那次搜索补上，否则得手动重新输入。
        """
        service = self._s.content
        if service is None:
            return
        previous = self.state.content
        current = service.status_now()
        if current == previous:
            return
        self.state.content = current
        if current.ready and not previous.ready and self.state.scope == "content":
            self._s.toast(f"内容索引已就绪：{current.docs:,} 个文档")
            if self.state.query.strip():
                asyncio.create_task(self._ctx.search.run_search())

    # ------------------------------------------------------------------ 事件桥
    async def bridge_loop(self) -> None:
        """后台线程事件 → 主线程 GUI 操作的统一分发循环。"""
        while True:
            event = await self._s.bus.next()
            match event.get("type"):
                case BridgeEventType.TOGGLE:
                    await self._ctx.window.toggle()
                case BridgeEventType.SHOW:
                    await self._ctx.window.show()
                case BridgeEventType.HIDE:
                    self._ctx.window.hide()
                case BridgeEventType.QUIT:
                    await self._ctx.window.quit()
                    return
                case BridgeEventType.WHEEL:
                    await self._ctx.search.scroll_results(int(event.get("delta", 0) or 0))
