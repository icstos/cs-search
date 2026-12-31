"""UI 基线回归：cs-ui 1.2.2 / flet 1.2.2 的依赖下限与渲染期无弃用字段。

对应 cs-ui 近期更新（当前基线 V1.2.2）：

1. **依赖基线**：``pyproject.toml`` 只声明 ``cs-ui>=1.2.2,<1.3``（cs-ui 自带同系列
   flet 1.2.x），门槛与 cs-ui 自己的 ``ui.version.FLET_MIN`` / ``FLET_SERIES``
   咬合，不抄死版本号；``src/csearch/__init__.py`` 与 ``pyproject.toml`` 的版本号
   同值。
2. **键名归一**：flet 1.2 的 ``KeyboardEvent.key`` 是 ``KeyboardKey`` 枚举（str 子类，
   值与字符串相同），``normalize_key`` / ``to_key_stroke`` 对枚举与普通字符串给出
   同一结果。
3. **分段控件**：``SegmentedButton.selected`` 是 ``set[str]``；``_picked_value``
   同时接受回调载荷 ``e.data``（列表）与控件 ``selected``（集合）。
4. **不碰弃用字段 / 不直接依赖 flet**：把搜索栏、设置四页、对话框、结果行、菜单的
   控件树建出来，用 flet 自己的 ``validate`` 逐个跑，``DeprecationWarning`` 即红灯；
   源码级 AST 再拦住已弃用输入边框字段、旧 ``InputBorder`` 成员与直接 ``import flet``。
5. **组件参数面契约**：cs-ui 把部分组件从 flet 子类改成函数构建器后（如
   ``ProgressBar`` 只接受 progress / role / 配色 / 尺寸），旧定位或旧字段名会直接抛
   ``TypeError``；AST 逐调用点对账当前签名，避免只在渲染到对应分支时才炸。
"""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import re
import sys
import tomllib
import types
import unittest
import warnings
from pathlib import Path
from unittest import mock

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path and (_SRC / "csearch").exists():
    sys.path.insert(0, str(_SRC))

from csearch import __version__ as csearch_version
from csearch.infra.ui_events import normalize_key, to_key_stroke
from csearch.models.constants import CATEGORIES
from csearch.models.entities import MatchCard
from csearch.view.dialogs import (
    _dialog_shell,
    _picked_value,
    _settings_shell,
)
from csearch.view.menu import _hint, _separator
from csearch.view.results import (
    _content_card,
    _empty_hint,
    _indexing_card,
    _match_card,
    _match_toggle,
    _search_progress_bar,
    _table_header,
)
from csearch.view.searchbar import _dropdown, _search_field
from csearch.viewmodel.state import AppState

ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = ROOT / "src" / "csearch"

#: flet 1.2 起弃用（1.3.0 删除）的 FormFieldControl 边框字段。
_DEPRECATED_BORDER_KWARGS = frozenset(
    {
        "border_radius",
        "border_color",
        "border_width",
        "focused_border_color",
        "focused_border_width",
    }
)
#: flet 1.2 起弃用的旧 InputBorder 枚举成员（改由 OutlineInputBorder 等类表达）。
_LEGACY_INPUT_BORDER_MEMBERS = frozenset({"OUTLINE", "UNDERLINE", "NONE"})
#: 输入类控件名（只有它们在 ``border=`` 之外传边框字段才算弃用；Container 的
#: ``border_radius`` 是合法属性，AST 不能一刀切）。
_INPUT_CONTROLS = frozenset({"TextField", "Dropdown", "Input", "SelectBox"})


# ── ① 依赖基线 ── #


def _version_tuple(text: str) -> tuple[int, int, int]:
    """``"1.2.1"`` / ``"1.3"`` → ``(1, 2, 0)`` / ``(1, 3, 0)``。"""
    parts = re.findall(r"\d+", text)[:3]
    return tuple(int(p) for p in (parts + ["0", "0", "0"])[:3])  # type: ignore[return-value]


def _cs_ui_requirement() -> tuple[str, dict[str, str], list[str]]:
    """读 ``pyproject.toml``：返回 (cs-ui 原始依赖, 比较符→版本, 全部依赖包名)。"""
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps: list[str] = list(pyproject["project"]["dependencies"])
    raw = next((d for d in deps if d.strip().lower().startswith("cs-ui")), "")
    spec = raw.strip()[len("cs-ui") :].strip()
    clauses = {
        op: version
        for op, version in re.findall(r"(>=|<=|==|>|<)\s*([0-9][0-9A-Za-z.\-+]*)", spec)
    }
    names = [
        re.match(r"^\s*([A-Za-z0-9_.-]+)", d).group(1).lower()  # type: ignore[union-attr]
        for d in deps
    ]
    return raw, clauses, names


