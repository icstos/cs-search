"""模态对话框：设置（左右两列）、保存/重命名书签、自定义大小、设置运行次数。

``state.dialog`` 决定「这一帧显示哪个对话框」，置 None 即关闭。
本层零业务逻辑，确定动作全部转发给 ViewModel。

两个实现要点（改前先读）：

1. ``ui.use_dialog`` 在 flet 1.x（1.2 同）里是**渲染期钩子**：调用它时把「要显示的控件」
   作为参数传进去（不显示时传 ``None``），它本身不返回任何东西。写成
   ``show = ui.use_dialog(None); show(shell)`` 是旧 API 的用法 —— ``show`` 是 None，
   点开会抛 TypeError，表现为「按钮点了没反应」。
2. **小表单对话框的壳按打开的那一次缓存**：壳里的输入框是受控的，如果每帧重建
   控件，每敲一个字都会把 value 下发回客户端，和搜索框是同一类输入法（IME）问题
   （组合中的拼音会被重置）。缓存同一实例后，重复提交的 diff 为零。
   设置对话框是例外：它的右列内容由 ``state`` 派生（切大项 / 增删排除目录 / 开关
   状态），必须每帧重建 —— ``use_dialog`` 会对同类型的上一帧对话框做字段级 diff
   （原地补丁，保住输入框焦点），按「打开那一次」缓存反而会让右列停在第一帧。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Sequence
from typing import Any

import ui

from csearch.models.constants import (
    SCROLLBAR_MODES,
    SCROLLBAR_WIDTHS,
    human_size,
)
from csearch.models.enums import DialogKind
from csearch.view.theme import (
    ACCENT,
    ACCENT_BG,
    BORDER,
    FS,
    FW,
    ICON,
    RAD,
    SP,
    TEXT,
    TEXT_SUB,
    outline_field,
    radius_all,
    sym_padding,
)
from csearch.viewmodel.context import AppContext

_FORM_WIDTH = 400
_SETTINGS_WIDTH = 600
#: 设置对话框高度：内容搜索页要放下「文件夹列表 + 选项 + 统计」，比原来的 300 高一截
_SETTINGS_HEIGHT = 430
_SETTINGS_NAV_WIDTH = 140

#: 设置对话框左侧大项：(键, 显示名, 图标)。键存进 ``state.settings_tab``。
_SETTINGS_TABS: tuple[tuple[str, str, str], ...] = (
    ("general", "常规", ui.Icons.TUNE),
    ("appearance", "外观", ui.Icons.PALETTE_OUTLINED),
    ("search", "搜索", ui.Icons.MANAGE_SEARCH),
    ("content", "内容搜索", ui.Icons.DESCRIPTION_OUTLINED),
)

#: 主题三态：(值, 显示名)。值必须与 ``AppConfig.theme`` 的取值一致。
_THEME_CHOICES: tuple[tuple[str, str], ...] = (
    ("system", "跟随系统"),
    ("light", "浅色"),
    ("dark", "深色"),
)

#: 当前挂载的 (对话框种类, 壳控件)。关闭时清空，下次打开按最新状态重建。
_mounted: tuple[DialogKind, ui.AlertDialog] | None = None
#: 上一帧是否有对话框显示（仅用于记录「刚关闭」的时刻，供页面快捷键吞掉同一次按键）
_dialog_open = False


def _dialog_shell(
    title: str, content: ui.Control, actions: list[ui.Control]
) -> ui.AlertDialog:
    """统一的模态外壳：标题留白 + 正文区 + 右对齐动作区。

    借 cs-ui ``AlertDialog`` 的模态外壳（12px 圆角、自家动作区内边距），
    标题与正文自己排版 —— 那四个都是表单，需要能塞任意控件。
    """
    return ui.AlertDialog(
        modal=True,
        title=ui.Container(
            content=ui.Text(title, size=FS["title"], weight=FW["semibold"], color=TEXT),
            padding=ui.Padding(SP["6"], SP["5"], SP["6"], SP["1"]),
        ),
        content=ui.Container(
            content=content,
            width=_FORM_WIDTH,
            padding=ui.Padding(SP["6"], 0, SP["6"], SP["2"]),
        ),
        actions=actions,
        actions_alignment=ui.MainAxisAlignment.END,
    )


def _hint(text: str) -> ui.Control:
    return ui.Text(text, size=FS["small"], color=TEXT_SUB)


def _cancel(ctx: AppContext) -> ui.Control:
    return ui.TextButton("取消", on_click=lambda e: _close(ctx))


def _confirm(label: str, on_click: Callable[[Any], None]) -> ui.Control:
    return ui.FilledButton(label, icon=ui.Icons.CHECK, on_click=on_click)


def _close(ctx: AppContext) -> None:
    ctx.state.dialog = None


# --------------------------------------------------------------------- 设置对话框
def _settings_shell(ctx: AppContext) -> ui.AlertDialog:
    """设置：左列大项（常规 / 外观 / 搜索）+ 右列子项（由大项派生）。

    左右两列装在同一个定宽定高的容器里：左列是导航、右列是内容 —— 切换大项只换
    右列，对话框本身不重建视觉结构（flet 按位置做字段级 diff，切换时只有右列变化）。
    """
    return ui.AlertDialog(
        modal=True,
        title=ui.Container(
            content=ui.Text(
                "设置", size=FS["title"], weight=FW["semibold"], color=TEXT
            ),
            padding=ui.Padding(SP["6"], SP["5"], SP["6"], SP["1"]),
        ),
        content=ui.Container(
            width=_SETTINGS_WIDTH,
            height=_SETTINGS_HEIGHT,
            padding=ui.Padding(SP["6"], 0, SP["6"], SP["2"]),
            content=ui.Row(
                spacing=0,
                expand=True,
                vertical_alignment=ui.CrossAxisAlignment.STRETCH,
                controls=[
                    ui.Container(width=_SETTINGS_NAV_WIDTH, content=_settings_nav(ctx)),
                    ui.Container(width=1, bgcolor=BORDER),
                    ui.Container(
                        expand=True,
                        padding=ui.Padding(SP["4"], SP["2"], SP["4"], SP["2"]),
                        content=_settings_pane(ctx),
                    ),
                ],
            ),
        ),
        actions=[_confirm("完成", lambda e: _close(ctx))],
        actions_alignment=ui.MainAxisAlignment.END,
    )


def _settings_nav(ctx: AppContext) -> ui.Control:
    """左列：大项导航（整行可点，选中项用主色淡底 + 主色文字）。"""
    current = ctx.state.settings_tab
    items: list[ui.Control] = []
    for key, label, icon in _SETTINGS_TABS:
        active = key == current
        items.append(
            ui.Container(
                border_radius=radius_all(RAD["md"]),
                bgcolor=ACCENT_BG if active else ui.Colors.TRANSPARENT,
                padding=sym_padding(SP["3"], SP["2"]),
                ink=True,
                on_click=lambda e, k=key: ctx.settings.select_tab(k),
                content=ui.Row(
                    spacing=SP["2"],
                    vertical_alignment=ui.CrossAxisAlignment.CENTER,
                    controls=[
                        ui.Icon(
                            icon, size=ICON["md"], color=ACCENT if active else TEXT_SUB
                        ),
                        ui.Text(
                            label,
                            size=FS["body"],
                            weight=FW["semibold"] if active else FW["regular"],
                            color=ACCENT if active else TEXT,
                        ),
                    ],
                ),
            )
        )
    return ui.Column(spacing=SP["1"], controls=items)


def _settings_pane(ctx: AppContext) -> ui.Control:
    """右列：当前大项的子项（未知键落回「常规」）。"""
    match ctx.state.settings_tab:
        case "appearance":
            return _appearance_pane(ctx)
        case "search":
            return _search_pane(ctx)
        case "content":
            return _content_pane(ctx)
        case _:
            return _general_pane(ctx)


def _switch_row(
    title: str,
    desc: str,
    value: bool,
    on_toggle: Callable[[bool], None],
    *,
    disabled: bool = False,
) -> ui.Control:
    """设置行：左边标签 + 说明，右边开关（开关即改即生效，没有「保存」）。

    开关取 ``ui.ft.Switch``（flet 原生），不是 ``ui.Switch``：cs-ui 名下同名的
    ``Switch`` 是「标签 + 说明 + 开关」于一体的表单字段组件（``on_toggle``），
    而这里左侧已经是自定义的两层文案且要 expand 撑满整行。同名但语义不同的控件
    走 ``ui.ft`` 兼容门面（cs-ui 1.2 的 ``ui.ft`` 就是 flet 模块）。
    """
    return ui.Row(
        spacing=SP["3"],
        vertical_alignment=ui.CrossAxisAlignment.CENTER,
        controls=[
            ui.Column(
                spacing=SP["1"],
                tight=True,
                expand=True,
                controls=[
                    ui.Text(title, size=FS["body"], weight=FW["medium"], color=TEXT),
                    ui.Text(desc, size=FS["small"], color=TEXT_SUB),
                ],
            ),
            ui.ft.Switch(
                value=value,
                disabled=disabled,
                on_change=lambda e: on_toggle(bool(e.control.value)),
            ),
        ],
    )


def _pane_title(text: str) -> ui.Control:
    return ui.Text(text, size=FS["title"], weight=FW["semibold"], color=TEXT)


def _general_pane(ctx: AppContext) -> ui.Control:
    """常规：实时搜索开关 + 全局热键（输入框 + 应用）。"""
    state = ctx.state
    return ui.Column(
        expand=True,
        spacing=SP["4"],
        scroll=ui.ScrollMode.AUTO,
        controls=[
            _pane_title("常规"),
            _switch_row(
                "实时搜索",
                "输入即搜；关闭后按 Enter 或点刷新才搜索。",
                state.realtime_search,
                ctx.settings.set_realtime_search,
            ),
            ui.Container(height=1, bgcolor=BORDER),
            ui.Column(
                tight=True,
                spacing=SP["2"],
                controls=[
                    ui.Text(
                        "全局热键", size=FS["body"], weight=FW["medium"], color=TEXT
                    ),
                    _hint(
                        "唤起 / 隐藏主窗口的组合键，如 alt+space、ctrl+shift+f；留空则禁用。"
                    ),
                    ui.Row(
                        spacing=SP["2"],
                        vertical_alignment=ui.CrossAxisAlignment.CENTER,
                        controls=[
                            outline_field(
                                value=state.hotkey_text,
                                hint_text="alt+space",
                                expand=True,
                                on_change=lambda e: setattr(
                                    state, "hotkey_text", e.control.value
                                ),
                                on_submit=lambda e: ctx.settings.apply_hotkey(),
                            ),
                            _confirm("应用", lambda e: ctx.settings.apply_hotkey()),
                        ],
                    ),
                ],
            ),
        ],
    )


def _picked_value(e: Any) -> str:
    """取分段控件的选中值：``e.data``（列表）优先，读不到再退回控件的 ``selected``。

    flet 1.2 起 ``SegmentedButton.selected`` 固定是 ``set[str]``（不能按下标取）；
    回调载荷 ``e.data`` 仍是选中值列表。两个来源都接受，升级 / 客户端回写都不怕。
    """
    data = e.data
    if isinstance(data, (list, tuple, set, frozenset)) and data:
        return str(next(iter(data)))
    selected = getattr(e.control, "selected", None) or ()
    first = next(iter(selected), "")
    return str(first)


def _segmented_button(
    choices: Sequence[tuple[object, str]],
    selected: str | int,
    on_change: Callable[[Any], None],
) -> ui.SegmentedButton:
    """由 (值, 显示名) 列表构建单选分段控件（值统一转字符串）。"""
    return ui.SegmentedButton(
        segments=[
            ui.Segment(value=str(value), label=label) for value, label in choices
        ],
        selected={str(selected)},
        allow_empty_selection=False,
        on_change=on_change,
    )


def _choice_row(
    label: str,
    choices: Sequence[tuple[object, str]],
    selected: str | int,
    on_change: Callable[[Any], None],
) -> ui.Control:
    """设置项一行：左标签（定宽对齐） + 右分段控件。"""
    return ui.Row(
        spacing=SP["2"],
        vertical_alignment=ui.CrossAxisAlignment.CENTER,
        controls=[
            ui.Text(label, size=FS["small"], color=TEXT_SUB, width=60),
            _segmented_button(choices, selected, on_change),
        ],
    )


def _appearance_pane(ctx: AppContext) -> ui.Control:
    """外观：主题三态 + 结果列表滚动条（显示方式 / 宽度），选了立刻生效并落盘。"""
    state = ctx.state
    return ui.Column(
        expand=True,
        spacing=SP["4"],
        scroll=ui.ScrollMode.AUTO,
        controls=[
            _pane_title("外观"),
            ui.Column(
                spacing=SP["2"],
                tight=True,
                controls=[
                    ui.Text("主题", size=FS["body"], weight=FW["medium"], color=TEXT),
                    _hint(
                        "跟随系统时随 Windows 明暗模式自动切换；状态栏右下角可快速切换明暗。"
                    ),
                    _segmented_button(
                        _THEME_CHOICES,
                        state.theme_mode,
                        lambda e: ctx.settings.set_theme(_picked_value(e)),
                    ),
                ],
            ),
            ui.Container(height=1, bgcolor=BORDER),
            ui.Column(
                spacing=SP["2"],
                tight=True,
                controls=[
                    ui.Text(
                        "结果滚动条", size=FS["body"], weight=FW["medium"], color=TEXT
                    ),
                    _hint(
                        "自动：滚动或悬停时淡入；常显：始终显示；隐藏：不显示，仍可用滚轮 / 键盘滚动。"
                    ),
                    _choice_row(
                        "显示方式",
                        SCROLLBAR_MODES,
                        state.scrollbar_mode,
                        lambda e: ctx.settings.set_scrollbar_mode(_picked_value(e)),
                    ),
                    _choice_row(
                        "宽度",
                        SCROLLBAR_WIDTHS,
                        state.scrollbar_width,
                        lambda e: ctx.settings.set_scrollbar_width(_picked_value(e)),
                    ),
                ],
            ),
        ],
    )


def _folder_row(
    folder: str, remove_tooltip: str, on_remove: Callable[[], None]
) -> ui.Control:
    """文件夹列表的一行：图标 + 路径（超长省略，悬停看全文）+ 移除按钮。

    排除列表与内容文件夹列表共用：两者都是「一串路径 + 逐项移除」的同一视觉语言。
    """
    return ui.Container(
        padding=sym_padding(SP["2"], SP["1"]),
        border_radius=radius_all(RAD["sm"]),
        content=ui.Row(
            spacing=SP["2"],
            vertical_alignment=ui.CrossAxisAlignment.CENTER,
            controls=[
                ui.Icon(ui.Icons.FOLDER_OUTLINED, size=ICON["md"], color=TEXT_SUB),
                ui.Text(
                    folder,
                    size=FS["small"],
                    color=TEXT,
                    expand=True,
                    no_wrap=True,
                    overflow=ui.TextOverflow.ELLIPSIS,
                    tooltip=folder,
                ),
                ui.IconButton(
                    icon=ui.Icons.CLOSE,
                    icon_size=ICON["sm"],
                    icon_color=TEXT_SUB,
                    tooltip=remove_tooltip,
                    on_click=lambda e: on_remove(),
                ),
            ],
        ),
    )


def _exclude_row(ctx: AppContext, folder: str) -> ui.Control:
    """排除列表的一行（移出排除列表）。"""
    return _folder_row(
        folder,
        "移出排除列表",
        lambda f=folder: ctx.settings.remove_exclude(f),
    )


def _search_pane(ctx: AppContext) -> ui.Control:
    """搜索：排除文件夹列表（添加 / 移除）+ 说明。"""
    folders = ctx.state.exclude_folders
    if folders:
        listing: ui.Control = ui.Column(
            spacing=SP["1"],
            expand=True,
            scroll=ui.ScrollMode.AUTO,
            controls=[_exclude_row(ctx, folder) for folder in folders],
        )
    else:
        listing = ui.Container(
            expand=True,
            alignment=ui.Alignment(-1, 0),
            content=_hint("尚未排除任何文件夹，点下方「添加文件夹」选择目录。"),
        )
    return ui.Column(
        expand=True,
        spacing=SP["3"],
        controls=[
            _pane_title("搜索"),
            _hint("排除的文件夹：该目录自身及其全部子项都不会出现在搜索结果里。"),
            ui.Container(expand=True, content=listing),
            ui.Row(
                spacing=SP["2"],
                controls=[
                    ui.Button(
                        "添加文件夹",
                        icon=ui.Icons.CREATE_NEW_FOLDER_OUTLINED,
                        plain=True,
                        on_click=lambda e: asyncio.create_task(
                            ctx.settings.pick_exclude_folder()
                        ),
                    ),
                ],
            ),
        ],
    )


# --------------------------------------------------------------------- 内容搜索页
def _content_row(ctx: AppContext, folder: str) -> ui.Control:
    """内容搜索文件夹的一行（移出内容搜索）。"""
    return _folder_row(
        folder,
        "移出内容搜索",
        lambda f=folder: ctx.settings.remove_content_folder(f),
    )


def _content_stats(ctx: AppContext) -> str:
    """内容索引的一行状态文案（设置页底部的统计）。"""
    state = ctx.state
    content = state.content
    if not state.content_folders:
        return "尚未设置内容搜索文件夹"
    if content.error:
        return f"索引异常：{content.error}"
    if content.building:
        text = content.message or "正在对齐内容索引…"
        if 0.0 <= content.progress <= 1.0:
            text += f"（{content.progress * 100:.0f}%）"
        return text
    if not content.ready:
        return content.message or "等待文件名索引就绪…"
    size = human_size(content.size_bytes) or "0 B"
    text = f"已索引 {content.docs:,} 文档 · {content.terms:,} 词条 · {size}"
    if content.elapsed_ms > 0:
        text += f" · 对齐 {content.elapsed_ms:.0f} ms"
    return text


def _content_option_row(
    label: str, field: ui.TextField, unit: str, hint: str
) -> ui.Control:
    """内容索引数值选项的一行：标签 + 输入框 + 单位 + 说明。"""
    return ui.Row(
        spacing=SP["2"],
        vertical_alignment=ui.CrossAxisAlignment.CENTER,
        controls=[
            ui.Text(
                label,
                size=FS["body"],
                weight=FW["medium"],
                color=TEXT,
                width=92,
            ),
            field,
            ui.Text(unit, size=FS["small"], color=TEXT_SUB),
            ui.Text(hint, size=FS["small"], color=TEXT_SUB, expand=True, no_wrap=True,
                    overflow=ui.TextOverflow.ELLIPSIS),
        ],
    )


def _content_pane(ctx: AppContext) -> ui.Control:
    """内容搜索：内容文件夹列表（添加 / 移除）+ 索引选项 + 统计 + 重建。

    改动即生效（与排除列表同一套交互）：添加 / 移除后后端自动对齐索引。
    两个数值选项需要点「应用」：手写输入框边敲边触发索引对齐会很浪费。
    """
    state = ctx.state
    folders = state.content_folders
    if folders:
        listing: ui.Control = ui.Column(
            spacing=SP["1"],
            expand=True,
            scroll=ui.ScrollMode.AUTO,
            controls=[_content_row(ctx, folder) for folder in folders],
        )
    else:
        listing = ui.Container(
            expand=True,
            alignment=ui.Alignment(-1, 0),
            content=_hint("尚未设置内容搜索文件夹，点下方「添加文件夹」选择目录。"),
        )

    def _apply(e: Any = None) -> None:
        ctx.settings.apply_content_options()

    max_mb_field = outline_field(
        value=state.content_max_mb_text,
        width=56,
        keyboard_type=ui.KeyboardType.NUMBER,
        on_change=lambda e: setattr(state, "content_max_mb_text", e.control.value),
        on_submit=_apply,
    )
    flush_field = outline_field(
        value=state.content_flush_text,
        width=56,
        keyboard_type=ui.KeyboardType.NUMBER,
        on_change=lambda e: setattr(state, "content_flush_text", e.control.value),
        on_submit=_apply,
    )
    return ui.Column(
        expand=True,
        spacing=SP["3"],
        controls=[
            _pane_title("内容搜索"),
            _hint("索引下列文件夹中的文本文档内容（txt / md / 代码 / 配置 / 日志等纯文本），支持按词搜索文档内容。"),
            ui.Container(expand=True, content=listing),
            ui.Row(
                spacing=SP["2"],
                controls=[
                    ui.Button(
                        "添加文件夹",
                        icon=ui.Icons.CREATE_NEW_FOLDER_OUTLINED,
                        plain=True,
                        on_click=lambda e: asyncio.create_task(
                            ctx.settings.pick_content_folder()
                        ),
                    ),
                ],
            ),
            ui.Container(height=1, bgcolor=BORDER),
            _content_option_row("单文件上限", max_mb_field, "MB", "超过则跳过；超大文档按行截断"),
            _content_option_row("自动保存间隔", flush_field, "秒", "0 = 退出时统一写入"),
            ui.Row(
                spacing=SP["2"],
                controls=[
                    ui.FilledButton("应用", icon=ui.Icons.CHECK, on_click=_apply),
                    ui.Text(
                        "文件夹增删即时生效；改数值选项后点「应用」",
                        size=FS["small"],
                        color=TEXT_SUB,
                        expand=True,
                        no_wrap=True,
                        overflow=ui.TextOverflow.ELLIPSIS,
                    ),
                ],
            ),
            ui.Container(height=1, bgcolor=BORDER),
            ui.Row(
                spacing=SP["2"],
                vertical_alignment=ui.CrossAxisAlignment.CENTER,
                controls=[
                    ui.Text(
                        _content_stats(ctx),
                        size=FS["small"],
                        color=TEXT_SUB,
                        expand=True,
                        no_wrap=True,
                        overflow=ui.TextOverflow.ELLIPSIS,
                    ),
                    ui.Button(
                        "重建索引",
                        icon=ui.Icons.REFRESH,
                        plain=True,
                        tooltip="丢弃现有内容索引并为当前文件夹重新建立",
                        on_click=lambda e: ctx.settings.rebuild_content_index(),
                    ),
                ],
            ),
        ],
    )


# --------------------------------------------------------------------- 表单对话框
def _bookmark_shell(ctx: AppContext) -> ui.AlertDialog:
    state = ctx.state
    editing = state.bm_edit_id is not None

    def _confirm_action() -> None:
        (ctx.bookmarks.confirm_rename if editing else ctx.bookmarks.confirm_save)()

    return _dialog_shell(
        "重命名书签" if editing else "保存书签",
        ui.Column(
            tight=True,
            spacing=SP["3"],
            controls=[
                _hint("为当前搜索条件命名，之后一键复用。"),
                outline_field(
                    value=state.bm_name,
                    label="书签名称",
                    autofocus=True,
                    width=_FORM_WIDTH - SP["12"],
                    on_change=lambda e: setattr(state, "bm_name", e.control.value),
                    on_submit=lambda e: _confirm_action(),
                ),
            ],
        ),
        [
            _cancel(ctx),
            _confirm("确定", lambda e: _confirm_action()),
        ],
    )


def _size_shell(ctx: AppContext) -> ui.AlertDialog:
    state = ctx.state
    field_width = (_FORM_WIDTH - SP["12"] - SP["3"]) / 2
    return _dialog_shell(
        "自定义大小",
        ui.Column(
            tight=True,
            spacing=SP["3"],
            controls=[
                _hint("按文件大小过滤，单位 MB；留空表示不限。"),
                ui.Row(
                    spacing=SP["3"],
                    vertical_alignment=ui.CrossAxisAlignment.CENTER,
                    controls=[
                        outline_field(
                            value=state.size_min,
                            label="最小",
                            width=field_width,
                            on_change=lambda e: setattr(
                                state, "size_min", e.control.value
                            ),
                        ),
                        _hint("—"),
                        outline_field(
                            value=state.size_max,
                            label="最大",
                            width=field_width,
                            on_change=lambda e: setattr(
                                state, "size_max", e.control.value
                            ),
                        ),
                    ],
                ),
            ],
        ),
        [
            _cancel(ctx),
            _confirm("确定", lambda e: ctx.settings.confirm_size()),
        ],
    )


def _run_count_shell(ctx: AppContext) -> ui.AlertDialog:
    state = ctx.state
    return _dialog_shell(
        "设置运行次数",
        ui.Column(
            tight=True,
            spacing=SP["3"],
            controls=[
                _hint("手动设置该文件的运行次数（非负整数）。"),
                outline_field(
                    value=state.run_count_text,
                    label="运行次数",
                    autofocus=True,
                    width=_FORM_WIDTH - SP["12"],
                    keyboard_type=ui.KeyboardType.NUMBER,
                    on_change=lambda e: setattr(
                        state, "run_count_text", e.control.value
                    ),
                    on_submit=lambda e: ctx.actions.confirm_run_count(),
                ),
            ],
        ),
        [
            _cancel(ctx),
            _confirm("确定", lambda e: ctx.actions.confirm_run_count()),
        ],
    )


def _rename_shell(ctx: AppContext) -> ui.AlertDialog:
    """重命名：预填当前名称，回车 / 确定提交；校验不通过时提示并保持打开。"""
    state = ctx.state
    return _dialog_shell(
        "重命名",
        ui.Column(
            tight=True,
            spacing=SP["3"],
            controls=[
                _hint("输入新的文件名或文件夹名（含扩展名）；重命名后会立即刷新结果。"),
                outline_field(
                    value=state.rename_text,
                    label="名称",
                    autofocus=True,
                    width=_FORM_WIDTH - SP["12"],
                    on_change=lambda e: setattr(state, "rename_text", e.control.value),
                    on_submit=lambda e: ctx.actions.confirm_rename(),
                ),
            ],
        ),
        [
            _cancel(ctx),
            _confirm("确定", lambda e: ctx.actions.confirm_rename()),
        ],
    )


_BUILDERS = {
    DialogKind.BOOKMARK: _bookmark_shell,
    DialogKind.SIZE: _size_shell,
    DialogKind.RUN_COUNT: _run_count_shell,
    DialogKind.RENAME: _rename_shell,
}


# --------------------------------------------------------------------- 挂载
def dialogs(ctx: AppContext) -> None:
    """在根组件渲染期挂载「当前该显示的对话框」（不返回控件）。

    为什么是普通函数而不是 ``@ui.component``：对话框壳没有视觉产出，包成组件
    再塞进布局会得到一个全尺寸空容器 —— flet 里空 Container 在 Stack 的松约束
    下会撑满并参与命中测试，把整张列表的点击全吞掉（结果行「点了没反应」的经典
    成因）。直接由根组件调用，钩子仍挂在根组件的 hook 序列上，顺序固定。
    """
    global _mounted, _dialog_open
    kind = ctx.state.dialog
    opened = kind is not None
    if _dialog_open and not opened:
        # 关闭的同一拍里，页面级 keyboard 事件可能紧跟着到达（同一个 Enter）：
        # 记下时刻，让键盘层吞掉它（否则确认重命名后会接着把选中文件打开）
        ctx.services.dialog_closed_at = time.monotonic()
    _dialog_open = opened
    if kind is None:
        _mounted = None
        ui.use_dialog(None)
        return
    if kind is DialogKind.SETTINGS:
        # 设置对话框每帧重建（右列由 state 派生，见文件头说明）；不占 _mounted 缓存
        _mounted = None
        ui.use_dialog(_settings_shell(ctx))
        return
    if _mounted is None or _mounted[0] is not kind:
        _mounted = (kind, _BUILDERS[kind](ctx))
    ui.use_dialog(_mounted[1])
