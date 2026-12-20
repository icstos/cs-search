"""键盘视图模型：页面级快捷键分发（搜索框 / 结果列表两种焦点域）。

事件已在 infra 层归一化为 ``KeyStroke``，本层不感知任何 UI 框架细节。
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from csearch.models.entities import KeyStroke
from csearch.models.enums import Focus

if TYPE_CHECKING:
    from csearch.viewmodel.context import AppContext

#: 对话框关闭后的「按键冷却期」（秒）：同一次 Enter 的页面事件可能晚于提交事件到达，
#: 冷却期内忽略页面快捷键，避免确认对话框后又把选中文件打开
_DIALOG_CLOSE_GRACE = 0.25


class KeyboardViewModel:
    """页面级快捷键路由。"""

    def __init__(self, ctx: AppContext) -> None:
        self._ctx = ctx
        self._s = ctx.services
        self.state = ctx.state

    async def handle(self, stroke: KeyStroke) -> None:
        key, ctrl = stroke.key, stroke.ctrl
        state = self.state
        selection, search, actions, menu = (
            self._ctx.selection,
            self._ctx.search,
            self._ctx.actions,
            self._ctx.menu,
        )

        # 模态对话框是键盘归属地：打开期间页面快捷键全部让位（否则 Delete 会删掉
        # 对话框背后的结果、Enter 确认后会接着把选中的文件打开——按键穿透）。
        # Esc 在这里统一关闭对话框（与桌面软件的取消习惯一致）。
        if state.dialog is not None:
            if key == "escape":
                state.dialog = None
            return
        if time.monotonic() - self._s.dialog_closed_at < _DIALOG_CLOSE_GRACE:
            return  # 对话框刚关：吞掉同一次按键的页面事件（防 Enter 穿透）

        match (ctrl, key):
            case (False, "f5"):
                await search.run_search(keep_selection=True)
            case (True, "d"):
                await actions.copy_paths()
            case (True, "e"):
                await actions.reveal_selected()
            case (True, "a"):
                state.selected, state.anchor = set(range(len(state.results))), 0
            case (True, "c") if state.focus == Focus.LIST:
                await actions.copy_files()  # 复制文件对象（搜索框里 Ctrl+C 仍拷文字）
            case (True, "x") if state.focus == Focus.LIST:
                await actions.cut_files()
            case (False, "f2") if state.focus == Focus.LIST:
                actions.request_rename(selection.lead_index())
            case (False, "escape") if state.menu_kind is not None:
                menu.close()  # 右键菜单优先被 Esc 关掉，避免误清空搜索框
            case (False, "escape") if state.focus == Focus.LIST:
                selection.focus_search()
            case (False, "escape"):
                # 与清空输入框一致：同步清空结果，避免书签/结果切换时重挂载旧列表造成首键卡顿
                search.set_query("", run=False)
                selection.focus_search()
            case (False, "arrowdown") if state.focus == Focus.SEARCH and state.results:
                state.selected, state.anchor = {0}, 0
                selection.focus_list()
            case (False, "arrowdown") if state.focus == Focus.LIST:
                selection.move_selection(1)
            case (False, "arrowup") if state.focus == Focus.LIST:
                selection.move_selection(-1)
            case (False, "enter") if state.focus == Focus.LIST:
                await actions.open_selected()
            case (False, "delete") if state.focus == Focus.LIST:
                await actions.delete_selected()
            case (False, "pageup") if state.focus == Focus.LIST:
                await search.scroll_results(-500)
            case (False, "pagedown") if state.focus == Focus.LIST:
                await search.scroll_results(500)
            case (False, "home") if state.focus == Focus.LIST:
                await search.scroll_results(row=0)
            case (False, "end") if state.focus == Focus.LIST:
                await search.scroll_results(row=max(0, len(state.results) - 1))