class DependencyBaselineTests(unittest.TestCase):
    """cs-ui 1.2.2 / flet 1.2.x 的声明与安装事实一致。"""

    def test_cs_ui_floor_and_ceiling_match_cs_ui_supported_flet_series(self) -> None:
        from ui import __version__ as ui_version
        from ui.version import FLET_MIN, FLET_SERIES

        raw, clauses, _ = _cs_ui_requirement()
        self.assertTrue(raw, "pyproject.toml 缺少 cs-ui 依赖")
        self.assertIn(">=", clauses, raw)
        self.assertIn("<", clauses, raw)

        lower = _version_tuple(clauses[">="])
        upper = _version_tuple(clauses["<"])
        major, minor = (int(p) for p in FLET_SERIES.split(".")[:2])
        next_series = (major, minor + 1, 0)

        self.assertLessEqual(
            lower, _version_tuple(FLET_MIN), "下限没覆盖 cs-ui 的 FLET_MIN"
        )
        self.assertEqual(upper, next_series, "上界应与 cs-ui 的 FLET_SERIES 一致")
        # 手上装的 cs-ui 必须落在声明范围内（声明的下限不能比当前还新）
        current = _version_tuple(ui_version)
        self.assertGreaterEqual(current, lower)
        self.assertLess(current, upper)

    def test_flet_is_not_declared_directly(self) -> None:
        """UI 只声明 cs-ui 这一个门面（flet 由 cs-ui 自带版本约束）。"""
        _, _, names = _cs_ui_requirement()
        offenders = [n for n in names if n == "flet" or n.startswith("flet-")]
        self.assertEqual(offenders, [], f"不应直接声明 flet 依赖：{offenders}")

    def test_package_version_matches_pyproject(self) -> None:
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(csearch_version, pyproject["project"]["version"])

    def test_pyperclip_removed(self) -> None:
        """文本剪贴板改走 cs-ui Clipboard：依赖声明与源码里都不再出现 pyperclip。"""
        _, _, names = _cs_ui_requirement()
        self.assertNotIn("pyperclip", names)
        offenders: list[str] = []
        paths = [*sorted(SOURCE_ROOT.rglob("*.py")), ROOT / "app.py"]
        for path in paths:
            if "pyperclip" in path.read_text(encoding="utf-8"):
                offenders.append(str(path.relative_to(ROOT)))
        self.assertEqual(offenders, [], f"源码仍引用 pyperclip：{offenders}")

    def test_send2trash_removed(self) -> None:
        """回收站改走 Win32 Shell API：依赖声明与源码里都不再出现第三方回收站库。"""
        _, _, names = _cs_ui_requirement()
        self.assertNotIn("send2trash", names)
        offenders: list[str] = []
        paths = [*sorted(SOURCE_ROOT.rglob("*.py")), ROOT / "app.py"]
        for path in paths:
            if "send2trash" in path.read_text(encoding="utf-8").lower():
                offenders.append(str(path.relative_to(ROOT)))
        self.assertEqual(offenders, [], f"源码仍引用 send2trash：{offenders}")


# ── ② 键盘事件归一 ── #


class KeyboardEventNormalizationTests(unittest.TestCase):
    """flet 1.2 的 KeyboardKey 枚举与普通字符串键名都能归一到业务键名。"""

    def test_keyboard_key_enum_matches_plain_string(self) -> None:
        import ui

        cases = [
            (ui.KeyboardKey.ESCAPE, "escape"),
            (ui.KeyboardKey.ARROW_DOWN, "arrowdown"),
            (ui.KeyboardKey.ARROW_UP, "arrowup"),
            (ui.KeyboardKey.ENTER, "enter"),
            (ui.KeyboardKey.DELETE, "delete"),
            (ui.KeyboardKey.PAGE_DOWN, "pagedown"),
            (ui.KeyboardKey.PAGE_UP, "pageup"),
            (ui.KeyboardKey.HOME, "home"),
            (ui.KeyboardKey.END, "end"),
            (ui.KeyboardKey.F2, "f2"),
            (ui.KeyboardKey.F5, "f5"),
        ]
        for key, expected in cases:
            with self.subTest(key=key):
                self.assertEqual(normalize_key(key), expected)
                self.assertEqual(normalize_key(str(key)), expected)
                stroke = to_key_stroke(types.SimpleNamespace(key=key, ctrl=False))
                self.assertEqual((stroke.key, stroke.ctrl), (expected, False))

    def test_unknown_keys_and_empty_values_stay_safe(self) -> None:
        self.assertEqual(normalize_key("A"), "a")
        self.assertEqual(normalize_key(""), "")
        self.assertEqual(normalize_key(None), "")
        self.assertEqual(
            to_key_stroke(types.SimpleNamespace(key=None, ctrl=True)).key, ""
        )
        self.assertTrue(to_key_stroke(types.SimpleNamespace(key="F5", ctrl=True)).ctrl)


