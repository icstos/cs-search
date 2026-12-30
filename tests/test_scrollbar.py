"""搜索结果滚动条配置回归测试。

覆盖四件事：
1. 纯换算表 ``scrollbar_spec``（显示方式 × 宽度 → Scrollbar 参数，非法值回退默认）；
2. 配置持久化（config.json 读写、缺省字段、非法值规范化、保留其他字段）；
3. 设置视图模型（改动即时回写状态与落盘、重复选择不重复写盘）；
4. 视图接线（ListView 的 scroll 派生、外观页两个分段控件、页面主题滚动条配色可见）。
"""

from __future__ import annotations

import dataclasses
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path and (_SRC / "csearch").exists():
    sys.path.insert(0, str(_SRC))

import ui  # noqa: E402

from csearch.infra import json_store  # noqa: E402
from csearch.infra.json_store import JsonConfigStore  # noqa: E402
from csearch.infra.ui_theme import (  # noqa: E402
    _SCROLLBAR_CROSS_AXIS_MARGIN,
    style_scrollbars,
)
from csearch.models.constants import (  # noqa: E402
    DEFAULT_SCROLLBAR_MODE,
    DEFAULT_SCROLLBAR_WIDTH,
    SCROLLBAR_MODES,
    SCROLLBAR_WIDTHS,
    ScrollbarSpec,
    normalize_scrollbar_mode,
    normalize_scrollbar_width,
    scrollbar_spec,
)
from csearch.models.entities import AppConfig, WindowGeometry  # noqa: E402
from csearch.service.config import ConfigService  # noqa: E402
from csearch.view.dialogs import _appearance_pane  # noqa: E402
from csearch.view.results import _result_scrollbar  # noqa: E402
from csearch.viewmodel.settings import SettingsViewModel  # noqa: E402
from csearch.viewmodel.state import AppState  # noqa: E402


def _find_controls(node: object, kind: type) -> list[Any]:
    """递归收集控件树里指定类型的实例（穿过 dataclass 字段与列表）。"""
    found: list[Any] = []
    if node is None or isinstance(node, (str, bytes, int, float, bool)):
        return found
    if isinstance(node, kind):
        found.append(node)
    if isinstance(node, (list, tuple)):
        for item in node:
            found.extend(_find_controls(item, kind))
    elif dataclasses.is_dataclass(node) and not isinstance(node, type):
        for field in dataclasses.fields(node):
            if not field.name.startswith("_"):
                found.extend(_find_controls(getattr(node, field.name, None), kind))
    return found


# ===================================================================== 纯换算表
class ScrollbarSpecTests(unittest.TestCase):
    def test_defaults_keep_previous_always_visible_behavior(self) -> None:
        spec = scrollbar_spec(DEFAULT_SCROLLBAR_MODE, DEFAULT_SCROLLBAR_WIDTH)
        self.assertEqual(spec, ScrollbarSpec(True, True, True, 10.0, 5.0, True))

    def test_each_mode_maps_to_expected_visibility_and_interaction(self) -> None:
        always = scrollbar_spec("always", 10)
        self.assertTrue(always.visible and always.thumb_visibility)
        self.assertTrue(always.track_visibility and always.interactive)

        auto = scrollbar_spec("auto", 10)
        self.assertTrue(auto.visible and auto.interactive)
        self.assertFalse(auto.thumb_visibility)  # 滚动时才淡入
        self.assertFalse(auto.track_visibility)

        hidden = scrollbar_spec("hidden", 10)
        self.assertFalse(hidden.visible)
        self.assertFalse(hidden.interactive)

    def test_width_options_all_produce_pill_radius(self) -> None:
        for width, _label in SCROLLBAR_WIDTHS:
            spec = scrollbar_spec("always", width)
            self.assertEqual(spec.thickness, float(width))
            self.assertEqual(spec.radius, width / 2)

    def test_invalid_values_fall_back_to_defaults(self) -> None:
        spec = scrollbar_spec("bogus", 999)
        self.assertEqual(
            spec, scrollbar_spec(DEFAULT_SCROLLBAR_MODE, DEFAULT_SCROLLBAR_WIDTH)
        )
        self.assertEqual(normalize_scrollbar_mode(None), DEFAULT_SCROLLBAR_MODE)
        self.assertEqual(normalize_scrollbar_mode(" AUTO "), "auto")
        self.assertEqual(normalize_scrollbar_width("abc"), DEFAULT_SCROLLBAR_WIDTH)
        self.assertEqual(normalize_scrollbar_width(6), 6)
        self.assertEqual({key for key, _ in SCROLLBAR_MODES}, {"auto", "always", "hidden"})

    def test_all_modes_none_never_raise(self) -> None:
        for mode, _label in SCROLLBAR_MODES:
            self.assertIsInstance(scrollbar_spec(mode, None), ScrollbarSpec)


