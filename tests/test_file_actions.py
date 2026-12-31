"""结果行右键菜单新增动作的回归测试：复制 / 剪切 / 重命名 / 属性 + 快捷键。

覆盖：
- ``models.filename`` 纯规则（非法字符 / 结尾空格与点 / 保留设备名 / 长度 / 扩展名）；
- 剪贴板负载构造（``CF_HDROP`` 的 DROPFILES 头 + UTF-16LE 双 NUL 路径表 / 剪切语义）；
- ``SystemFileOps.rename`` 的真实文件系统行为（成功 / 仅大小写 / 同名冲突 / 非法名 / 丢失）；
- ``ActionsViewModel`` 的重命名流程（校验拦截 / 成功后本地原地更新 + 历史迁移 / 失败保留对话框）；
- ``KeyboardViewModel`` 新快捷键（Ctrl+C / Ctrl+X / F2 只在列表焦点且无对话框时生效）。

不触碰真实剪贴板与属性对话框（那两项由独立验证脚本验证）。
"""

from __future__ import annotations

import asyncio
import os
import shutil
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path and (_SRC / "csearch").exists():
    sys.path.insert(0, str(_SRC))

from csearch.infra.clipboard_files import (  # noqa: E402
    DROPEFFECT_COPY,
    DROPEFFECT_MOVE,
    build_drop_effect,
    build_dropfiles,
)
from csearch.infra.file_ops import SystemFileOps  # noqa: E402
from csearch.models.entities import KeyStroke, ResultItem  # noqa: E402
from csearch.models.enums import DialogKind, Focus  # noqa: E402
from csearch.models.filename import ext_of, invalid_name_reason  # noqa: E402
from csearch.viewmodel.actions import ActionsViewModel  # noqa: E402
from csearch.viewmodel.keyboard import KeyboardViewModel  # noqa: E402
from csearch.viewmodel.selection import SelectionViewModel  # noqa: E402
from csearch.viewmodel.state import AppState  # noqa: E402


def _item(path: str, run_count: int = 0) -> ResultItem:
    name = os.path.basename(path)
    return ResultItem(
        name=name,
        path=os.path.dirname(path),
        full_path=path,
        size=1,
        mtime=None,
        is_folder=False,
        ext=ext_of(name),
        size_str="1 B",
        date_str="",
        run_count=run_count,
    )


# ===================================================================== 纯规则
class FilenameRuleTests(unittest.TestCase):
    def test_valid_names_pass(self) -> None:
        for name in ("readme.txt", "项目 计划.md", ".gitignore", "a.b.c", "x" * 255):
            with self.subTest(name=name):
                self.assertIsNone(invalid_name_reason(name))

    def test_empty_rejected(self) -> None:
        self.assertIsNotNone(invalid_name_reason(""))
        self.assertIsNotNone(invalid_name_reason("   "))

    def test_dot_names_rejected(self) -> None:
        self.assertIsNotNone(invalid_name_reason("."))
        self.assertIsNotNone(invalid_name_reason(".."))

    def test_invalid_chars_rejected(self) -> None:
        for ch in '<>:"/\\|?*':
            with self.subTest(ch=ch):
                self.assertIsNotNone(invalid_name_reason(f"a{ch}b.txt"))
        self.assertIsNotNone(invalid_name_reason("a\x01b.txt"))

    def test_trailing_space_or_dot_rejected(self) -> None:
        self.assertIsNotNone(invalid_name_reason("name "))
        self.assertIsNotNone(invalid_name_reason("name."))

    def test_reserved_device_names_rejected(self) -> None:
        for name in ("CON", "con.txt", "PRN", "NUL.log", "COM1", "LPT9.txt"):
            with self.subTest(name=name):
                self.assertIsNotNone(invalid_name_reason(name))
        self.assertIsNone(invalid_name_reason("COM0"))
        self.assertIsNone(invalid_name_reason("CONSOLE"))

    def test_too_long_rejected(self) -> None:
        self.assertIsNotNone(invalid_name_reason("x" * 256))

    def test_ext_of(self) -> None:
        self.assertEqual(ext_of("A.TXT"), ".txt")
        self.assertEqual(ext_of("archive.tar.gz"), ".gz")
        self.assertEqual(ext_of("noext"), "")
        self.assertEqual(ext_of(".gitignore"), "")


