"""会话视图模型：应用初始化编排与后台事件桥消费循环。

- ``init``：拉起后台服务、探测引擎、加载书签、接线索引监听、启动即搜索；
- ``bridge_loop``：把后台线程事件翻译为对其它 ViewModel 的调用（GUI 全程在主线程）。
"""

from __future__ import annotations

import asyncio
import os
from typing import TYPE_CHECKING

from csearch.models.constants import (
    ELEVATED_ENV,
    INDEX_STATUS_TICK_MS,
    content_card_columns,
)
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
        #: 启动自动提权是否已评估过（只评估一次；配了关就只留手动入口）
        self._auto_elevate_tried = False
        #: 配置项 ``elevate_on_start``（init 时从配置回填：启动时只读是否自动提权重启）
        self._elevate_on_start = True

    # ------------------------------------------------------------------ 初始化
    async def init(self) -> None:
        """组件挂载后的一次性初始化（幂等性由调用方保证）。"""
        # 延迟校验窗口位置：多显示器布局变化时保存的坐标可能失效
        asyncio.create_task(self._ctx.window.ensure_on_screen_later())

        status = await self._s.session.start_background()
        self.apply_engine_status(status)
        config = self._s.config.load()
        self._elevate_on_start = config.elevate_on_start
        self.state.engine_version = self._s.search.version
        self.state.bookmarks = self._s.bookmarks.load()
        self.state.theme_mode = config.theme
        self.state.scrollbar_mode = config.scrollbar_mode
        self.state.scrollbar_width = config.scrollbar_width
        # 设置项从配置回填：实时搜索开关与排除列表（排除列表进 QuerySpec → 内核过滤）
        self.state.realtime_search = config.realtime_search
        self.state.exclude_folders = list(config.exclude_folders)
        # 内容搜索：文件夹 / 选项回填，并同步给内容引擎（引擎已按配置初始化，幂等）
        self.state.content_folders = list(config.content_folders)
        # 命中卡片网格：按当前窗口宽度算「一行几张卡片」（缩放时 columns.adapt 继续跟）
        try:
            self.state.card_columns = content_card_columns(
                self._s.window.logical_width()
            )
        except Exception:  # noqa: BLE001 —— 只影响卡片排布密度，失败用默认值
            pass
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
        #
        # 注意：**不能在这里判只读** —— 上面那个 ``status`` 是「引擎刚构造」那一刻的
        # 快照（索引还在后台加载，``ready`` 几乎必为 False），拿它判 ``engine_readonly``
        # 永远不成立，启动自动提权因此静默失效（只剩状态栏手动按钮）。现改到
        # ``watch_index``：轮询里真正看到「就绪 + 只读」时再触发（见 ``_maybe_auto_elevate``）。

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
        """把引擎状态快照落到 UI 状态（快照未变时零赋值、零重绘）。

        为什么逐字段比较（改前先读）：``@ui.observable`` 的赋值**没有去重**，写一个
        相同值也会通知订阅者重算；轮询每 600ms 无条件写 7 个字段，等于空闲时也在
        持续驱动界面整树重算。这里只写真正变了的字段（快照未变时零赋值、零通知）。

        只读模式（``ready`` 且 ``action == "elevate"``）会一次性提示用户：索引能搜，
        但不跟随文件系统变更 —— 新建的文件不会出现，除非以管理员重启。
        """
        state = self.state
        readonly = status.ready and status.action == "elevate"
        for field_name, value in (
            ("engine_ok", status.available),
            ("engine_ready", status.ready),
            ("engine_msg", status.message),
            ("engine_progress", status.progress),
            ("engine_action", status.action),
            ("engine_count", status.count),
            ("engine_readonly", readonly),
        ):
            if getattr(state, field_name) != value:
                setattr(state, field_name, value)
        if readonly and not self._readonly_hinted:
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
            # 纯内存快照读取（无 IO），不再每次轮询都往返线程池
            status = self._s.search.check_status_now()
            self.apply_engine_status(status)
            if status.ready and not was_ready:
                self._s.toast("索引已就绪，开始搜索")
                asyncio.create_task(self._ctx.search.run_search())
            was_ready = status.ready
            self.refresh_content_status()
            if self._maybe_auto_elevate(status):
                return

    def _maybe_auto_elevate(self, status: EngineStatus) -> bool:
        """启动自动提权：首次看到「索引就绪且只读」时按配置以管理员重启一次。

        为什么放轮询里而不放 ``init``（改前先读）：``init`` 拿到的状态快照是引擎刚
        构造那一刻的（索引还在后台加载，``ready=False``），在那里判「只读」永远不成立
        —— 「启动时自动提权重启一次」因此从没生效过。

        ``ELEVATED_ENV``：提权子进程带 ``--elevated`` 标记 → 计作「已试过」；若它仍只读
        （用户在 UAC 里点了取消），不能再次弹 UAC（否则无限循环）。

        Args:
            status: 本拍轮询到的引擎状态。

        Returns:
            True 表示已拉起提权重启（调用方应结束轮询：旧进程马上退出）。
        """
        if self._auto_elevate_tried:
            return False
        if self.state.elevating:  # 手动入口已拉起过（同一进程不再弹第二次 UAC）
            return False
        if not (status.ready and status.action == "elevate"):
            return False
        self._auto_elevate_tried = True
        if not self._elevate_on_start or os.environ.get(ELEVATED_ENV):
            return False
        if not self._s.files.relaunch_elevated():
            return False
        self.state.elevating = True
        self._s.toast("正在以管理员身份重启，以启用实时同步…")
        asyncio.create_task(self._ctx.window.quit())
        return True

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
