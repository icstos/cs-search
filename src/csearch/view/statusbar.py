"""底部状态栏：左侧结果/选中统计，右侧引擎状态、耗时与明暗切换。

外观交给 cs-ui 的 ``ui.StatusBar``（高度 / 底色 / 顶边线 / 状态点 / 贴右动作区
都在组件里定死），本文件只负责**文案与语气**——「什么时候显示什么、是什么颜色」
是业务判断，不该沉到组件里。

状态用「小圆点 + 文字」表达（点给颜色、字给信息），比整行染色更克制：
一整条彩色状态栏在长会话里会持续抢注意力。
"""

from __future__ import annotations

import ui

from csearch.models.constants import MAX_LOADED, human_size
from csearch.view.theme import FS, FW, ICON, SP, danger, sym_padding, warning
from csearch.viewmodel.context import AppContext
from csearch.viewmodel.state import AppState


def _path_label(path: str) -> str:
    """状态栏展示用的短路径名（只取末级文件夹名；盘符根用全文）。"""
    trimmed = path.rstrip("\\")
    leaf = trimmed.rsplit("\\", 1)[-1] if "\\" in trimmed else trimmed
    return leaf or path


def _left_text(state: AppState) -> str:
    """左侧统计文案。"""
    if state.query.strip():
        loaded = len(state.results)
        if loaded < state.total:
            base = f"已加载 {loaded} / {state.total} 条"
        else:
            base = f"共 {state.total} 条结果"
        if state.total >= MAX_LOADED:
            base += f"（最多加载 {MAX_LOADED} 条）"
        if state.selected:
            base += f"，已选中 {len(state.selected)} 项"
        if state.path_filter:
            # 前置路径限定生效时明确标出来（否则用户只看到结果变少，不知道为何）
            base = f"限定路径 {_path_label(state.path_filter)} · {base}"
        return base
    return f"书签 {len(state.bookmarks)} 个 · 单击应用"


def _right_text(state: AppState) -> str:
    """右侧状态文案。"""
    if not state.engine_ok:
        return "索引服务不可用"
    if not state.engine_ready:
        if state.engine_action == "elevate":
            return "需要管理员权限"
        if state.engine_action == "retry":
            return "索引不可用"
        if 0.0 <= state.engine_progress <= 1.0:
            return f"索引构建中 {state.engine_progress * 100:.0f}%"
        return "索引构建中…"
    if state.searching:
        return "搜索中…"
    if state.query.strip():
        suffix = " · 内容" if state.scope == "content" else ""
        return f"耗时 {state.elapsed_ms:.0f} ms{suffix}"
    if state.scope == "content" and state.content_folders:
        content = state.content
        if content.building and 0.0 <= content.progress <= 1.0:
            return f"内容索引对齐中 {content.progress * 100:.0f}%"
        if content.ready:
            return (
                f"内容索引 · {content.docs:,} 文档 · "
                f"{human_size(content.size_bytes) or '0 B'}"
            )
    if state.engine_count:
        suffix = " · 只读" if state.engine_readonly else ""
        return f"NTFS 索引 · {state.engine_count:,} 项{suffix}"
    return "就绪"


def _tone(state: AppState) -> str:
    """状态点的语气：故障 / 进行中 / 正常 / 空闲。"""
    if not state.engine_ok:
        return "danger"
    if not state.engine_ready or state.searching or state.engine_readonly:
        return "warning"
    if (
        state.scope == "content"
        and state.content_folders
        and not state.content.ready
    ):
        return "warning"  # 内容索引还在对齐 / 出错
    if state.query.strip() or state.engine_count:
        return "success"
    return "neutral"


def _readonly_button(ctx: AppContext) -> ui.Control:
    """只读模式下的提权入口。

    为什么要在状态栏直接给按钮（改前先读）：非管理员拿不到卷句柄，读不了 USN，
    于是**新建的文件永远不会出现在结果里**。这不是崩溃，也没有报错，用户只会觉得
    「搜不到东西」。把这个事实变成一条可点的动作，比只在文档里写清楚有用得多。
    """
    return ui.TextButton(
        content="只读 · 提权刷新",
        tooltip="以管理员身份重启后即可实时同步「新建 / 改名 / 删除」的文件",
        style=ui.ButtonStyle(
            color=warning(),
            padding=sym_padding(SP["1"], SP["1"]),
            shape=ui.StadiumBorder(),
        ),
        on_click=lambda e: ctx.actions.relaunch_elevated(),
    )


def _theme_button(ctx: AppContext) -> ui.Control:
    """明暗切换：图标显示「点了会变成什么」，tooltip 说清当前状态。"""
    is_dark = ui.core.theme.current_mode() == "dark"
    return ui.IconButton(
        icon=ui.Icons.LIGHT_MODE if is_dark else ui.Icons.DARK_MODE,
        icon_size=ICON["sm"],
        icon_color=ui.Colors.ON_SURFACE_VARIANT,
        tooltip="切换到浅色主题" if is_dark else "切换到深色主题",
        on_click=lambda e: ctx.settings.toggle_theme(),
    )


@ui.component
def StatusBar(ctx: AppContext) -> ui.Control:
    state = ctx.state
    # 状态栏只由这几段派生值决定外观：直接以它们为依赖做整树记忆化，
    # 免去「任何 state 字段变化都重建一遍状态栏」的固定开销。
    left = _left_text(state)
    right = _right_text(state)
    tone = _tone(state)
    # 明暗切换要换按钮图标（☀/🌙），所以主题模式必须进依赖表，否则切过去图标不动。
    mode = state.theme_mode

    def _status_text() -> str | ui.Control:
        """故障态用危险色加粗：这是唯一需要「文字也跟着变色」的场合。

        其余状态都交给中性灰 —— 状态点已经说明了一切，再染文字就吵了。
        """
        if tone != "danger":
            return right
        return ui.Text(
            right,
            size=FS["small"],
            color=danger(),
            weight=FW["medium"],
            no_wrap=True,
        )

    def _build() -> ui.Control:
        actions = [_theme_button(ctx)]
        if state.engine_readonly:
            actions.insert(0, _readonly_button(ctx))
        return ui.StatusBar(
            summary=left,
            status=_status_text(),
            tone=tone,
            actions=actions,
        )

    return ui.use_memo(
        _build,
        [
            left,
            right,
            tone,
            mode,
            state.engine_readonly,
            state.scope,
            state.content_folders,
        ],
    )