# ── ③ 分段控件集合语义 ── #


class SegmentedValueTests(unittest.TestCase):
    """flet 1.2 起 selected 是 set[str]，e.data 仍是列表，两个来源都能取到值。"""

    def test_event_payload_list_wins(self) -> None:
        event = types.SimpleNamespace(
            data=["dark"], control=types.SimpleNamespace(selected={"light"})
        )
        self.assertEqual(_picked_value(event), "dark")

    def test_falls_back_to_control_selected_set(self) -> None:
        event = types.SimpleNamespace(
            data=[], control=types.SimpleNamespace(selected={"system"})
        )
        self.assertEqual(_picked_value(event), "system")

    def test_empty_selection_returns_empty_string(self) -> None:
        event = types.SimpleNamespace(
            data=None, control=types.SimpleNamespace(selected=set())
        )
        self.assertEqual(_picked_value(event), "")


# ── ④ 控件树里没有弃用字段 ── #


def _collect_controls(node: object, found: list[object]) -> list[object]:
    """按渲染路径收齐控件：遇到还没渲染的组件先 ``before_update`` 出它的树。"""
    from flet.components.component import Component
    from flet.controls.control import Control

    if node is None:
        return found
    if isinstance(node, Control):
        found.append(node)
        for field in dataclasses.fields(node):
            if not field.name.startswith("_"):
                _collect_controls(getattr(node, field.name, None), found)
    elif isinstance(node, Component):
        if node._b is None:
            node.before_update()
        _collect_controls(node._b, found)
    elif dataclasses.is_dataclass(node):
        for field in dataclasses.fields(node):
            if not field.name.startswith("_"):
                _collect_controls(getattr(node, field.name, None), found)
    elif isinstance(node, (list, tuple)):
        for item in node:
            _collect_controls(item, found)
    return found


class BuiltUiDeprecationTests(unittest.TestCase):
    """用 flet 自己的 validate 扫一遍界面控件树：弃用字段直接红灯。"""

    def _surfaces(self) -> list[object]:
        import ui

        ctx = mock.MagicMock()
        ctx.state = AppState()
        ctx.state.engine_progress = 0.5
        ctx.services.select_on_focus = False

        surfaces: list[object] = [
            _dropdown(ctx, "category", "all", CATEGORIES, 124),
            _search_field(ctx, ""),
            _table_header(ctx),
            _match_card(MatchCard(1, "前文 ", "命中", " 后文"), False),
            _match_toggle(ctx, 0, "展开全部 3 处", False, False),
            _empty_hint("name"),
            _empty_hint("content", r"C:\work"),
            _separator(),
            _hint("Ctrl+E"),
            _hint("双击路径"),
            _search_progress_bar(),
            _indexing_card(ctx),
            _content_card(
                "正在建立内容索引",
                "正在为文本文档建立内容索引，稍等即可搜索",
                ui.Icons.HOURGLASS_TOP,
                ui.Colors.PRIMARY,
                progress=0.5,
            ),
            _dialog_shell(
                "标题", ui.Column(controls=[ui.Text("正文")]), [ui.TextButton("取消")]
            ),
        ]
        # 带回选态分支的搜索框（TextSelection 分支）
        ctx.services.select_on_focus = True
        surfaces.append(_search_field(ctx, "abc"))
        # 设置四页：常规（Switch / TextField）、外观（SegmentedButton）、搜索、内容搜索
        for tab in ("general", "appearance", "search", "content"):
            ctx.state.settings_tab = tab
            surfaces.append(_settings_shell(ctx))
        return surfaces

    def test_no_flet_deprecated_fields_in_built_controls(self) -> None:
        from flet.utils.validation import validate

        controls: list[object] = []
        for surface in self._surfaces():
            _collect_controls(surface, controls)

        # 守卫一下守卫本身：选择性收齐的关键控件必须在树里，防「空跑通过」
        names = {type(c).__name__ for c in controls}
        self.assertGreater(len(controls), 200)
        self.assertTrue(
            {"TextField", "Dropdown", "SegmentedButton", "Switch", "AlertDialog"}
            <= names,
            f"控件树没覆盖关键控件：{sorted(names)}",
        )

        offenders: list[str] = []
        for control in controls:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                validate(control)
            offenders += [
                f"{type(control).__name__}: {warning.message}"
                for warning in caught
                if issubclass(warning.category, DeprecationWarning)
            ]
        self.assertEqual(
            offenders,
            [],
            "用了 flet 已弃用的字段（1.3.0 会移除）：\n" + "\n".join(offenders),
        )