# ===================================================================== 配置持久化
class _ConfigStoreStub:
    """配置存储桩：返回一份写歪的配置，并记录保存调用。"""

    def load_config(self) -> AppConfig:
        return AppConfig(
            window=WindowGeometry(),
            hotkey="alt+space",
            scrollbar_mode="weird",
            scrollbar_width=99,
        )

    def save_scrollbar(self, mode: str, width: int) -> None:
        self.saved = (mode, width)


class ConfigPersistenceTests(unittest.TestCase):
    def test_config_service_normalizes_on_load_and_save(self) -> None:
        store = _ConfigStoreStub()
        service = ConfigService(store)  # type: ignore[arg-type]
        cfg = service.load()
        self.assertEqual(cfg.scrollbar_mode, DEFAULT_SCROLLBAR_MODE)
        self.assertEqual(cfg.scrollbar_width, DEFAULT_SCROLLBAR_WIDTH)

        mode, width = service.save_scrollbar("AUTO", "14")  # type: ignore[arg-type]
        self.assertEqual((mode, width), ("auto", 14))
        self.assertEqual(store.saved, ("auto", 14))  # type: ignore[attr-defined]

    def test_json_roundtrip_preserves_other_keys_and_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            config_path = directory / "config.json"
            with (
                mock.patch.object(json_store, "_DIR", directory),
                mock.patch.object(json_store, "_CFG_PATH", config_path),
            ):
                store = JsonConfigStore()
                # 缺省字段 → 默认值
                old = store.load_config()
                self.assertEqual(
                    (old.scrollbar_mode, old.scrollbar_width),
                    (DEFAULT_SCROLLBAR_MODE, DEFAULT_SCROLLBAR_WIDTH),
                )
                store.save_hotkey("ctrl+space")
                store.save_scrollbar("auto", 14)
                raw = json.loads(config_path.read_text(encoding="utf-8"))
                self.assertEqual(raw["hotkey"], "ctrl+space")  # 其他字段不被覆盖掉
                self.assertEqual(raw["scrollbar_mode"], "auto")
                self.assertEqual(raw["scrollbar_width"], 14)
                loaded = store.load_config()
                self.assertEqual(
                    (loaded.scrollbar_mode, loaded.scrollbar_width), ("auto", 14)
                )

                # 手改成非法值 → ConfigService.load 规范化回默认
                config_path.write_text(
                    json.dumps({"scrollbar_mode": "weird", "scrollbar_width": "x"}),
                    encoding="utf-8",
                )
                normalized = ConfigService(store).load()
                self.assertEqual(normalized.scrollbar_mode, DEFAULT_SCROLLBAR_MODE)
                self.assertEqual(normalized.scrollbar_width, DEFAULT_SCROLLBAR_WIDTH)


# ===================================================================== 设置视图模型
class _SettingsConfigStub:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    def save_scrollbar(self, mode: str, width: int) -> tuple[str, int]:
        normalized_mode = normalize_scrollbar_mode(mode)
        normalized_width = normalize_scrollbar_width(width)
        self.calls.append((normalized_mode, normalized_width))
        return normalized_mode, normalized_width


class SettingsViewModelTests(unittest.TestCase):
    def _make(self) -> tuple[SettingsViewModel, AppState, _SettingsConfigStub]:
        state = AppState()
        config = _SettingsConfigStub()
        ctx = SimpleNamespace(
            state=state, services=SimpleNamespace(config=config)
        )
        return SettingsViewModel(ctx), state, config  # type: ignore[arg-type]

    def test_changes_update_state_and_persist_once(self) -> None:
        vm, state, config = self._make()
        vm.set_scrollbar_mode("auto")
        self.assertEqual(state.scrollbar_mode, "auto")
        self.assertEqual(config.calls, [("auto", DEFAULT_SCROLLBAR_WIDTH)])

        vm.set_scrollbar_mode("auto")  # 重复选择：不重复写盘
        vm.set_scrollbar_width("14")  # 视图传入分段控件的字符串值
        self.assertEqual(state.scrollbar_width, 14)
        self.assertEqual(config.calls[-1], ("auto", 14))
        count = len(config.calls)
        vm.set_scrollbar_width(14)
        self.assertEqual(len(config.calls), count)  # 重复选择不写盘

    def test_hidden_mode_keeps_width_and_persists_pair(self) -> None:
        vm, state, config = self._make()
        vm.set_scrollbar_width(6)
        vm.set_scrollbar_mode("hidden")
        self.assertEqual((state.scrollbar_mode, state.scrollbar_width), ("hidden", 6))
        self.assertEqual(config.calls[-1], ("hidden", 6))


