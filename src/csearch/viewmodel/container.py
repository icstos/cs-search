"""服务容器：viewmodel 层可见的**全部能力入口**（只含抽象端口与 service 实例）。

由组合根（``csearch.bootstrap``）装配并 install；viewmodel 只通过本容器取用能力，
因此永远看不到 infra 的具体类型。
"""

from __future__ import annotations

from dataclasses import dataclass

from csearch.models.ports import (
    Clipboard,
    EventBus,
    FolderPicker,
    Notifier,
    Screen,
    ScrollTarget,
    ThemePort,
    Window,
)
from csearch.service.bookmarks import BookmarkService
from csearch.service.config import ConfigService
from csearch.service.content import ContentService
from csearch.service.files import FileService
from csearch.service.history import HistoryService
from csearch.service.search import SearchService
from csearch.service.session import SessionService


@dataclass
class Services:
    """单窗口单例的能力容器。"""

    # ---- service 层实例 ----
    search: SearchService
    files: FileService
    history: HistoryService
    bookmarks: BookmarkService
    config: ConfigService
    session: SessionService
    #: 内容索引（状态轮询 / 内容文件夹配置 / 重建）
    content: ContentService | None

    # ---- 基础设施端口 ----
    bus: EventBus
    window: Window
    screen: Screen
    theme: ThemePort

    # ---- 由 view 层注册的运行时端口 ----
    notifier: Notifier | None = None       # 轻提示（SnackBar）
    scroll: ScrollTarget | None = None     # 结果列表滚动
    folder_picker: FolderPicker | None = None  # 系统文件夹选择框（排除列表用）
    clipboard: Clipboard | None = None     # 系统剪贴板文本写入（复制路径 / 文件名）

    # ---- 跨组件一次性运行时标记 ----
    select_on_focus: bool = False  # 唤回窗口时全选搜索框内容
    wheel_acc: float = 0.0         # 最近一次真实滚动位置（on_scroll 同步）
    #: 列表当前最大滚动范围（客户端 on_scroll 上报；精确夹紧值由本地布局推算，
    #: 见 ``SearchViewModel._max_scroll``）。放在非可观测容器上：滚动事件每帧一发，
    #: 进 ``AppState`` 会让每一帧都通知全树重绘。
    max_extent: float = 0.0
    #: 结果列表视口高度（on_scroll 上报）：结合本地内容高度精确算出滚动上限。
    viewport: float = 0.0
    #: 对话框刚关闭的时刻（time.monotonic）：键盘层据此吞掉同一次按键的页面事件，
    #: 防止「在重命名框里按 Enter 确认」的同时又把选中文件打开（按键穿透）
    dialog_closed_at: float = 0.0

    def toast(self, message: str) -> None:
        """轻提示（未注册 notifier 时静默忽略，不影响主流程）。"""
        if self.notifier is not None:
            self.notifier.notify(message)


_services: Services | None = None


def install(services: Services) -> None:
    """由组合根调用，安装全局服务容器（幂等覆盖）。"""
    global _services
    _services = services


def current_services() -> Services:
    """取当前服务容器；未装配时抛错（属于编程错误，不做静默降级）。"""
    if _services is None:
        raise RuntimeError("服务容器尚未装配：请先执行 csearch.bootstrap 的装配流程")
    return _services