class SearchProgressBarTests(unittest.TestCase):
    """搜索结果顶部的 2px 进度条：定位在容器上，进度条本身只收 cs-ui 新参数。"""

    def test_overlay_positions_through_container(self) -> None:
        import ui

        bar = _search_progress_bar()
        self.assertIsInstance(bar, ui.Container)
        self.assertEqual((bar.left, bar.top, bar.right), (0, 0, 0))
        self.assertEqual(bar.height, 2)
        self.assertTrue(bar.ignore_interactions)
        self.assertIsNotNone(bar.content)


class CsUiCallContractTests(unittest.TestCase):
    """源码里所有 ``ui.Component(...)`` 调用都与当前 cs-ui 签名兼容。

    cs-ui 近期把部分组件从 ``ft.control`` 子类改成函数构建器（例如 ProgressBar），
    参数面由「继承 flet 全部字段」收窄为显式白名单；再传 ``left=`` / ``value=`` 之类
    的旧字段会在渲染时抛 ``TypeError``。这里用 ``inspect.signature`` 逐调用点对账，
    避免同类回归只靠运行到对应分支才暴露。
    """

    def test_ui_component_calls_accept_keywords(self) -> None:
        import inspect

        import ui

        offenders: list[str] = []
        paths = [*sorted(SOURCE_ROOT.rglob("*.py")), ROOT / "app.py"]
        for path in paths:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn = node.func
                if not (
                    isinstance(fn, ast.Attribute)
                    and isinstance(fn.value, ast.Name)
                    and fn.value.id == "ui"
                ):
                    continue
                obj = getattr(ui, fn.attr, None)
                if obj is None:
                    continue
                module = getattr(obj, "__module__", "") or ""
                if not module.startswith("ui."):
                    continue  # flet 原生控件交给上面的 validate 兜底
                try:
                    sig = inspect.signature(obj)
                except (TypeError, ValueError):
                    continue
                if any(p.kind is p.VAR_KEYWORD for p in sig.parameters.values()):
                    continue
                accepted = {
                    p.name
                    for p in sig.parameters.values()
                    if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)
                }
                for kw in node.keywords:
                    if kw.arg is not None and kw.arg not in accepted:
                        offenders.append(
                            f"{path.name}:{node.lineno}: ui.{fn.attr}({kw.arg}=…)"
                        )
        self.assertEqual(
            offenders, [], "cs-ui 组件不接受的参数：\n" + "\n".join(offenders)
        )


class RowGestureLayerTests(unittest.TestCase):
    """行内手势分层：只有「路径」列自带 GestureDetector，其余列交行外层统一接。

    每行少 5 层控件（20 → 16 个），首次出结果的冷构建 116 → ~80ms；按列双击语义不变
    （路径列→打开所在文件夹，其余列→打开条目）。
    """

    @staticmethod
    def _item() -> object:
        from csearch.models.entities import ResultItem

        return ResultItem(
            name="a.txt",
            path="C:\\x",
            full_path="C:\\x\\a.txt",
            size=1,
            mtime=None,
            is_folder=False,
            ext=".txt",
            size_str="1 B",
            date_str="",
        )

    def test_only_path_cell_owns_a_gesture_detector(self) -> None:
        import ui

        from csearch.models.constants import columns_for
        from csearch.view.results import _row_cells

        ctx = mock.MagicMock()
        ctx.state = AppState()
        item = self._item()
        cells = _row_cells(ctx, item, 3, False)  # type: ignore[arg-type]
        cols = [col for col, _title, _align in columns_for(ctx.state.scope)]
        self.assertEqual(len(cells), len(cols))
        with_gesture = [
            col for col, cell in zip(cols, cells) if isinstance(cell, ui.GestureDetector)
        ]
        self.assertEqual(with_gesture, ["path"])
        # 路径列单击带列名（双击据此走「打开所在文件夹」）；其余列不挂内层手势
        path_cell = cells[cols.index("path")]
        self.assertIsNotNone(path_cell.on_tap)
        path_cell.on_tap(None)
        ctx.selection.on_row_click.assert_called_with(3, "path")