# ===================================================================== 视图接线
class ResultScrollbarWiringTests(unittest.TestCase):
    def test_visible_modes_build_ui_scrollbar_with_spec_values(self) -> None:
        state = AppState()
        scrollbar = _result_scrollbar(state)
        self.assertIsInstance(scrollbar, ui.Scrollbar)
        assert scrollbar is not None
        self.assertTrue(scrollbar.thumb_visibility)
        self.assertTrue(scrollbar.track_visibility)
        self.assertEqual(scrollbar.thickness, 10.0)
        self.assertEqual(scrollbar.radius, 5.0)
        self.assertTrue(scrollbar.interactive)

        state.scrollbar_mode = "auto"
        state.scrollbar_width = 6
        auto = _result_scrollbar(state)
        self.assertIsInstance(auto, ui.Scrollbar)
        assert auto is not None
        self.assertFalse(auto.thumb_visibility)
        self.assertFalse(auto.track_visibility)
        self.assertEqual((auto.thickness, auto.radius), (6.0, 3.0))

    def test_hidden_mode_passes_none_to_list_view(self) -> None:
        state = AppState()
        state.scrollbar_mode = "hidden"
        self.assertIsNone(_result_scrollbar(state))

    def test_appearance_pane_exposes_scrollbar_segment_controls(self) -> None:
        state = AppState()
        ctx = SimpleNamespace(state=state, settings=mock.MagicMock())
        pane = _appearance_pane(ctx)  # type: ignore[arg-type]
        segmented = _find_controls(pane, ui.SegmentedButton)
        self.assertEqual(len(segmented), 3)  # 主题 + 显示方式 + 宽度
        mode_seg = next(
            s for s in segmented if s.selected == {DEFAULT_SCROLLBAR_MODE}
        )
        self.assertEqual(
            {segment.value for segment in mode_seg.segments},
            {key for key, _ in SCROLLBAR_MODES},
        )
        mode_seg.on_change(SimpleNamespace(data=["auto"], control=mode_seg))  # type: ignore[operator]
        ctx.settings.set_scrollbar_mode.assert_called_with("auto")

        width_seg = next(
            s for s in segmented if s.selected == {str(DEFAULT_SCROLLBAR_WIDTH)}
        )
        self.assertEqual(
            {segment.value for segment in width_seg.segments},
            {str(width) for width, _ in SCROLLBAR_WIDTHS},
        )
        width_seg.on_change(SimpleNamespace(data=["14"], control=width_seg))  # type: ignore[operator]
        ctx.settings.set_scrollbar_width.assert_called_with("14")


class ScrollbarThemeStylingTests(unittest.TestCase):
    def test_page_themes_get_visible_thumb_and_track_colors(self) -> None:
        theme_state = ui.theme_state()
        page = SimpleNamespace(
            theme=ui.build_theme(theme_state, "light"),
            dark_theme=ui.build_theme(theme_state, "dark"),
        )
        style_scrollbars(page)  # type: ignore[arg-type]
        for attr in ("theme", "dark_theme"):
            scrollbar_theme = getattr(page, attr).scrollbar_theme
            self.assertIsNotNone(scrollbar_theme)
            # 保留 cs-ui 的桌面几何参数，覆盖配色并修复会裁掉滑块的负外边距
            self.assertEqual(scrollbar_theme.thickness, 4)
            self.assertEqual(scrollbar_theme.radius, 10)
            self.assertEqual(scrollbar_theme.main_axis_margin, 5)
            self.assertEqual(
                scrollbar_theme.cross_axis_margin, _SCROLLBAR_CROSS_AXIS_MARGIN
            )
            self.assertGreaterEqual(scrollbar_theme.cross_axis_margin, 0)
            thumbs = scrollbar_theme.thumb_color or {}
            self.assertIn(ui.ControlState.DEFAULT, thumbs)
            self.assertIn(ui.ControlState.HOVERED, thumbs)
            for value in thumbs.values():
                self.assertNotIn(str(value), {"transparent", "none"})
            tracks = scrollbar_theme.track_color or {}
            self.assertIn(ui.ControlState.DEFAULT, tracks)
            self.assertNotIn(str(next(iter(tracks.values()))), {"transparent", "none"})


if __name__ == "__main__":
    unittest.main()
