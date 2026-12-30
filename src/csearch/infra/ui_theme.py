"""主题适配器：把「明暗模式」这一语义落到 cs-ui 的主题运行时上。

放在 infra 的理由与窗口/提示适配器一致：主题最终要写 ``Page.theme`` / ``Page.theme_mode``，
那是 UI 技术栈的实现细节；viewmodel 只表达「切到浅色 / 深色」，不接触 Page。

复用 ``ui.apply_theme`` 获得库按桌面端调好的整套 M3 色板、菜单与转场；其滚动条主题的
透明配色与负外边距由 ``style_scrollbars`` 统一修正（见下）。
"""

from __future__ import annotations

import dataclasses

import ui

from csearch.models.constants import THEME_MODES

#: 滚动条滑块配色：角色名 + 透明度，随明暗主题由 Flutter 实时解析。
#: 默认 / 悬停 / 拖拽三档逐级加深，保证在任何表面色上都能读出滑块位置。
_SCROLLBAR_THUMB_COLORS: dict[ui.ControlState, str] = {
    ui.ControlState.DEFAULT: ui.overlay(0.38, role=ui.Colors.ON_SURFACE_VARIANT),
    ui.ControlState.HOVERED: ui.overlay(0.62, role=ui.Colors.ON_SURFACE_VARIANT),
    ui.ControlState.DRAGGED: ui.overlay(0.72, role=ui.Colors.ON_SURFACE_VARIANT),
    ui.ControlState.PRESSED: ui.overlay(0.72, role=ui.Colors.ON_SURFACE_VARIANT),
}
_SCROLLBAR_TRACK_COLORS: dict[ui.ControlState, str] = {
    ui.ControlState.DEFAULT: ui.overlay(0.08, role=ui.Colors.ON_SURFACE_VARIANT),
}
#: 滚动条与滚动区右缘的间距（逻辑像素）。
#: cs-ui 主题把它设为 -10（把滑块推到内边距带里）；本应用页面 ``padding=0``
#: 全幅铺满，负外边距会把滑块推到窗口之外整条裁掉，必须改回非负值留在视口内。
_SCROLLBAR_CROSS_AXIS_MARGIN = 2.0


def style_scrollbars(page: ui.Page) -> None:
    """让滚动条在 cs-ui 主题下可见：覆盖透明配色与负外边距，保留其余桌面几何。

    cs-ui 1.2 主题把滚动条滑块 / 轨道颜色设成 ``TRANSPARENT``，且
    ``cross_axis_margin=-10``（会把滑块推到视口外被裁剪）；控件级 ``ui.Scrollbar``
    只决定显示时机与粗细，配色和边距仍需在这里覆盖浅 / 深两套主题。
    """
    for attr in ("theme", "dark_theme"):
        theme = getattr(page, attr, None)
        if theme is None:
            continue
        base = getattr(theme, "scrollbar_theme", None) or ui.ScrollbarTheme()
        updated = dataclasses.replace(
            base,
            thumb_color=dict(_SCROLLBAR_THUMB_COLORS),
            track_color=dict(_SCROLLBAR_TRACK_COLORS),
            cross_axis_margin=_SCROLLBAR_CROSS_AXIS_MARGIN,
        )
        setattr(page, attr, dataclasses.replace(theme, scrollbar_theme=updated))


def apply_page_theme(page: ui.Page, mode: str) -> None:
    """把 cs-ui 主题挂到页面并修正滚动条可见性（启动与运行时切换共用）。"""
    state = ui.theme_state()
    state.primary = ui.PRIMARY_SEEDS["blue"]
    state.set_mode(mode if mode in THEME_MODES else "system")
    ui.apply_theme(page, state)
    style_scrollbars(page)


class UiTheme:
    """``ThemePort`` 的 cs-ui 实现（构造时注入 Page）。"""

    def __init__(self, page: ui.Page) -> None:
        self._page = page

    def mode(self) -> str:
        """当前实际生效的模式（``system`` 已按系统亮度解析）。"""
        return ui.current_mode()

    def apply(self, mode: str) -> None:
        """下发模式并立即刷新页面；任何异常都吞掉，绝不影响主流程。"""
        try:
            apply_page_theme(self._page, mode)
            self._page.update()
        except Exception:  # noqa: BLE001
            pass
