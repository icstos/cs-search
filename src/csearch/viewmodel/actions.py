"""文件动作视图模型：打开 / 定位 / 复制 / 删除 / 打开文件夹 / 运行次数 / 索引补救。

全部系统调用交给 service 层入线程池；本层只负责「把结果翻译成状态与提示」，
删除默认移入回收站、无需确认，删除后本地即时移除并选中下一项，再后台重查同步。
"""

from __future__ import annotations

import asyncio
import ntpath
from dataclasses import replace
from typing import TYPE_CHECKING

from csearch.models.entities import ResultItem
from csearch.models.enums import DialogKind
from csearch.models.filename import ext_of, invalid_name_reason

if TYPE_CHECKING:
    from csearch.viewmodel.context import AppContext


class ActionsViewModel:
    """结果相关的用户动作。"""

    def __init__(self, ctx: AppContext) -> None:
        self._ctx = ctx
        self._s = ctx.services
        self.state = ctx.state
        #: 重命名进行中（防重复提交：第一次还在等文件系统，第二次又会撞旧路径）
        self._renaming = False

    # ------------------------------------------------------------------ 运行次数
    def request_run_count(self, index: int) -> None:
        """右键设置运行次数：打开输入对话框。"""
        if 0 <= index < len(self.state.results):
            item = self.state.results[index]
            self.state.run_count_path = item.full_path
            self.state.run_count_text = str(item.run_count)
            self.state.dialog = DialogKind.RUN_COUNT

    def confirm_run_count(self) -> None:
        """确认设置运行次数（写库与回查放后台，避免点「确定」时卡一下）。"""
        try:
            count = max(0, int(self.state.run_count_text.strip() or "0"))
        except ValueError:
            self._s.toast("请输入有效的非负整数")
            return
        if not self.state.run_count_path:
            return
        asyncio.create_task(self._apply_run_count(self.state.run_count_path, count))

    async def _apply_run_count(self, path: str, count: int) -> None:
        await self._s.history.set_count(path, count)
        await self._refresh_run_counts([path])
        self.state.dialog = None
        self._s.toast(f"已设置运行次数：{count}")

    async def _refresh_run_counts(self, paths: list[str]) -> None:
        """打开/设置次数后批量回查并刷新显示值（单次查询，避免逐行查库）。

        **必须换成新对象，不能原地改字段**（改前先读，这里踩过坑）：flet 的两道变更
        判定都走 `==` —— ``Observable.__setattr__`` 里的 ``value_equal``（不等才发通知）
        与 ``use_memo`` 里的 ``shallow_compare_args``（相等就复用上次的控件树）。
        旧实现是「原地改 row.run_count，再 state.results = list(state.results)」：改完
        之后新旧列表装的是同一批**已经改过的**对象，`==` 恒为真 → 不发通知、memo 不
        重算，界面上的次数永远停在旧值（数据库里其实早就加了）。症状就是
        「双击打开后次数没加一」。
        换新对象后三件事同时成立：`!=` 成立（发通知 + memo 重算）、行缓存键里的
        id 与次数都变了（只重建这一行）、未动的行保持同一性（其余行零重绘）。
        """
        touched = {p for p in paths if p}
        if not touched:
            return
        counts = await self._s.history.get_counts(touched)
        if not counts:
            return
        rows: list[ResultItem] = []
        changed = False
        for row in self.state.results:
            new_count = counts.get(row.full_path)
            if new_count is not None and new_count != row.run_count:
                rows.append(replace(row, run_count=new_count))
                changed = True
            else:
                rows.append(row)  # 次数没变：复用同一对象，该行控件零重建
        if changed:
            self.state.results = rows

    # ------------------------------------------------------------------ 文件动作
    async def open_selected(self) -> None:
        items = self._ctx.selection.selected_items()
        if not items:
            self._s.toast("未选中任何文件")
            return
        errors = await self._s.files.open_items(items)
        if errors:
            self._s.toast(f"打开失败：{errors[0]}")
            return
        opened = [i.full_path for i in items]
        await self._s.history.increment(opened)
        await self._refresh_run_counts(opened)

    async def reveal_selected(self) -> None:
        items = self._ctx.selection.selected_items()
        if not items:
            self._s.toast("未选中任何文件")
            return
        errors = await self._s.files.reveal_items(items)
        if errors:
            self._s.toast(f"定位失败：{errors[0]}")

    async def copy_paths(self) -> None:
        items = self._ctx.selection.selected_items()
        if not items:
            self._s.toast("未选中任何文件")
            return
        error = await self._copy_text("\n".join(item.full_path for item in items))
        self._s.toast(
            f"复制失败：{error}" if error else f"已复制 {len(items)} 个完整路径"
        )

    async def copy_names(self) -> None:
        items = self._ctx.selection.selected_items()
        if not items:
            self._s.toast("未选中任何文件")
            return
        error = await self._copy_text("\n".join(item.name for item in items))
        self._s.toast(f"复制失败：{error}" if error else f"已复制 {len(items)} 个文件名")

    async def _copy_text(self, text: str) -> str | None:
        """写入系统剪贴板（cs-ui Clipboard 服务）；返回错误信息或 ``None``。"""
        clipboard = self._s.clipboard
        if clipboard is None:
            return "剪贴板服务尚未就绪"
        return await clipboard.set_text(text)

    async def copy_files(self) -> None:
        """复制选中文件到剪贴板（CF_HDROP）：资源管理器 Ctrl+V 粘贴出副本。"""
        items = self._ctx.selection.selected_items()
        if not items:
            self._s.toast("未选中任何文件")
            return
        error = await self._s.files.copy_files(items)
        self._s.toast(
            f"复制失败：{error}" if error else f"已复制 {len(items)} 项到剪贴板"
        )

    async def cut_files(self) -> None:
        """剪切选中文件到剪贴板（移动语义）：资源管理器 Ctrl+V 粘贴即移动原文件。"""
        items = self._ctx.selection.selected_items()
        if not items:
            self._s.toast("未选中任何文件")
            return
        error = await self._s.files.cut_files(items)
        self._s.toast(
            f"剪切失败：{error}"
            if error
            else f"已剪切 {len(items)} 项，到资源管理器粘贴即可移动"
        )

    # ------------------------------------------------------------------ 重命名
    def request_rename(self, index: int) -> None:
        """打开重命名对话框（右键菜单 / F2）：目标为指定行，单文件操作。"""
        if self.state.dialog is not None:
            return
        if not (0 <= index < len(self.state.results)):
            self._s.toast("未选中任何文件")
            return
        item = self.state.results[index]
        self.state.rename_path = item.full_path
        self.state.rename_text = item.name
        self.state.dialog = DialogKind.RENAME

    def confirm_rename(self) -> None:
        """确认重命名：校验名称后调文件系统；成功才关对话框（失败留着让用户改）。"""
        if self.state.dialog is not DialogKind.RENAME or self._renaming:
            return
        old_path = self.state.rename_path
        new_name = self.state.rename_text
        if not old_path:
            self.state.dialog = None
            return
        if new_name == ntpath.basename(old_path):
            self.state.dialog = None  # 名称未改：与资源管理器一致，直接关闭
            return
        reason = invalid_name_reason(new_name)
        if reason:
            self._s.toast(reason)
            return
        self._renaming = True
        asyncio.create_task(self._do_rename(old_path, new_name))

    async def _do_rename(self, old_path: str, new_name: str) -> None:
        try:
            new_path, error = await self._s.files.rename(old_path, new_name)
            if error or not new_path:
                self._s.toast(f"重命名失败：{error or '未知错误'}")
                return
            self.state.dialog = None
            self._apply_renamed(old_path, new_path)
            await self._s.history.rename_path(old_path, new_path)
            self._s.toast(f"已重命名为「{ntpath.basename(new_path)}」")
        finally:
            self._renaming = False

    def _apply_renamed(self, old_path: str, new_path: str) -> None:
        """重命名成功后立即更新结果行（不等 USN 同步；只读模式下 USN 不会来）。

        只换目标那一行的对象（其余行复用同一对象，行控件缓存零重建）；
        内容模式记在完整路径上的「展开全部」状态同步迁到新路径。
        """
        name = ntpath.basename(new_path)
        changed = False
        rows: list[ResultItem] = []
        for row in self.state.results:
            if row.full_path == old_path:
                rows.append(
                    replace(row, name=name, full_path=new_path, ext=ext_of(name))
                )
                changed = True
            else:
                rows.append(row)
        if changed:
            self.state.results = rows
        if old_path in self.state.expanded_matches:
            expanded = set(self.state.expanded_matches)
            expanded.discard(old_path)
            expanded.add(new_path)
            self.state.expanded_matches = expanded

    # ------------------------------------------------------------------ 属性
    async def show_properties(self, index: int) -> None:
        """打开系统「属性」对话框（右键菜单）：目标为右键所在行。"""
        if not (0 <= index < len(self.state.results)):
            self._s.toast("未选中任何文件")
            return
        path = self.state.results[index].full_path
        error = await self._s.files.show_properties(path)
        if error:
            self._s.toast(f"打开属性失败：{error}")

    async def open_folder(self, index: int) -> None:
        """双击路径列：在资源管理器中打开对应文件夹。"""
        if 0 <= index < len(self.state.results):
            error = await self._s.files.open_folder(self.state.results[index].path)
            if error:
                self._s.toast(f"打开文件夹失败：{error}")

    async def delete_selected(self) -> None:
        """删除选中项到回收站（无需确认），本地即时移除并选中下一项，随后后台重查同步。"""
        items = self._ctx.selection.selected_items()
        if not items:
            self._s.toast("未选中任何文件")
            return
        first = min(self.state.selected)  # 首个被删行位置：移除后该位置即「下一项」
        deleted_paths, errors = await self._s.files.delete_to_trash(items)
        if deleted_paths:
            gone = set(deleted_paths)
            self.state.results = [
                r for r in self.state.results if r.full_path not in gone
            ]
            self.state.total = max(0, self.state.total - len(deleted_paths))
            if self.state.results:
                target = min(first, len(self.state.results) - 1)
                self.state.selected, self.state.anchor = {target}, target
                asyncio.create_task(self._ctx.search.scroll_results(row=target))
            else:
                self.state.selected, self.state.anchor = set(), -1
        self._s.toast(
            f"已移入回收站 {len(deleted_paths)} 项"
            + (f"，失败：{errors[0]}" if errors else "")
        )
        # 不在这里立即重查：索引跟随文件系统有约 1s 的 USN 延迟，立刻重查会把
        # 刚删掉的行重新放回列表。generation 变化后的 sync_loop 会自然对齐。

    # ------------------------------------------------------------------ 索引补救
    def relaunch_elevated(self) -> None:
        """以管理员身份重启（MFT/USN 读取需要卷句柄权限）。

        同一进程只拉起一次：连点按钮 / 与启动自动提权撞车时，第二次直接忽略
        （否则会弹多份 UAC、拉起多个管理员实例）。
        """
        if self.state.elevating or self.state.quitting:
            return
        if self._s.files.relaunch_elevated():
            self.state.elevating = True
            self._s.toast("正在以管理员身份重启 CSearch…")
            asyncio.create_task(self._ctx.window.quit())
        else:
            self._s.toast("无法自动提权，请右键「以管理员身份运行」CSearch")

    def retry_index(self) -> None:
        """重新初始化索引（上次构建失败 / 权限刚变化）。"""
        self._s.search.retry()
        self._s.toast("正在重新初始化索引…")
