"""结果列表：表头（可拖拽列宽 / 点击排序）+ 虚拟 ListView + 右键菜单 + 空态。

本层零业务逻辑：行组件由 ``ctx.state`` 派生，交互转发给 ViewModel。

视觉基线（cs-ui / M3）：列表是一块平整的内容面 —— 没有斑马纹，靠「选中态」
承担位置反馈（与资源管理器的桌面直觉一致）；表头用一层稍高的
容器色与列表区分，列宽分隔条只在悬停/拖拽时浮现。

性能设计（这是本文件最需要维护的部分，改前务必先读）：

flet 的 ``Observable`` 通知是**对象级**的——``state`` 上任何字段变化都会让所有引用
它的组件重排。而 diff（``flet.controls.object_patch``）对列表项**没有同一性短路**：
``_compare_lists`` 会无条件对每一对元素走一遍 ``_compare_dataclasses``。所以「整批行
一起重建」是这里的头号性能陷阱——实测 400 行规模下，点一下选中就要 ~105ms。

两层记忆化把它压下去：

1. **行控件缓存**（``_build_rows``）：行的有效输入只有「行号 / 条目 / 运行次数 /
   是否选中 / 各列宽度 / 主题模式 / 搜索范围 / 该文档卡片是否展开 / 每行卡片数」——
   任一不变就复用上一次那个**同一个控件对象**。于是点击选中、展开某篇的卡片
   都只新建被改动的 1~2 项，而不是 200 项（内容模式一项 = 文件行 + 命中卡片网格）；
   每张卡片只用 2 个控件（Container + 一个多 span 的 Text），不挂自己的手势。
2. **整树记忆化**（``Results`` 里的第二个 ``use_memo``）：把返回给上层的整棵树缓存住。
   ``Component.update`` 是以 ``{"_b": <根控件>}`` 形式做 diff 的，这是个**单子字段的
   dataclass 字段**——会命中 diff 里的同一性短路，于是与结果列表无关的状态变化
   （hover 列分隔条、滚动位置之类）几乎是零开销。
"""

from __future__ import annotations

import asyncio
from typing import Any

import ui

from csearch.models.constants import (
    RESULT_LIST_PAD_Y,
    CONTENT_CARD_BOTTOM_GAP,
    CONTENT_CARD_GAP,
    CONTENT_CARD_HEIGHT,
    CONTENT_CARD_INSET,
    CONTENT_CARD_TOP_GAP,
    CONTENT_CARD_WIDTH,
    DEFAULT_COL_WIDTHS,
    HEADER_HEIGHT,
    ROW_HEIGHT,
    columns_for,
    content_cards_visible,
    content_toggle_label,
    scrollbar_spec,
)
from csearch.models.entities import MatchCard, ResultItem
from csearch.view.bookmarks import BookmarksPanel
from csearch.view.events import hover_entered, pointer_dx, pointer_position
from csearch.view.icons import icon_for
from csearch.view.scroller import results_list_ref
from csearch.view.theme import (
    ACCENT,
    ACCENT_BG,
    ALIGNMENT,
    BORDER,
    CARD_BG,
    CARD_BORDER,
    CARD_ON_SELECTED_BG,
    CARD_ON_SELECTED_BORDER,
    FAINT,
    FS,
    FW,
    HEADER,
    ICON,
    ON_SELECTED,
    RAD,
    SELECTED_BG,
    SP,
    SUB_ON_SELECTED,
    SURFACE,
    TEXT,
    TEXT_ALIGN,
    TEXT_SUB,
    TRACK,
    danger,
    radius_all,
    success,
    sym_padding,
)
from csearch.viewmodel.context import AppContext
from csearch.viewmodel.state import AppState

# --------------------------------------------------------------------- 行控件缓存
# 键 = (行号, id(条目), 运行次数, 是否选中, 各列宽度, 主题模式, 搜索范围,
#       该文档是否已展开全部卡片, 每行卡片数)；值 = (条目, 控件)
# 值里持有条目强引用：既保证 id() 不会被回收后复用，也保证「同一条目」可校验。
_row_cache: dict[tuple, tuple[ResultItem, ui.Control]] = {}


def _widths_key(state: AppState) -> tuple[int, ...]:
    """当前生效的列宽（拖拽期间用低频快照，松手后对齐最终宽度）。

    按当前搜索范围的列集取：内容范围是「名称 | 路径 | 大小 | 修改时间 | 相关度」
    （无「次数」列；正文命中在文件行下方的卡片区，不占列）。宽度元组同时充当行
    缓存键的一部分，长度不同天然不会串缓存（两套列共享同一个 col_widths 字典）。
    """
    widths = state.row_width_snap or state.col_widths
    return tuple(
        widths.get(col, DEFAULT_COL_WIDTHS.get(col, 100))
        for col, _, _ in columns_for(state.scope)
    )


