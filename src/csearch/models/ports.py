"""抽象接口（端口）：层与层之间的唯一契约。

依赖倒置的落点：**高层（service / viewmodel / view）只依赖这里的 Protocol，
绝不 import 任何 infra 具体实现**；具体实现由组合根（bootstrap）注入。

约定：
- 只描述「能做什么」，不含实现与业务规则；
- 全部标记 ``@runtime_checkable``，便于在测试/装配阶段做结构校验。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Protocol, runtime_checkable

from csearch.models.entities import (
    AppConfig,
    Bookmark,
    BridgeEvent,
    ContentStatus,
    EngineStatus,
    QuerySpec,
    ResultItem,
    SearchOutcome,
    WindowGeometry,
)


# ===================================================================== 基础设施端口
@runtime_checkable
class EventBus(Protocol):
    """跨线程事件桥：后台线程 emit，事件循环 next。"""

    def emit(self, event: str, **payload: object) -> None: ...

    async def next(self) -> BridgeEvent: ...


@runtime_checkable
class SearchEngine(Protocol):
    """本地 NTFS 索引内核（分页查询 / 排序 / 变更代次）。

    ``generation`` 是索引内容的单调版本号：内核每真正应用一批文件变更就 +1。
    viewmodel 只在它变化时重查一页（见 search.py::sync_loop），空闲时零查询开销。
    """

    version: str

    @property
    def available(self) -> bool: ...

    @property
    def error_message(self) -> str: ...

    @property
    def generation(self) -> int: ...

    def check_status(self) -> EngineStatus: ...

    def retry(self) -> None:
        """重新初始化索引（构建失败 / 权限变化后的手动补救）。"""
        ...

    def stop(self) -> None:
        """停止增量线程（退出应用时调用，释放源索引锁）。"""
        ...

    def build_query(
        self,
        keyword: str,
        category: str,
        time_range: str,
        size_range: str,
        regex: bool = False,
        exclude: tuple[str, ...] = (),
        scope: str = "name",
    ) -> QuerySpec: ...

    def search(
        self,
        spec: QuerySpec,
        sort_col: str,
        desc: bool,
        offset: int = 0,
        count: int = 200,
    ) -> SearchOutcome: ...


@runtime_checkable
class ContentEngine(Protocol):
    """文本文档内容索引（倒排）—— 与文件名索引共享 FRN 作为文档唯一 ID。

    文档的路径 / 大小 / 修改时间**不**存在内容索引里：搜索命中后拿 FRN 回
    ``SearchEngine`` 的文件名索引取（见 ``search`` 返回的 :class:`SearchOutcome`）。
    """

    version: str

    def check_status(self) -> ContentStatus: ...

    def configure(
        self,
        folders: tuple[str, ...],
        *,
        max_file_mb: int,
        flush_seconds: int,
    ) -> None:
        """设定内容文件夹与索引选项（幂等；变了就后台重新对齐并增量更新）。"""
        ...

    def search(
        self,
        spec: QuerySpec,
        sort_col: str,
        desc: bool,
        offset: int = 0,
        count: int = 200,
    ) -> SearchOutcome: ...

    def rebuild(self) -> None:
        """丢弃现有内容索引并在后台重建（设置里的「重建内容索引」）。"""
        ...

    def stop(self) -> None:
        """停止后台线程并落盘（退出时调用）。"""
        ...


@runtime_checkable
class FileOps(Protocol):
    """文件系统操作（打开 / 定位 / 复制 / 回收站删除 / 重命名 / 属性 / 管理员重启）。"""

    def open_items(self, items: list[ResultItem]) -> list[str]: ...

    def reveal_items(self, items: list[ResultItem]) -> list[str]: ...

    def copy_files(self, items: list[ResultItem]) -> str | None: ...

    def cut_files(self, items: list[ResultItem]) -> str | None: ...

    def rename(self, path: str, new_name: str) -> tuple[str | None, str | None]:
        """同目录重命名：返回 (新完整路径, 错误信息)。"""
        ...

    def show_properties(self, path: str) -> str | None: ...

    def delete_to_trash(self, items: list[ResultItem]) -> tuple[list[str], list[str]]: ...

    def open_folder(self, path: str) -> str | None: ...

    def open_url(self, url: str) -> None: ...

    def relaunch_elevated(self) -> bool: ...


@runtime_checkable
class ConfigStore(Protocol):
    """应用配置持久化（JSON）。"""

    def load_config(self) -> AppConfig: ...

    def save_window(self, geometry: WindowGeometry) -> None: ...

    def save_hotkey(self, hotkey: str) -> None: ...

    def save_theme(self, theme: str) -> None: ...

    def save_scrollbar(self, mode: str, width: int) -> None: ...

    def save_realtime_search(self, enabled: bool) -> None: ...

    def save_exclude_folders(self, folders: list[str]) -> None: ...

    def save_content(
        self, folders: list[str], max_file_mb: int, flush_seconds: int
    ) -> None: ...


@runtime_checkable
class BookmarkStore(Protocol):
    """书签持久化（JSON）。"""

    def load_bookmarks(self) -> list[Bookmark]: ...

    def save_bookmarks(self, bookmarks: list[Bookmark]) -> None: ...


@runtime_checkable
class RunHistory(Protocol):
    """运行历史仓储（SQLite。同步 API，调用方负责入线程池）。"""

    def init_db(self) -> None: ...

    def get_counts(self, paths: Iterable[str]) -> dict[str, int]: ...

    def increment(self, paths: Iterable[str]) -> None: ...

    def set_count(self, path: str, count: int) -> None: ...

    def rename_path(self, old_path: str, new_path: str) -> None: ...


@runtime_checkable
class Tray(Protocol):
    """系统托盘 + 全局热键（守护子线程）。"""

    @property
    def running(self) -> bool: ...

    def start(self) -> bool: ...

    def stop(self) -> None: ...

    def set_hotkey(self, combo: str) -> bool: ...

    def notify(self, message: str, title: str | None = None) -> None: ...


@runtime_checkable
class Wheel(Protocol):
    """滚轮桥（低级鼠标钩子兜底）。"""

    swallow: bool

    def start(self) -> bool: ...

    def stop(self) -> None: ...


@runtime_checkable
class Window(Protocol):
    """主窗口控制（对 Flet Page.window 的抽象，viewmodel 不直接触碰控件）。"""

    @property
    def title(self) -> str: ...

    def geometry(self) -> WindowGeometry: ...

    def logical_width(self) -> float: ...

    def viewport_size(self) -> tuple[float, float]: ...

    def is_visible(self) -> bool: ...

    def show(self) -> None: ...

    def hide(self) -> None: ...

    async def to_front(self) -> None: ...

    def set_prevent_close(self, value: bool) -> None: ...

    async def destroy(self) -> None: ...


@runtime_checkable
class Screen(Protocol):
    """Windows 底层能力（修饰键 / 光标 / 双击时间 / 多屏几何 / 窗口置前）。"""

    def modifier_state(self) -> tuple[bool, bool]: ...

    def cursor_x(self) -> int: ...

    def mouse_down(self) -> bool: ...

    def double_click_seconds(self) -> float: ...

    def dpi_scale(self, logical_width: float | None) -> float: ...

    def visible_top_windows(self) -> list[tuple[int, bool]]: ...

    def raise_new_window(self, before: list[tuple[int, bool]]) -> None: ...

    def ensure_window_on_screen(self) -> None: ...

    def force_foreground_by_title(self, title: str) -> None: ...


# ===================================================================== 视图端口
@runtime_checkable
class Notifier(Protocol):
    """轻提示出口（SnackBar）：由 view 层注册实现，viewmodel 只表达语义。"""

    def notify(self, message: str) -> None: ...


@runtime_checkable
class ThemePort(Protocol):
    """主题出口：viewmodel 只表达「要切到哪个模式」，不接触 Page / 控件。"""

    def mode(self) -> str:
        """当前**实际生效**的模式（``system`` 已解析成 ``light`` / ``dark``）。"""
        ...

    def apply(self, mode: str) -> None: ...


@runtime_checkable
class ScrollTarget(Protocol):
    """结果列表滚动目标：由 view 层注册，viewmodel 只调用抽象方法。"""

    async def scroll_to(self, offset: float) -> None: ...


@runtime_checkable
class FolderPicker(Protocol):
    """系统文件夹选择框：viewmodel 只 ``await`` 路径结果，不接触控件。

    由 view 层注册实现（cs-ui 的 ``FileDialog``）：系统目录框是客户端原生窗口，
    异步返回，取消时得到 ``None``（取消不是错误）。
    """

    async def pick(self, *, title: str = "") -> str | None: ...


@runtime_checkable
class Clipboard(Protocol):
    """系统剪贴板文本写入：由 view 层用 cs-ui 的 ``Clipboard`` 服务注册实现。

    flet 的剪贴板是页面级异步服务（经客户端 RPC 执行），因此不走线程池；
    viewmodel 直接 ``await``，成功返回 ``None``，失败返回可直接展示的错误信息。
    """

    async def set_text(self, text: str) -> str | None: ...


# ===================================================================== 工厂端口
@runtime_checkable
class BackgroundFactory(Protocol):
    """后台服务工厂：由组合根实现，让 service 层无需知道 Tray/Wheel 的具体类型。"""

    def create_tray(
        self,
        *,
        hotkey: str,
        on_hotkey: Callable[[], None],
        on_toggle: Callable[[], None],
        on_show: Callable[[], None],
        on_hide: Callable[[], None],
        on_quit: Callable[[], None],
    ) -> Tray: ...

    def create_wheel(self, on_wheel: Callable[[int], None]) -> Wheel: ...