class ClipboardPayloadTests(unittest.TestCase):
    def test_dropfiles_header_and_paths(self) -> None:
        raw = build_dropfiles(["C:\\a\\b.txt", "C:\\中文\\c.txt"])
        self.assertEqual(struct.unpack("<I", raw[0:4])[0], 20)  # pFiles 偏移
        self.assertEqual(struct.unpack("<I", raw[12:16])[0], 0)  # fNC
        self.assertEqual(struct.unpack("<I", raw[16:20])[0], 1)  # fWide
        text = raw[20:].decode("utf-16-le")
        self.assertEqual(text, "C:\\a\\b.txt\0C:\\中文\\c.txt\0\0")

    def test_drop_effect(self) -> None:
        self.assertEqual(struct.unpack("<I", build_drop_effect(False))[0], DROPEFFECT_COPY)
        self.assertEqual(struct.unpack("<I", build_drop_effect(True))[0], DROPEFFECT_MOVE)


# ===================================================================== 文件系统
class RenameFsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="cs_rename_")
        self.ops = SystemFileOps(None)  # type: ignore[arg-type]

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _touch(self, name: str, text: str = "hello") -> str:
        path = os.path.join(self.tmp, name)
        Path(path).write_text(text, encoding="utf-8")
        return path

    def test_rename_success(self) -> None:
        old = self._touch("a.txt")
        new, err = self.ops.rename(old, "b.txt")
        self.assertIsNone(err)
        self.assertEqual(new, os.path.join(self.tmp, "b.txt"))
        self.assertFalse(os.path.exists(old))
        self.assertEqual(Path(new).read_text(encoding="utf-8"), "hello")

    def test_case_only_rename_allowed(self) -> None:
        old = self._touch("Readme.txt")
        new, err = self.ops.rename(old, "readme.txt")
        self.assertIsNone(err)
        self.assertIn("readme.txt", os.listdir(self.tmp))

    def test_existing_target_rejected(self) -> None:
        old = self._touch("a.txt")
        self._touch("taken.txt")
        new, err = self.ops.rename(old, "taken.txt")
        self.assertIsNone(new)
        self.assertIn("已存在", err or "")
        self.assertTrue(os.path.exists(old))

    def test_invalid_name_rejected_before_fs(self) -> None:
        old = self._touch("a.txt")
        new, err = self.ops.rename(old, "bad/name.txt")
        self.assertIsNone(new)
        self.assertEqual(err, invalid_name_reason("bad/name.txt"))
        self.assertTrue(os.path.exists(old))

    def test_missing_source(self) -> None:
        new, err = self.ops.rename(os.path.join(self.tmp, "ghost.txt"), "x.txt")
        self.assertIsNone(new)
        self.assertIn("不存在", err or "")

    def test_unchanged_name_is_noop(self) -> None:
        old = self._touch("a.txt")
        new, err = self.ops.rename(old, "a.txt")
        self.assertEqual((new, err), (old, None))


class RunHistoryRenameTests(unittest.TestCase):
    """重命名后运行次数迁到新路径（临时 SQLite，不碰真实 runs.db）。"""

    def test_rename_moves_count_and_overwrites_stale_target(self) -> None:
        from sqlmodel import create_engine

        from csearch.infra import run_history as rh

        tmp = tempfile.mkdtemp(prefix="cs_hist_")
        previous = rh._engine
        try:
            rh._engine = create_engine(
                f"sqlite:///{Path(tmp, 'runs.db').as_posix()}",
                connect_args={"check_same_thread": False},
            )
            repo = rh.SqliteRunHistory()
            repo.init_db()
            repo.set_count("C:\\old.txt", 5)
            repo.set_count("C:\\existing.txt", 2)
            repo.rename_path("C:\\missing.txt", "C:\\x.txt")  # 旧路径无记录：无操作
            repo.rename_path("C:\\old.txt", "C:\\new.txt")
            self.assertEqual(repo.get_counts(["C:\\new.txt"]), {"C:\\new.txt": 5})
            self.assertEqual(repo.get_counts(["C:\\old.txt"]), {})
            self.assertEqual(repo.get_counts(["C:\\x.txt"]), {})
            # 目标路径已有旧记录：以被重命名文件的次数为准
            repo.rename_path("C:\\new.txt", "C:\\existing.txt")
            self.assertEqual(repo.get_counts(["C:\\existing.txt"]), {"C:\\existing.txt": 5})
            self.assertEqual(repo.get_counts(["C:\\new.txt"]), {})
            # 写入路径可用（时区感知 datetime）：打开 / 手动设次不应静默丢失
            repo.increment(["C:\\existing.txt"])
            self.assertEqual(repo.get_counts(["C:\\existing.txt"]), {"C:\\existing.txt": 6})
        finally:
            rh._engine = previous
            shutil.rmtree(tmp, ignore_errors=True)