def _mode_key() -> str:
    """当前实际生效的明暗模式。

    必须进缓存键：个别颜色（运行次数用 ``success`` 语义色）是按模式取值的
    ``#RRGGBB``，不会随 Flutter 的 ColorScheme 自动重解析。少了这一项，
    切主题后已有的行会停在旧模式的绿色上。
    """
    return ui.current_mode()


def _result_scrollbar(state: AppState) -> ui.Scrollbar | None:
    """由设置派生 ListView 的 ``scroll`` 参数（隐藏模式返回 None）。

    参数表统一由 ``scrollbar_spec`` 换算；配色与边距由页面主题
    （``ui_theme.apply_page_theme``）统一注入。
    """
    spec = scrollbar_spec(state.scrollbar_mode, state.scrollbar_width)
    if not spec.visible:
        return None
    return ui.Scrollbar(
        thumb_visibility=spec.thumb_visibility,
        track_visibility=spec.track_visibility,
        thickness=spec.thickness,
        radius=spec.radius,
        interactive=spec.interactive,
    )


def _clear_row_cache() -> None:
    """清空行缓存（这些行已不在树上，绝不能在下一次渲染里被复用）。"""
    if _row_cache:
        _row_cache.clear()


def _build_rows(ctx: AppContext, widths: tuple[int, ...]) -> list[ui.Control]:
    """构建/复用结果行：只新建输入真正变化的行，其余复用同一控件对象。

    严格淘汰：本次渲染结束后缓存里只剩下**确实在树上**的条目。这样被移出列表的行
    控件会立刻失去引用，绝不可能被之后某次渲染复用一个已卸载的控件。
    """
    state = ctx.state
    selected = state.selected
    mode = _mode_key()
    scope = state.scope
    expanded_paths = state.expanded_matches
    card_columns = state.card_columns
    used: dict[tuple, tuple[ResultItem, ui.Control]] = {}
    rows: list[ui.Control] = []

    for index, item in enumerate(state.results):
        key = (
            index,
            id(item),
            item.run_count,
            index in selected,
            widths,
            mode,
            scope,
            # 下面两项只对内容模式有意义（文件名模式下恒为 False / 无关）：
            # 某篇「展开全部」→ 只有它那一项重建成更多卡片，其余行全部复用。
            item.full_path in expanded_paths,
            card_columns,
        )
        cached = _row_cache.get(key)
        if cached is not None:
            used[key] = cached
            rows.append(cached[1])
            continue
        control = (
            _build_content_row(ctx, item, index)
            if scope == "content"
            else _build_row(ctx, item, index)
        )
        used[key] = (item, control)
        rows.append(control)

    _row_cache.clear()
    _row_cache.update(used)
    return rows


# --------------------------------------------------------------------- 单行
def _cell_content(
    item: ResultItem, col: str, align: int, primary: str, secondary: str
) -> ui.Control:
    """单元格内容：输入（条目 / 列键 / 对齐 / 两档语义色）→ 控件，无状态纯函数。"""
    if col == "name":
        icon_name, icon_color = icon_for(item.name, item.is_folder)
        return ui.Row(
            spacing=SP["2"],
            controls=[
                ui.Icon(icon_name, size=ICON["md"], color=icon_color),
                ui.Text(
                    item.name,
                    size=FS["body"],
                    color=primary,
                    no_wrap=True,
                    expand=True,
                    overflow=ui.TextOverflow.ELLIPSIS,
                ),
            ],
        )
    if col == "path":
        return ui.Text(
            item.path,
            size=FS["small"],
            color=secondary,
            no_wrap=True,
            overflow=ui.TextOverflow.ELLIPSIS,
        )
    if col == "size":
        return ui.Text(
            item.size_str,
            size=FS["small"],
            color=secondary,
            text_align=TEXT_ALIGN[align],
            no_wrap=True,
        )
    if col == "mtime":
        return ui.Text(
            item.date_str,
            size=FS["small"],
            color=secondary,
            text_align=TEXT_ALIGN[align],
            no_wrap=True,
        )
    if col == "rel":
        # 相关度分量：命中词数 · 命中处数（处数 = 下方卡片数，与展开 / 折叠无关；
        # 文件读不了（卡片为空）时退回索引里的词频）
        hits = len(item.matches) or item.tf
        return ui.Text(
            f"{item.matched} 词 · {hits} 处" if item.matched else "",
            size=FS["small"],
            color=secondary,
            text_align=TEXT_ALIGN[align],
            no_wrap=True,
        )
    return ui.Text(  # run_count
        str(item.run_count) if item.run_count else "",
        size=FS["small"],
        color=success() if item.run_count else FAINT,
        weight=FW["semibold"] if item.run_count else FW["regular"],
        text_align=TEXT_ALIGN[align],
        no_wrap=True,
    )


