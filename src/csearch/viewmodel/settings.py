"""设置视图模型：设置对话框（常规 / 外观 / 搜索）、全局热键、实时搜索开关、排除列表。

设置分大项（左列）与子项（右列）：大项只换 ``state.settings_tab``，右列内容由 view
按它派生；所有写动作（改热键 / 切开关 / 增删排除目录）都在本层——落盘 + 回写状态 +
必要的重查，view 只负责把事件转过来。
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from csearch.models.constants import (
    THEME_MODES,
    is_valid_hotkey,
    is_volume_root,
    normalize_folder_path,
)
from csearch.models.enums import DialogKind

if TYPE_CHECKING:
    from csearch.viewmodel.context import AppContext


class SettingsViewModel:
    """设置类交互逻辑。"""

    def __init__(self, ctx: AppContext) -> None:
        self._ctx = ctx
        self._s = ctx.services
        self.state = ctx.state

    # ------------------------------------------------------------------ 打开 / 大项切换
    def open(self) -> None:
        """打开设置对话框：热键输入框回填当前生效值。"""
        self.state.hotkey_text = self._s.config.load().hotkey
        self.state.dialog = DialogKind.SETTINGS

    def select_tab(self, tab: str) -> None:
        """切左侧大项（只换右列内容，不碰任何配置）。"""
        if tab != self.state.settings_tab:
            self.state.settings_tab = tab

    # ------------------------------------------------------------------ 外观
    def set_theme(self, mode: str) -> None:
        """设主题三态（system / light / dark），立即生效并落盘。"""
        if mode not in THEME_MODES or mode == self.state.theme_mode:
            return
        self.state.theme_mode = mode
        self._s.theme.apply(mode)
        self._s.config.save_theme(mode)

    def toggle_theme(self) -> None:
        """明暗互切（状态栏的 ☀/🌙 按钮），并持久化。

        切到「与当前看到的相反」而不是在 system/light/dark 三态里轮转：用户点
        ☀/🌙 的诉求是「立刻变亮（暗）」，切到 system 却看起来没变化是最伤直觉的
        一种反馈。持久化的是具体模式，所以下次启动行为可预期。
        """
        target = "light" if self._s.theme.mode() == "dark" else "dark"
        self.set_theme(target)

    # ------------------------------------------------------------------ 自定义大小区间
    def confirm_size(self) -> None:
        """确认自定义大小区间（输入单位 MB，转换为字节）。"""

        def to_bytes(text: str) -> int | None:
            text = text.strip()
            if not text:
                return None
            try:
                value = float(text)
                return int(value * 1024 * 1024) if value >= 0 else None
            except ValueError:
                return None

        lo, hi = to_bytes(self.state.size_min), to_bytes(self.state.size_max)
        if lo is None and hi is None:
            self.state.dialog = None
            return
        if lo is not None and hi is not None and lo > hi:
            self._s.toast("最小不能大于最大")
            return
        self.state.size_range = f"custom:{lo or ''},{hi or ''}"
        self.state.dialog = None
        asyncio.create_task(self._ctx.search.run_search())

    # ------------------------------------------------------------------ 实时搜索
    def set_realtime_search(self, enabled: bool) -> None:
        """开关实时搜索（输入即搜）；立刻落盘，下次启动沿用。

        关掉后不清空已有结果：用户可能只是在看当前这页，突然被清空比「结果暂时
        停在上一轮」更恼人；回车 / 刷新即可按新输入重查。
        """
        if enabled == self.state.realtime_search:
            return
        self.state.realtime_search = enabled
        self._s.config.save_realtime_search(enabled)
        self._s.toast(
            "实时搜索已开启：输入即搜"
            if enabled
            else "实时搜索已关闭：按 Enter 或点刷新才搜索"
        )
        if (
            enabled
            and self.state.query.strip()
            and self.state.last_query != self._ctx.search.current_spec()
        ):
            # 关着的时候已经敲了新关键词（还没搜）→ 现在打开了，补上那次搜索
            asyncio.create_task(self._ctx.search.run_search())

    # ------------------------------------------------------------------ 全局热键
    def apply_hotkey(self) -> None:
        """应用热键输入框里的组合（对话框保持打开，便于连着改）。"""
        combo = self.state.hotkey_text.strip().lower()
        if combo and not is_valid_hotkey(combo):
            # 纯修饰键（alt / ctrl+alt）或残缺组合（alt+）：注册后会变成「按修饰键即
            # 唤起」，这里先挡下并给出可操作的提示，输入框内容保持不动
            self._s.toast("热键需包含至少一个非修饰键，如 alt+space、ctrl+shift+f")
            return
        if combo:
            if not self._s.session.set_hotkey(combo):
                self._s.toast("热键注册失败，请更换组合（如 alt+space / ctrl+shift+f）")
                return
        else:
            self._s.session.set_hotkey("")  # 空 = 禁用
        self._s.config.save_hotkey(combo)
        self.state.hotkey_text = combo
        self._s.toast(f"全局热键已更新：{combo or '（已禁用）'}")

    # ------------------------------------------------------------------ 排除文件夹列表
    async def pick_exclude_folder(self) -> None:
        """弹系统目录选择框并把选中的目录加入排除列表（取消则什么都不做）。"""
        picker = self._s.folder_picker
        if picker is None:
            self._s.toast("当前环境无法打开文件夹选择框")
            return
        try:
            picked = await picker.pick(title="选择要排除的文件夹")
        except Exception as exc:  # noqa: BLE001 —— 对话框打不开也只提示，不崩界面
            self._s.toast(f"无法打开文件夹选择框：{exc}")
            return
        if picked:
            self.add_exclude(picked)

    def add_exclude(self, path: str) -> None:
        """把文件夹加入排除列表：规范化、去重、挡掉整盘根。"""
        folder = normalize_folder_path(path)
        if not folder:
            return
        if is_volume_root(folder):
            self._s.toast("不能排除整个磁盘，请选择具体文件夹")
            return
        if any(f.casefold() == folder.casefold() for f in self.state.exclude_folders):
            self._s.toast("该文件夹已在排除列表中")
            return
        self._apply_excludes(self.state.exclude_folders + [folder])
        self._s.toast(f"已排除：{folder}")

    def remove_exclude(self, folder: str) -> None:
        """把某个文件夹移出排除列表。"""
        target = folder.casefold()
        remaining = [f for f in self.state.exclude_folders if f.casefold() != target]
        if len(remaining) == len(self.state.exclude_folders):
            return
        self._apply_excludes(remaining)
        self._s.toast(f"已取消排除：{folder}")

    def _apply_excludes(self, folders: list[str]) -> None:
        """落盘 + 回写状态；已有输入就按新排除条件重查（首屏立刻见效）。"""
        self.state.exclude_folders = self._s.config.save_exclude_folders(folders)
        if self.state.query.strip():
            asyncio.create_task(self._ctx.search.run_search())