class UiClipboardAdapterTests(unittest.TestCase):
    """把 cs-ui ``Clipboard`` 服务适配成 Clipboard 端口。"""

    def test_set_text_success_and_error(self) -> None:
        from csearch.models.ports import Clipboard
        from csearch.view.app import UiClipboard

        class _Service:
            def __init__(self, error: Exception | None = None) -> None:
                self.error = error
                self.texts: list[str] = []

            async def set(self, value: str) -> None:
                if self.error is not None:
                    raise self.error
                self.texts.append(value)

        ok = _Service()
        adapter = UiClipboard(ok)  # type: ignore[arg-type]
        self.assertIsInstance(adapter, Clipboard)
        self.assertIsNone(asyncio.run(adapter.set_text("C:\\a.txt")))
        self.assertEqual(ok.texts, ["C:\\a.txt"])

        broken = UiClipboard(_Service(RuntimeError("")))  # type: ignore[arg-type]
        self.assertEqual(asyncio.run(broken.set_text("x")), "RuntimeError")
        closed = UiClipboard(_Service(TimeoutError("超时")))  # type: ignore[arg-type]
        self.assertEqual(asyncio.run(closed.set_text("x")), "超时")


# ── ⑤ 源码级护栏 ── #


class SourceContractScanTests(unittest.TestCase):
    """AST 扫描：弃用输入边框字段、旧 InputBorder 成员、直接 import flet 不得回流。"""

    @staticmethod
    def _ui_chain(node: ast.AST) -> list[str]:
        """把 ``ui.ft.TextField`` 之类的属性链拆成 ["ui", "ft", "TextField"]。"""
        parts: list[str] = []
        while isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        if isinstance(node, ast.Name):
            parts.append(node.id)
        return list(reversed(parts))

    def test_no_deprecated_input_border_fields_or_legacy_members(self) -> None:
        offenders: list[str] = []
        for path in sorted(SOURCE_ROOT.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    chain = self._ui_chain(node.func)
                    is_input_control = (
                        len(chain) == 2
                        and chain[0] == "ui"
                        and chain[1] in _INPUT_CONTROLS
                    ) or (
                        len(chain) == 3
                        and chain[0] == "ui"
                        and chain[1] == "ft"
                        and chain[2] in _INPUT_CONTROLS
                    )
                    if is_input_control:
                        for kw in node.keywords:
                            if kw.arg in _DEPRECATED_BORDER_KWARGS:
                                offenders.append(
                                    f"{path.name}:{node.lineno}: "
                                    f"{'.'.join(chain)}({kw.arg}=…)"
                                )
                if isinstance(node, ast.Attribute):
                    chain = self._ui_chain(node)
                    if (
                        len(chain) == 3
                        and chain[0] == "ui"
                        and chain[1] == "InputBorder"
                        and chain[2] in _LEGACY_INPUT_BORDER_MEMBERS
                    ) or (
                        len(chain) == 4
                        and chain[:2] == ["ui", "ft"]
                        and chain[2] == "InputBorder"
                        and chain[3] in _LEGACY_INPUT_BORDER_MEMBERS
                    ):
                        offenders.append(
                            f"{path.name}:{node.lineno}: {'.'.join(chain)}"
                        )
        self.assertEqual(
            offenders, [], "弃用的输入框边框写法：\n" + "\n".join(offenders)
        )

    def test_source_never_imports_flet_directly(self) -> None:
        offenders: list[str] = []
        for path in sorted(SOURCE_ROOT.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "flet" or alias.name.startswith("flet."):
                            offenders.append(
                                f"{path.name}:{node.lineno}: import {alias.name}"
                            )
                elif isinstance(node, ast.ImportFrom):
                    module = node.module or ""
                    if module == "flet" or module.startswith("flet."):
                        offenders.append(
                            f"{path.name}:{node.lineno}: from {module} import …"
                        )
        self.assertEqual(
            offenders, [], "源码不应直接依赖 flet：\n" + "\n".join(offenders)
        )

    def test_same_name_compat_facade_is_whitelisted(self) -> None:
        """``ui.ft.X`` 只允许 dialogs.py 的 Switch（cs-ui 同名 Switch 语义不同）。"""
        allowed = {("dialogs.py", "Switch")}
        offenders: list[str] = []
        for path in sorted(SOURCE_ROOT.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute):
                    chain = self._ui_chain(node)
                    if len(chain) == 3 and chain[:2] == ["ui", "ft"]:
                        if (path.name, chain[2]) not in allowed:
                            offenders.append(
                                f"{path.name}:{node.lineno}: {'.'.join(chain)}"
                            )
        self.assertEqual(
            offenders, [], "未登记的 ui.ft 直通用法：\n" + "\n".join(offenders)
        )


if __name__ == "__main__":
    unittest.main()