def _row_cells(
    ctx: AppContext, item: ResultItem, index: int, selected: bool
) -> list[ui.Control]:
    """文件行的各列单元格（仅「路径」列自带手势，其余列的手势交行外层统一接）。

    手势分层（实测结论，改动前先读）：
    - 只有「路径」列单独挂 ``GestureDetector``：它在双击时走「打开所在文件夹」，
      需要拿到「点在哪一列」；内层声明的手势由内层处理；
    - 其余列的单击 / 双击与行右侧空白区同义（选中 / 打开条目），由行外层的
      ``GestureDetector`` 接即可 —— 每行少 5 层控件（200 行少 1000 个控件，
      首次出结果的冷构建 116ms → ~85ms）；
    - 右键菜单（外层 ``on_secondary_tap_down``）与选中底色不受影响。
    """
    widths = ctx.state.row_width_snap or ctx.state.col_widths
    primary = ON_SELECTED if selected else TEXT
    secondary = SUB_ON_SELECTED if selected else TEXT_SUB
    cells: list[ui.Control] = []
    for col, _title, align in columns_for(ctx.state.scope):
        width = widths.get(col, DEFAULT_COL_WIDTHS.get(col, 100))
        # 显式宽度：Column/Row 的松约束下不给宽度会收缩到内容尺寸，可点区域随之缩水
        cell: ui.Control = ui.Container(
            width=width,
            padding=sym_padding(SP["2"], SP["1"]),
            alignment=ALIGNMENT[align],
            content=_cell_content(item, col, align, primary, secondary),
        )
        if col == "path":
            cell = ui.GestureDetector(
                mouse_cursor=ui.MouseCursor.CLICK,
                on_tap=lambda e: ctx.selection.on_row_click(index, "path"),
                content=cell,
            )
        cells.append(cell)
    return cells


def _build_row(ctx: AppContext, item: ResultItem, index: int) -> ui.Control:
    """构建文件名搜索的单行控件（普通函数，由 _build_rows 按需调用）。

    选中态 / 列宽的变化通过 _build_rows 的缓存键驱动单行重建，不再整批重建，
    因此这里可以放心地按「当前状态」直接构建。

    手势分层（实测结论，改动前请先读）：
    - 只有「路径」列自己挂 GestureDetector —— 内层声明的手势由内层处理，因此
      双击能拿到「点在路径列」→ 走「打开所在文件夹」；其余列不挂内层手势，
      由外层的 ``on_tap`` 统一接（与行空白区同义：选中 / 双击打开条目）；
    - 外层 GestureDetector 声明 ``on_secondary_tap_down``（右键菜单）与 ``on_tap``
      （兜底选中 / 双击），并负责整个行的点击鼠标指针样式；
    - 同一控件上 ``on_tap`` + ``on_double_tap`` 互斥会拖慢单击响应，故双击在
      ``on_row_click`` 里用手动时间窗判定。
    """
    selected = index in ctx.state.selected
    return ui.GestureDetector(
        mouse_cursor=ui.MouseCursor.CLICK,
        on_tap=lambda e: ctx.selection.on_row_click(index),
        on_secondary_tap_down=lambda e: ctx.menu.open_row(index, *pointer_position(e)),
        content=ui.Container(
            height=ROW_HEIGHT,
            bgcolor=SELECTED_BG if selected else ui.Colors.TRANSPARENT,
            content=ui.Row(spacing=0, controls=_row_cells(ctx, item, index, selected)),
        ),
    )


# --------------------------------------------------------------------- 内容搜索：两行式结果
def _build_content_row(ctx: AppContext, item: ResultItem, index: int) -> ui.Control:
    """内容搜索结果的一项（两行）：第一行文件（表格列），第二行命中卡片网格。

    整块（文件行 + 卡片区）用同一个选中底色与手势：选中的是「这个文件」，卡片上
    单击 / 双击与文件行同义（双击打开文件，右键菜单也作用于这个文件）。
    """
    state = ctx.state
    selected = index in state.selected
    controls: list[ui.Control] = [
        ui.Container(
            height=ROW_HEIGHT,
            content=ui.Row(spacing=0, controls=_row_cells(ctx, item, index, selected)),
        )
    ]
    if item.matches:
        controls.append(_match_cards(ctx, item, index, selected))
    return ui.GestureDetector(
        mouse_cursor=ui.MouseCursor.CLICK,
        on_tap=lambda e: ctx.selection.on_row_click(index),
        on_secondary_tap_down=lambda e: ctx.menu.open_row(index, *pointer_position(e)),
        content=ui.Container(
            bgcolor=SELECTED_BG if selected else ui.Colors.TRANSPARENT,
            content=ui.Column(spacing=0, controls=controls),
        ),
    )