# ===================================================================== 视图模型
class _FakeClipboard:
    """Clipboard 端口替身：记录写入文本，可按需返回错误。"""

    def __init__(self, error: str | None = None) -> None:
        self.error = error
        self.texts: list[str] = []

    async def set_text(self, text: str) -> str | None:
        self.texts.append(text)
        return self.error


class _FakeFiles:
    def __init__(self, rename_result=(None, None)) -> None:
        self.calls: list[tuple] = []
        self.rename_result = rename_result
        self.copy_error: str | None = None
        self.cut_error: str | None = None
        self.props_error: str | None = None

    async def rename(self, path: str, new_name: str):
        self.calls.append(("rename", path, new_name))
        return self.rename_result

    async def copy_files(self, items):
        self.calls.append(("copy", len(items)))
        return self.copy_error

    async def cut_files(self, items):
        self.calls.append(("cut", len(items)))
        return self.cut_error

    async def show_properties(self, path: str):
        self.calls.append(("props", path))
        return self.props_error


class _FakeHistory:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def rename_path(self, old_path: str, new_path: str) -> None:
        self.calls.append((old_path, new_path))


class ActionTests(unittest.TestCase):
    def _vm(self, files=None, clipboard: _FakeClipboard | None = None):
        state = AppState()
        files = files or _FakeFiles()
        history = _FakeHistory()
        toasts: list[str] = []
        selection_calls: list[str] = []
        selection = SimpleNamespace(
            selected_items=lambda: list(state.results),
            lead_index=lambda: SelectionViewModel.lead_index(
                SimpleNamespace(state=state)
            ),
        )

        def toast(msg: str) -> None:
            toasts.append(msg)

        if clipboard is None:
            clipboard = _FakeClipboard()
        services = SimpleNamespace(
            files=files, history=history, clipboard=clipboard, toast=toast
        )
        ctx = SimpleNamespace(state=state, services=services, selection=selection)
        vm = ActionsViewModel(ctx)
        return vm, state, files, history, toasts

    def test_request_rename_prefills(self) -> None:
        vm, state, _f, _h, _t = self._vm()
        state.results = [_item("C:\\dir\\a.txt")]
        vm.request_rename(0)
        self.assertEqual(state.dialog, DialogKind.RENAME)
        self.assertEqual(state.rename_path, "C:\\dir\\a.txt")
        self.assertEqual(state.rename_text, "a.txt")

    def test_confirm_rename_invalid_keeps_dialog(self) -> None:
        vm, state, files, _h, toasts = self._vm()
        state.results = [_item("C:\\dir\\a.txt")]
        state.dialog = DialogKind.RENAME
        state.rename_path = "C:\\dir\\a.txt"
        state.rename_text = "bad|name"
        vm.confirm_rename()
        self.assertEqual(state.dialog, DialogKind.RENAME)
        self.assertTrue(any("不能包含" in t for t in toasts))
        self.assertEqual(files.calls, [])

    def test_confirm_rename_success_updates_locally(self) -> None:
        new_path = "C:\\dir\\b.txt"
        files = _FakeFiles(rename_result=(new_path, None))
        vm, state, _f, history, toasts = self._vm(files)
        first = _item("C:\\dir\\a.txt", run_count=7)
        other = _item("C:\\dir\\c.txt")
        state.results = [first, other]
        state.expanded_matches = {"C:\\dir\\a.txt"}
        state.dialog = DialogKind.RENAME
        state.rename_path = "C:\\dir\\a.txt"
        state.rename_text = "b.txt"

        async def run() -> None:
            vm.confirm_rename()
            await asyncio.sleep(0.05)

        asyncio.run(run())
        self.assertIsNone(state.dialog)
        self.assertEqual(state.results[0].name, "b.txt")
        self.assertEqual(state.results[0].full_path, new_path)
        self.assertEqual(state.results[0].ext, ".txt")
        self.assertEqual(state.results[0].run_count, 7)  # 次数不丢
        self.assertIs(state.results[1], other)  # 其它行复用同一对象（零重建）
        self.assertEqual(state.expanded_matches, {new_path})
        self.assertEqual(history.calls, [("C:\\dir\\a.txt", new_path)])
        self.assertTrue(any("已重命名为" in t for t in toasts))

    def test_confirm_rename_failure_keeps_dialog(self) -> None:
        files = _FakeFiles(rename_result=(None, "同一文件夹下已存在同名文件或文件夹"))
        vm, state, _f, history, toasts = self._vm(files)
        state.results = [_item("C:\\dir\\a.txt")]
        state.dialog = DialogKind.RENAME
        state.rename_path = "C:\\dir\\a.txt"
        state.rename_text = "taken.txt"

        async def run() -> None:
            vm.confirm_rename()
            await asyncio.sleep(0.05)

        asyncio.run(run())
        self.assertEqual(state.dialog, DialogKind.RENAME)
        self.assertEqual(state.results[0].name, "a.txt")
        self.assertEqual(history.calls, [])
        self.assertTrue(any("重命名失败" in t for t in toasts))

    def test_unchanged_name_closes_without_fs(self) -> None:
        vm, state, files, _h, _t = self._vm()
        state.results = [_item("C:\\dir\\a.txt")]
        state.dialog = DialogKind.RENAME
        state.rename_path = "C:\\dir\\a.txt"
        state.rename_text = "a.txt"
        vm.confirm_rename()
        self.assertIsNone(state.dialog)
        self.assertEqual(files.calls, [])

    def test_copy_paths_writes_newline_joined_text(self) -> None:
        clipboard = _FakeClipboard()
        vm, state, _f, _h, toasts = self._vm(clipboard=clipboard)
        state.results = [_item("C:\\dir\\a.txt"), _item("C:\\dir\\b.txt")]

        asyncio.run(vm.copy_paths())

        self.assertEqual(clipboard.texts, ["C:\\dir\\a.txt\nC:\\dir\\b.txt"])
        self.assertTrue(any("已复制 2 个完整路径" in t for t in toasts))

    def test_copy_names_writes_newline_joined_names(self) -> None:
        clipboard = _FakeClipboard()
        vm, state, _f, _h, toasts = self._vm(clipboard=clipboard)
        state.results = [_item("C:\\dir\\a.txt"), _item("C:\\dir\\b.txt")]

        asyncio.run(vm.copy_names())

        self.assertEqual(clipboard.texts, ["a.txt\nb.txt"])
        self.assertTrue(any("已复制 2 个文件名" in t for t in toasts))

    def test_copy_reports_clipboard_error(self) -> None:
        clipboard = _FakeClipboard(error="剪贴板被占用")
        vm, state, _f, _h, toasts = self._vm(clipboard=clipboard)
        state.results = [_item("C:\\dir\\a.txt")]

        asyncio.run(vm.copy_paths())

        self.assertEqual(clipboard.texts, ["C:\\dir\\a.txt"])
        self.assertTrue(any("复制失败：剪贴板被占用" in t for t in toasts))

    def test_copy_without_selection_toasts_hint(self) -> None:
        clipboard = _FakeClipboard()
        vm, _state, _f, _h, toasts = self._vm(clipboard=clipboard)

        asyncio.run(vm.copy_paths())

        self.assertEqual(clipboard.texts, [])
        self.assertIn("未选中任何文件", toasts)

    def test_copy_cut_and_properties(self) -> None:
        vm, state, files, _h, toasts = self._vm()
        state.results = [_item("C:\\dir\\a.txt"), _item("C:\\dir\\b.txt")]

        async def run() -> None:
            await vm.copy_files()
            await vm.cut_files()
            await vm.show_properties(1)

        asyncio.run(run())
        self.assertEqual(
            files.calls,
            [("copy", 2), ("cut", 2), ("props", "C:\\dir\\b.txt")],
        )
        self.assertTrue(any("已复制 2 项" in t for t in toasts))
        self.assertTrue(any("已剪切 2 项" in t for t in toasts))


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def run_search(self, **kwargs) -> None:
        self.calls.append(("search",))

    async def copy_paths(self) -> None:
        self.calls.append(("copy_paths",))

    async def reveal_selected(self) -> None:
        self.calls.append(("reveal",))

    async def copy_files(self) -> None:
        self.calls.append(("copy_files",))

    async def cut_files(self) -> None:
        self.calls.append(("cut_files",))

    def request_rename(self, index: int) -> None:
        self.calls.append(("rename", index))

    async def open_selected(self) -> None:
        self.calls.append(("open",))

    async def delete_selected(self) -> None:
        self.calls.append(("delete",))

    async def scroll_results(self, *args, **kwargs) -> None:
        self.calls.append(("scroll",))

    def set_query(self, text: str, run: bool = True) -> None:
        self.calls.append(("set_query", text))

    def close(self) -> None:
        self.calls.append(("menu.close",))


