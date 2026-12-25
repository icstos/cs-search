"""基础设施层：底层技术实现（自研 MFT 索引 / Win32 / SQLite / JSON / 托盘 / 滚轮桥）。

对外只暴露实现了 ``csearch.models.ports`` 的具体类，由组合根（bootstrap）注入到
service 层。本层不含任何业务逻辑，也不依赖 service / viewmodel / view。
"""

from csearch.infra.background_factory import DefaultBackgroundFactory
from csearch.infra.content import ContentIndexEngine
from csearch.infra.event_bus import AsyncioEventBus
from csearch.infra.file_ops import SystemFileOps
from csearch.infra.json_store import JsonBookmarkStore, JsonConfigStore
from csearch.infra.mftidx.engine import MftIndexEngine
from csearch.infra.notifier import UiNotifier
from csearch.infra.run_history import SqliteRunHistory
from csearch.infra.tray import PystrayTray
from csearch.infra.ui_events import normalize_key, to_key_stroke, to_window_event
from csearch.infra.ui_theme import UiTheme
from csearch.infra.ui_window import UiWindowAdapter
from csearch.infra.wheel import LowLevelWheelBridge
from csearch.infra.win32 import Win32Screen

__all__ = [
    "AsyncioEventBus",
    "ContentIndexEngine",
    "DefaultBackgroundFactory",
    "JsonBookmarkStore",
    "JsonConfigStore",
    "LowLevelWheelBridge",
    "MftIndexEngine",
    "PystrayTray",
    "SqliteRunHistory",
    "SystemFileOps",
    "UiNotifier",
    "UiTheme",
    "UiWindowAdapter",
    "Win32Screen",
    "normalize_key",
    "to_key_stroke",
    "to_window_event",
]