def _match_cards(
    ctx: AppContext, item: ResultItem, index: int, selected: bool
) -> ui.Control:
    """命中卡片区：每命中一处一张卡，按 ``state.card_columns`` 排成定宽网格。

    折叠时只摆前 ``CONTENT_CARD_PREVIEW`` 张，剩余（含「展开全部」胶囊）靠点击
    展开 —— 一篇文档命中几十处时（比如搜「测试」），全部铺开会把列表撑得没法看。
    网格行数与 ``content_item_height`` 严格一致（定宽定高 + 同间距常量）。
    """
    state = ctx.state
    expanded = item.full_path in state.expanded_matches
    total = len(item.matches)
    cells: list[ui.Control] = [
        _match_card(card, selected)
        for card in item.matches[: content_cards_visible(total, expanded)]
    ]
    label = content_toggle_label(total, expanded)
    if label:
        cells.append(_match_toggle(ctx, index, label, expanded, selected))
    per_line = max(1, state.card_columns)
    rows = [
        ui.Row(spacing=CONTENT_CARD_GAP, controls=cells[i : i + per_line])
        for i in range(0, len(cells), per_line)
    ]
    return ui.Container(
        padding=ui.Padding(
            CONTENT_CARD_INSET,
            CONTENT_CARD_TOP_GAP,
            CONTENT_CARD_INSET,
            CONTENT_CARD_BOTTOM_GAP,
        ),
        content=ui.Column(spacing=CONTENT_CARD_GAP, controls=rows),
    )


def _match_card(card: MatchCard, selected: bool) -> ui.Control:
    """一张命中卡片：行号 + 上下文片段（命中词主色加粗），悬停看完整片段。

    卡片本身不挂手势 —— 它在外层的行手势范围内，点卡片 = 点这一行（选中 / 双击
    打开 / 右键菜单都走同一套），而且每卡少两层控件（200 篇×多卡时这笔开销不小）。
    行号与片段合成**一个** Text（不同样式的 TextSpan）——比「徽标 Text + 片段 Text」
    再省一个控件，且行号与片段永远基线对齐；flet 1.2 已修好 ``Text(spans=...)``
    在 ``max_lines`` 处的省略号，单行卡片末尾能正常收省略号，不会按字硬裁。
    """
    accent = ON_SELECTED if selected else ACCENT
    secondary = SUB_ON_SELECTED if selected else TEXT_SUB
    return ui.Container(
        width=CONTENT_CARD_WIDTH,
        height=CONTENT_CARD_HEIGHT,
        bgcolor=CARD_ON_SELECTED_BG if selected else CARD_BG,
        border=ui.Border.all(
            side=ui.BorderSide(1, CARD_ON_SELECTED_BORDER if selected else CARD_BORDER)
        ),
        border_radius=radius_all(RAD["sm"]),
        padding=sym_padding(SP["2"], 0),
        alignment=ALIGNMENT[-1],
        tooltip=f"第 {card.line} 行 · {card.text}",
        content=ui.Text(
            spans=[
                ui.TextSpan(
                    f"L{card.line}  ",
                    style=ui.TextStyle(
                        size=FS["caption"], color=accent, weight=FW["semibold"]
                    ),
                ),
                ui.TextSpan(card.before),
                ui.TextSpan(
                    card.hit,
                    style=ui.TextStyle(color=accent, weight=FW["semibold"]),
                ),
                ui.TextSpan(card.after),
            ],
            size=FS["small"],
            color=secondary,
            no_wrap=True,
            max_lines=1,
            overflow=ui.TextOverflow.ELLIPSIS,
        ),
    )


