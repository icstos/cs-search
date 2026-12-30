"""设置视图模型：设置对话框（常规 / 外观 / 搜索 / 内容搜索）、全局热键、实时搜索开关、
排除列表、内容搜索文件夹与索引选项。

设置分大项（左列）与子项（右列）：大项只换 ``state.settings_tab``，右列内容由 view
按它派生；所有写动作（改热键 / 切开关 / 增删排除目录）都在本层——落盘 + 回写状态 +
必要的重查，view 只负责把事件转过来。
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from csearch.models.constants import (
    CONTENT_FLUSH_RANGE,
    CONTENT_MAX_MB_RANGE,
    THEME_MODES,
    is_valid_hotkey,
    is_volume_root,
    normalize_folder_path,
    normalize_scrollbar,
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
        """打开设置对话框：输入框回填当前生效值（丢弃上次未应用的手写内容）。"""
        self.state.hotkey_text = self._s.config.load().hotkey
        self.state.content_max_mb_text = str(self.state.content_max_file_mb)
        self.state.content_flush_text = str(self.state.content_flush_seconds)
        self.state.dialog = DialogKind.SETTINGS

    def select_tab(self, tab: str) -> None:
        """切左侧大项（只换右列内容，不碰任何配置）。"""
        if tab != self.state.settings_tab:
            self.state.settings_tab = tab

    def open_content(self) -> None:
        """直接打开设置的「内容搜索」页（内容模式的空态卡片「去设置」用）。"""
        self.state.settings_tab = "content"
        self.open()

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

    # ------------------------------------------------------------------ 结果滚动条
    def set_scrollbar_mode(self, mode: str) -> None:
        """切换结果列表滚动条的显示方式（自动 / 常显 / 隐藏），立即生效并落盘。"""
        self._apply_scrollbar(mode, self.state.scrollbar_width)

    def set_scrollbar_width(self, width: int | str) -> None:
        """切换结果列表滚动条的宽度档位（接受界面字符串或整数档位）。"""
        self._apply_scrollbar(self.state.scrollbar_mode, width)

    def _apply_scrollbar(self, mode: object, width: object) -> None:
        """规范化 → 去重 → 落盘并回写状态（两项成对保存，避免丢失另一项）。"""
        normalized_mode, normalized_width = normalize_scrollbar(mode, width)
        if (normalized_mode, normalized_width) == (
            self.state.scrollbar_mode,
            self.state.scrollbar_width,
        ):
            return
        saved_mode, saved_width = self._s.config.save_scrollbar(
            normalized_mode, normalized_width
        )
        self.state.scrollbar_mode = saved_mode
        self.state.scrollbar_width = saved_width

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

    # ------------------------------------------------------------------ 内容搜索文件夹
    async def pick_content_folder(self) -> None:
        """弹系统目录选择框并把选中的目录加入内容搜索文件夹（取消则什么都不做）。"""
        picker = self._s.folder_picker
        if picker is None:
            self._s.toast("当前环境无法打开文件夹选择框")
            return
        try:
            picked = await picker.pick(title="选择要搜索内容的文件夹")
        except Exception as exc:  # noqa: BLE001 —— 对话框打不开也只提示，不崩界面
            self._s.toast(f"无法打开文件夹选择框：{exc}")
            return
        if picked:
            self.add_content_folder(picked)

    def add_content_folder(self, path: str) -> None:
        """把文件夹加入内容搜索列表：规范化、去重（允许整盘：用户自己选的范围）。"""
        folder = normalize_folder_path(path)
        if not folder:
            return
        if any(f.casefold() == folder.casefold() for f in self.state.content_folders):
            self._s.toast("该文件夹已在内容搜索列表中")
            return
        self._apply_content(folders=[*self.state.content_folders, folder])
        self._s.toast(f"已加入内容搜索：{folder}")

    def remove_content_folder(self, folder: str) -> None:
        """把某个文件夹移出内容搜索列表（它的文档随之从内容索引中剔除）。"""
        target = folder.casefold()
        remaining = [f for f in self.state.content_folders if f.casefold() != target]
        if len(remaining) == len(self.state.content_folders):
            return
        self._apply_content(folders=remaining)
        self._s.toast(f"已移出内容搜索：{folder}")

    def apply_content_options(self) -> None:
        """应用「单文件上限 / 自动落盘间隔」两个数值选项（校验 → 落盘 → 下发引擎）。"""

        def parse(text: str) -> int | None:
            try:
                return int(text.strip())
            except ValueError:
                return None

        mb = parse(self.state.content_max_mb_text)
        seconds = parse(self.state.content_flush_text)
        if mb is None or seconds is None:
            self._s.toast("请输入整数：单文件上限（MB）/ 落盘间隔（秒）")
            return
        if not CONTENT_MAX_MB_RANGE[0] <= mb <= CONTENT_MAX_MB_RANGE[1]:
            self._s.toast(
                f"单文件上限需在 {CONTENT_MAX_MB_RANGE[0]} ~ {CONTENT_MAX_MB_RANGE[1]} MB 之间"
            )
            return
        if not CONTENT_FLUSH_RANGE[0] <= seconds <= CONTENT_FLUSH_RANGE[1]:
            self._s.toast(
                f"落盘间隔需在 {CONTENT_FLUSH_RANGE[0]} ~ {CONTENT_FLUSH_RANGE[1]} 秒之间（0 = 退出时写入）"
            )
            return
        if (mb, seconds) == (
            self.state.content_max_file_mb,
            self.state.content_flush_seconds,
        ):
            self._s.toast("内容索引选项未变化")
            return
        self._apply_content(
            folders=list(self.state.content_folders),
            max_file_mb=mb,
            flush_seconds=seconds,
        )
        self._s.toast("内容索引选项已更新")

    def rebuild_content_index(self) -> None:
        """丢弃现有内容索引并在后台重建（大文件夹重建需一点时间，进度看状态栏）。"""
        service = self._s.content
        if service is None:
            return
        service.rebuild()
        self._s.toast("正在重建内容索引…")

    def _apply_content(
        self,
        *,
        folders: list[str],
        max_file_mb: int | None = None,
        flush_seconds: int | None = None,
    ) -> None:
        """落盘 + 回写状态 + 下发内容引擎（引擎侧变了就会后台重新对齐）。"""
        mb = self.state.content_max_file_mb if max_file_mb is None else max_file_mb
        seconds = (
            self.state.content_flush_seconds if flush_seconds is None else flush_seconds
        )
        cleaned, mb, seconds = self._s.config.save_content(folders, mb, seconds)
        self.state.content_folders = cleaned
        self.state.content_max_file_mb = mb
        self.state.content_flush_seconds = seconds
        self.state.content_max_mb_text = str(mb)
        self.state.content_flush_text = str(seconds)
        service = self._s.content
        if service is not None:
            service.configure(tuple(cleaned), max_file_mb=mb, flush_seconds=seconds)
        if self.state.scope == "content" and self.state.query.strip():
            asyncio.create_task(self._ctx.search.run_search())