class ShortcutTests(unittest.TestCase):
    def _keyboard(self, focus: Focus, dialog=None, closed_at: float = 0.0):
        state = AppState()
        state.results = [_item("C:\\dir\\a.txt"), _item("C:\\dir\\b.txt")]
        state.selected, state.anchor = {1}, 1
        state.focus = focus
        state.dialog = dialog
        records = _Recorder()
        services = SimpleNamespace(dialog_closed_at=closed_at)
        sel_ctx = SimpleNamespace(state=state, services=services)
        selection = SelectionViewModel(sel_ctx)
        ctx = SimpleNamespace(
            state=state,
            services=services,
            selection=selection,
            search=records,
            actions=records,
            menu=records,
        )
        return KeyboardViewModel(ctx), records, state

    def test_ctrl_c_copies_files_in_list_focus(self) -> None:
        kb, rec, _ = self._keyboard(Focus.LIST)
        asyncio.run(kb.handle(KeyStroke("c", True)))
        self.assertEqual(rec.calls, [("copy_files",)])

    def test_ctrl_x_cuts_files_in_list_focus(self) -> None:
        kb, rec, _ = self._keyboard(Focus.LIST)
        asyncio.run(kb.handle(KeyStroke("x", True)))
        self.assertEqual(rec.calls, [("cut_files",)])

    def test_copy_shortcuts_do_not_fire_in_search_focus(self) -> None:
        kb, rec, _ = self._keyboard(Focus.SEARCH)
        asyncio.run(kb.handle(KeyStroke("c", True)))
        asyncio.run(kb.handle(KeyStroke("x", True)))
        self.assertEqual(rec.calls, [])

    def test_ctrl_a_does_not_select_results_in_search_focus(self) -> None:
        # 回归：搜索框聚焦时 Ctrl+A 必须留给输入框「全选文字」，页面不得全选结果
        kb, rec, state = self._keyboard(Focus.SEARCH)
        state.selected = set()
        asyncio.run(kb.handle(KeyStroke("a", True)))
        self.assertEqual(state.selected, set())
        self.assertEqual(state.focus, Focus.SEARCH)
        self.assertEqual(rec.calls, [])
        # 已有选中也不得被扩大成全选
        state.selected, state.anchor = {1}, 1
        asyncio.run(kb.handle(KeyStroke("a", True)))
        self.assertEqual(state.selected, {1})

    def test_ctrl_a_selects_all_results_in_list_focus(self) -> None:
        kb, rec, state = self._keyboard(Focus.LIST)
        state.selected = set()
        asyncio.run(kb.handle(KeyStroke("a", True)))
        self.assertEqual(state.selected, {0, 1})
        self.assertEqual(state.anchor, 0)
        self.assertEqual(rec.calls, [])

    def test_page_shortcuts_blocked_in_search_focus_except_allowlist(self) -> None:
        # Ctrl+D / Ctrl+E / F2 / Delete 都不得在搜索框焦点下误触
        kb, rec, state = self._keyboard(Focus.SEARCH)
        for stroke in (
            KeyStroke("d", True),
            KeyStroke("e", True),
            KeyStroke("f2"),
            KeyStroke("delete"),
            KeyStroke("enter"),
        ):
            asyncio.run(kb.handle(stroke))
        self.assertEqual(rec.calls, [])
        self.assertEqual(state.selected, {1})
        # 白名单：F5 刷新搜索、Esc 清空查询、↓ 进列表选中首行
        asyncio.run(kb.handle(KeyStroke("f5")))
        self.assertEqual(rec.calls[-1], ("search",))
        asyncio.run(kb.handle(KeyStroke("escape")))
        self.assertEqual(rec.calls[-1], ("set_query", ""))
        asyncio.run(kb.handle(KeyStroke("arrowdown")))
        self.assertEqual(state.selected, {0})
        self.assertEqual(state.focus, Focus.LIST)

    def test_copy_shortcuts_blocked_when_dialog_open(self) -> None:
        kb, rec, _ = self._keyboard(Focus.LIST, dialog=DialogKind.RENAME)
        asyncio.run(kb.handle(KeyStroke("c", True)))
        asyncio.run(kb.handle(KeyStroke("x", True)))
        self.assertEqual(rec.calls, [])

    def test_f2_renames_lead_row(self) -> None:
        kb, rec, _ = self._keyboard(Focus.LIST)
        asyncio.run(kb.handle(KeyStroke("f2")))
        self.assertEqual(rec.calls, [("rename", 1)])

    def test_f2_only_in_list_focus(self) -> None:
        kb, rec, _ = self._keyboard(Focus.SEARCH)
        asyncio.run(kb.handle(KeyStroke("f2")))
        self.assertEqual(rec.calls, [])

    def test_dialog_blocks_page_shortcuts(self) -> None:
        # 模态对话框打开时：Enter / Delete 不得作用到背后的列表
        kb, rec, state = self._keyboard(Focus.LIST, dialog=DialogKind.RENAME)
        asyncio.run(kb.handle(KeyStroke("enter")))
        asyncio.run(kb.handle(KeyStroke("delete")))
        asyncio.run(kb.handle(KeyStroke("c", True)))
        self.assertEqual(rec.calls, [])
        self.assertEqual(state.dialog, DialogKind.RENAME)

    def test_escape_closes_dialog(self) -> None:
        kb, rec, state = self._keyboard(Focus.LIST, dialog=DialogKind.RENAME)
        asyncio.run(kb.handle(KeyStroke("escape")))
        self.assertIsNone(state.dialog)
        self.assertEqual(rec.calls, [])

    def test_enter_swallowed_right_after_dialog_closes(self) -> None:
        # 提交事件先关闭对话框、同一个 Enter 的页面事件紧随其后：吞掉，不打开文件
        import time

        kb, rec, _ = self._keyboard(Focus.LIST, closed_at=time.monotonic())
        asyncio.run(kb.handle(KeyStroke("enter")))
        self.assertEqual(rec.calls, [])
        # 冷却期之外（时间较早）则正常打开
        kb, rec, _ = self._keyboard(Focus.LIST, closed_at=time.monotonic() - 5)
        asyncio.run(kb.handle(KeyStroke("enter")))
        self.assertEqual(rec.calls, [("open",)])


class LeadIndexTests(unittest.TestCase):
    def test_lead_index_prefers_anchor_then_first_selected(self) -> None:
        state = AppState()
        state.results = [_item("C:\\a"), _item("C:\\b"), _item("C:\\c")]
        vm = SelectionViewModel(SimpleNamespace(state=state, services=SimpleNamespace()))
        state.selected, state.anchor = set(), -1
        self.assertEqual(vm.lead_index(), -1)
        state.selected, state.anchor = {2, 1}, 2
        self.assertEqual(vm.lead_index(), 2)
        state.anchor = -1
        self.assertEqual(vm.lead_index(), 1)


if __name__ == "__main__":
    unittest.main()