def _match_toggle(
    ctx: AppContext, index: int, label: str, expanded: bool, selected: bool
) -> ui.Control:
    """卡片区末尾的「展开全部 N 处 / 收起」胶囊：点它才摆出这篇文档的全部卡片。"""
    accent = ON_SELECTED if selected else ACCENT
    return ui.GestureDetector(
        mouse_cursor=ui.MouseCursor.CLICK,
        on_tap=lambda e: ctx.search.toggle_matches(index),
        content=ui.Container(
            height=CONTENT_CARD_HEIGHT,
            padding=sym_padding(SP["3"], 0),
            bgcolor=CARD_ON_SELECTED_BG if selected else ACCENT_BG,
            border_radius=radius_all(RAD["full"]),
            alignment=ALIGNMENT[0],
            tooltip="展开这篇文档的全部命中" if not expanded else "收起，只看前几处命中",
            content=ui.Row(
                spacing=SP["1"],
                vertical_alignment=ui.CrossAxisAlignment.CENTER,
                controls=[
                    ui.Icon(
                        ui.Icons.EXPAND_LESS if expanded else ui.Icons.EXPAND_MORE,
                        size=ICON["md"],
                        color=accent,
                    ),
                    ui.Text(
                        label,
                        size=FS["small"],
                        color=accent,
                        weight=FW["semibold"],
                        no_wrap=True,
                    ),
                ],
            ),
        ),
    )


# --------------------------------------------------------------------- 表头
def _header_cell(ctx: AppContext, col: str, title: str, width: int) -> ui.Control:
    state = ctx.state
    active = state.sort_col == col
    arrow = ""
    if active:
        arrow = " ▲" if not state.sort_desc else " ▼"
    return ui.GestureDetector(
        on_tap=lambda e: ctx.search.on_sort(col),
        mouse_cursor=ui.MouseCursor.CLICK,
        content=ui.Container(
            width=width,
            padding=sym_padding(SP["2"], SP["1"]),
            content=ui.Text(
                f"{title}{arrow}",
                size=FS["small"],
                weight=FW["semibold"],
                color=ACCENT if active else TEXT_SUB,
                no_wrap=True,
            ),
        ),
    )


def _separator(ctx: AppContext, col: str) -> ui.Control:
    """列分隔条：外层水平拖拽手势 + 内层按下轮询（双通道兜底）。"""
    state = ctx.state
    active = state.drag_col == col or state.hover_col == col
    bar = ui.Container(
        width=10,
        content=ui.Row(
            alignment=ui.MainAxisAlignment.CENTER,
            controls=[
                ui.Container(
                    width=2,
                    expand=True,
                    bgcolor=TRACK if active else ui.Colors.TRANSPARENT,
                    border_radius=radius_all(1),
                )
            ],
        ),
    )
    inner = ui.GestureDetector(
        content=bar,
        mouse_cursor=ui.MouseCursor.RESIZE_COLUMN,
        on_tap_down=lambda e: asyncio.create_task(ctx.columns.start_drag(col)),
    )
    return ui.GestureDetector(
        content=inner,
        on_horizontal_drag_start=lambda e: ctx.columns.start_drag_gesture(
            col, pointer_dx(e)
        ),
        on_horizontal_drag_update=lambda e: ctx.columns.update_drag_gesture(
            col, pointer_dx(e)
        ),
        on_horizontal_drag_end=lambda e: ctx.columns.end_drag_gesture(),
        on_hover=lambda e: ctx.columns.set_hover(col if hover_entered(e) else None),
    )


def _table_header(ctx: AppContext) -> ui.Control:
    state = ctx.state
    columns = columns_for(state.scope)
    cells: list[ui.Control] = []
    for col, title, _align in columns:
        width = state.col_widths.get(col, DEFAULT_COL_WIDTHS.get(col, 100))
        cells.append(_header_cell(ctx, col, title, width))
        cells.append(_separator(ctx, col))
    total = sum(
        state.col_widths.get(c, DEFAULT_COL_WIDTHS.get(c, 100)) for c, _, _ in columns
    )
    return ui.Container(
        height=HEADER_HEIGHT,
        bgcolor=HEADER,
        border=ui.Border(bottom=ui.BorderSide(1, BORDER)),
        content=ui.Row(spacing=0, width=total + 40, controls=cells),
    )


# --------------------------------------------------------------------- 空态
def _engine_down_card(ctx: AppContext) -> ui.Control:
    """引擎故障页：图标 + 说明 + 重试，整块居中。"""
    return ui.Container(
        expand=True,
        bgcolor=SURFACE,
        alignment=ui.Alignment(0, 0),
        content=ui.Column(
            alignment=ui.MainAxisAlignment.CENTER,
            horizontal_alignment=ui.CrossAxisAlignment.CENTER,
            spacing=SP["3"],
            controls=[
                ui.Icon(
                    ui.Icons.DESKTOP_ACCESS_DISABLED_OUTLINED,
                    size=ICON["3xl"],
                    color=danger(),
                ),
                ui.Text(
                    "索引服务不可用",
                    size=FS["title"],
                    weight=FW["semibold"],
                    color=TEXT,
                ),
                ui.Text(
                    ctx.state.engine_msg or "请重试初始化索引",
                    size=FS["body"],
                    color=TEXT_SUB,
                ),
                ui.FilledButton(
                    "重试",
                    icon=ui.Icons.REFRESH,
                    on_click=lambda e: ctx.actions.retry_index(),
                ),
            ],
        ),
    )


def _indexing_card(ctx: AppContext) -> ui.Control:
    """索引未就绪：构建进度 / 提权引导 / 失败重试。"""
    state = ctx.state
    need_admin = state.engine_action == "elevate"
    failed = state.engine_action == "retry"
    progress = state.engine_progress
    if failed:
        title, icon, tone = "索引暂不可用", ui.Icons.ERROR_OUTLINE, danger()
        hint = state.engine_msg or "请检查源索引是否可读，然后重试"
    elif need_admin:
        title, icon, tone = "需要管理员权限", ui.Icons.ADMIN_PANEL_SETTINGS_OUTLINED, danger()
        hint = state.engine_msg or "MFT 枚举与 USN 增量需要访问卷句柄"
    else:
        title, icon, tone = "正在建立 NTFS 索引", ui.Icons.HOURGLASS_TOP, ACCENT
        hint = state.engine_msg or "首次建库需要一点时间"
    controls: list[ui.Control] = [
        ui.Icon(icon, size=ICON["3xl"], color=tone),
        ui.Text(title, size=FS["title"], weight=FW["semibold"], color=TEXT),
        ui.Text(hint, size=FS["body"], color=TEXT_SUB),
    ]
    if not (need_admin or failed) and 0.0 <= progress <= 1.0:
        controls.append(
            ui.Container(
                width=280,
                content=ui.ProgressBar(
                    progress=progress, height=4, bar_height=4, color=ACCENT
                ),
            )
        )
    if failed:
        label, button_icon, handler = "重试", ui.Icons.REFRESH, ctx.actions.retry_index
    elif need_admin:
        label, button_icon, handler = (
            "以管理员身份重启",
            ui.Icons.SHIELD_OUTLINED,
            ctx.actions.relaunch_elevated,
        )
    else:
        label, button_icon, handler = "重新初始化", ui.Icons.REFRESH, ctx.actions.retry_index
    controls.append(ui.FilledButton(label, icon=button_icon, on_click=lambda e: handler()))
    return ui.Container(
        expand=True,
        bgcolor=SURFACE,
        alignment=ui.Alignment(0, 0),
        content=ui.Column(
            alignment=ui.MainAxisAlignment.CENTER,
            horizontal_alignment=ui.CrossAxisAlignment.CENTER,
            spacing=SP["3"],
            controls=controls,
        ),
    )


def _empty_hint(scope: str, path_filter: str = "") -> ui.Control:
    """搜到 0 条：走 cs-ui 的整块空态，图标底座 + 主文 + 下一步提示。"""
    if path_filter:
        if scope == "content":
            return ui.empty_block(
                "该路径下没有匹配的文档内容",
                hint=(
                    "确认路径存在且已加入内容搜索文件夹，或去掉开头的路径限定；"
                    "路径带空格时用双引号包住"
                ),
                icon=ui.Icons.SEARCH_OFF,
                height=None,  # 由 Stack 撑开，居中
            )
        return ui.empty_block(
            "该路径下没有匹配的文件",
            hint="确认路径存在，或去掉开头的路径限定；含空格的路径请用双引号包住",
            icon=ui.Icons.SEARCH_OFF,
            height=None,  # 由 Stack 撑开，居中
        )
    if scope == "content":
        return ui.empty_block(
            "没有匹配的文档内容",
            hint="换个关键词试试；多个词需同时包含，用 OR 表示任一包含",
            icon=ui.Icons.SEARCH_OFF,
            height=None,  # 由 Stack 撑开，居中
        )
    return ui.empty_block(
        "没有匹配的文件",
        hint="换个更短的关键词，或放宽筛选条件",
        icon=ui.Icons.SEARCH_OFF,
        height=None,  # 由 Stack 撑开，居中
    )


def _content_card(
    title: str, hint: str, icon: str, tone: str, actions: list[ui.Control] | None = None, progress: float = -1.0
) -> ui.Control:
    """内容搜索的整块状态卡片（未设置 / 构建中 / 出错）：图标 + 主文 + 提示 + 可选进度/动作。"""
    controls: list[ui.Control] = [
        ui.Icon(icon, size=ICON["3xl"], color=tone),
        ui.Text(title, size=FS["title"], weight=FW["semibold"], color=TEXT),
        ui.Text(hint, size=FS["body"], color=TEXT_SUB),
    ]
    if 0.0 <= progress <= 1.0:
        controls.append(
            ui.Container(
                width=280,
                content=ui.ProgressBar(
                    progress=progress, height=4, bar_height=4, color=ACCENT
                ),
            )
        )
    if actions:
        controls.append(
            ui.Row(alignment=ui.MainAxisAlignment.CENTER, controls=actions)
        )
    return ui.Container(
        expand=True,
        bgcolor=SURFACE,
        alignment=ui.Alignment(0, 0),
        content=ui.Column(
            alignment=ui.MainAxisAlignment.CENTER,
            horizontal_alignment=ui.CrossAxisAlignment.CENTER,
            spacing=SP["3"],
            controls=controls,
        ),
    )


def _content_setup_card(ctx: AppContext) -> ui.Control:
    """内容搜索还没配文件夹：说清要做什么，一键去设置的「内容搜索」页。"""
    return _content_card(
        "还没有设置内容搜索文件夹",
        "添加需要搜索内容的目录（txt / md / 代码 / 配置 / 日志等文本），即可按文档内容搜索。",
        ui.Icons.DESCRIPTION_OUTLINED,
        ACCENT,
        [
            ui.FilledButton(
                "去设置",
                icon=ui.Icons.SETTINGS,
                on_click=lambda e: ctx.settings.open_content(),
            )
        ],
    )


def _content_building_card(ctx: AppContext) -> ui.Control:
    """内容索引正在对齐（首次建库 / 范围变更 / 重建）：进度 + 说明；出错给重建入口。"""
    content = ctx.state.content
    if content.error:
        return _content_card(
            "内容索引暂不可用",
            content.error,
            ui.Icons.ERROR_OUTLINE,
            danger(),
            [
                ui.FilledButton(
                    "重建索引",
                    icon=ui.Icons.REFRESH,
                    on_click=lambda e: ctx.settings.rebuild_content_index(),
                )
            ],
        )
    return _content_card(
        "正在增量更新内容索引" if content.incremental else "正在建立内容索引",
        content.message or "正在为文本文档建立内容索引，稍等即可搜索",
        ui.Icons.HOURGLASS_TOP,
        ACCENT,
        progress=content.progress,
    )


# --------------------------------------------------------------------- 列表
def _search_progress_bar() -> ui.Control:
    """搜索进行时叠在列表顶部的 2px 进度条。

    cs-ui 1.2.2 起 ``ui.ProgressBar`` 是随主题重绘的函数构建器，只接受
    progress / role / color / 尺寸参数，不再继承 ``ft.ProgressBar`` 的
    ``left/top/right`` 定位字段；Stack 的贴边定位交给外层 Container。
    """
    return ui.Container(
        left=0,
        top=0,
        right=0,
        height=2,
        ignore_interactions=True,  # 不拦截结果行点击
        content=ui.ProgressBar(height=2, color=ACCENT, bar_height=2),
    )


@ui.component
def Results(ctx: AppContext) -> ui.Control:
    state = ctx.state
    widths_key = _widths_key(state)

    # 关键：行控件在「任何早返回之前」无条件用 use_memo 声明依赖。这样组件在空查询
    # （返回书签面板）的首次挂载阶段就已订阅结果集，之后结果分片落地、选中变化都会
    # 触发重渲染；否则首次挂载走早返回分支、从未读取 results，切到列表分支后将收不到
    # 后续更新（列表冻结）。
    rows = ui.use_memo(
        lambda: _build_rows(ctx, widths_key),
        [
            state.results,
            state.selected,
            # 刻意只依赖「生效列宽」这一派生值，而不是 state.col_widths：
            # 拖拽期间 col_widths 每帧都在变，若直接依赖它就会每帧整批重建所有行。
            # 生效列宽在拖拽时取低频快照（row_width_snap），松手才对齐最终值。
            widths_key,
            # 切换搜索范围 → 列集不同（内容模式是「相关度」而非「次数」），行要重建
            state.scope,
            # 内容模式：命中卡片区的版面输入（展开的文档 / 每行卡片数）
            state.expanded_matches,
            state.card_columns,
            # 明暗切换要重算行的语义色（见 _mode_key）
            state.theme_mode,
        ],
    )

    def _on_scroll_event(e: Any) -> None:
        ctx.search.on_scroll(
            pixels=float(e.pixels or 0),
            max_extent=float(e.max_scroll_extent or 0),
            viewport=float(e.viewport_dimension or 0),
        )

    empty_query = not state.query.strip()
    # 内容卡片的「外观输入」：只取重绘相关字段（不含 generation / docs 计数），
    # 于是后台内容增量更新（generation +1）不会白白重算整棵结果树。
    content_card = (
        state.content.ready,
        state.content.building,
        state.content.incremental,
        state.content.progress,
        state.content.message,
        state.content.error,
    )

    def _build() -> ui.Control:
        if not state.engine_ok:
            _clear_row_cache()
            return _engine_down_card(ctx)
        if not state.engine_ready:
            _clear_row_cache()
            return _indexing_card(ctx)

        # 搜索框为空：展示书签面板（行 memo 已在上方无条件求值，订阅不丢）
        if empty_query:
            _clear_row_cache()
            return BookmarksPanel(ctx)

        # 内容搜索的两张引导卡片：没配文件夹 → 引导去设置；索引未就绪 → 构建进度。
        # 放在空查询之后：空搜索框永远展示书签面板，与搜索范围无关。
        if state.scope == "content":
            if not state.content_folders:
                _clear_row_cache()
                return _content_setup_card(ctx)
            if not state.content.ready:
                _clear_row_cache()
                return _content_building_card(ctx)

        # 注意：ui.Scrollbar 是滚动条「配置对象」而非容器控件，必须通过 ListView 的
        # scroll= 属性传入；把它当控件包裹 content 会在挂载该分支时使组件 fiber 失效
        # （表现为结果列表首次渲染后永久冻结、不再随输入更新）。
        #
        # 行高：文件名模式每行定高（item_extent 让懒加载能精确估算滚动范围）；内容
        # 模式每项还带命中卡片网格，高度随卡片数变 —— 不能给固定 item_extent，交给
        # 客户端按实际高度排版（键盘跟随滚动的偏移由 ``SearchViewModel.row_offset``
        # 用同一套 ``content_item_height`` 累加）。
        list_view = ui.ListView(
            ref=results_list_ref,
            controls=rows,
            expand=True,
            spacing=0,
            padding=ui.Padding(0, RESULT_LIST_PAD_Y, 0, RESULT_LIST_PAD_Y),
            item_extent=ROW_HEIGHT if state.scope != "content" else None,
            build_controls_on_demand=True,  # 虚拟构建，仅渲染可视行，长列表高性能
            scroll=_result_scrollbar(state),
            on_scroll=_on_scroll_event,
        )

        # 注意：Stack 的子控件只放「此刻真的需要显示的」。
        # 绝不要写成 `... else ui.Container()` 这种空容器占位 —— 空 Container 在 Stack
        # 的松约束下会被撑成整个 Stack 大小，而且**是可命中的**（实测由最小复现确认），
        # 于是它成了盖在结果列表上的一层全尺寸透明遮罩，把行的单击/双击/右键全部吞掉。
        # 症状极具迷惑性：表头在 Stack 外面，点击排序一切正常，只有结果行毫无反应。
        overlay: list[ui.Control] = []
        if state.searching:
            # 2px 顶部进度条：不遮内容、不改变布局高度（比转圈更贴合列表语义）
            overlay.append(_search_progress_bar())
        if not state.searching and not rows:
            overlay.append(_empty_hint(state.scope, state.path_filter))

        return ui.Column(
            expand=True,
            spacing=0,
            controls=[
                _table_header(ctx),
                ui.Container(
                    expand=True,
                    bgcolor=SURFACE,
                    content=ui.Stack(expand=True, controls=[list_view, *overlay]),
                ),
            ],
        )

    # 整树记忆化：返回同一个根控件对象时，flet 对 {"_b": 根控件} 的 diff 会走
    # dataclass 同一性短路，整棵子树零遍历。依赖必须覆盖「影响外观」的全部输入。
    return ui.use_memo(
        _build,
        [
            rows,
            empty_query,
            state.scope,
            state.path_filter,
            state.card_columns,
            content_card,
            state.content_folders,
            state.engine_ok,
            state.engine_ready,
            state.engine_msg,
            state.engine_progress,
            state.engine_action,
            state.searching,
            state.col_widths,
            state.drag_col,
            state.hover_col,
            state.sort_col,
            state.sort_desc,
            state.bookmarks,
            state.theme_mode,
            # 滚动条配置变化 → 重建 ListView 的 scroll 配置（外观即时生效）
            state.scrollbar_mode,
            state.scrollbar_width,
        ],
    )
