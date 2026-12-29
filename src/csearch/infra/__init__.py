"""基础设施层：底层技术实现（自研 MFT 索引 / Win32 / SQLite / JSON / 托盘 / 滚轮桥）。

对外只暴露实现了 ``csearch.models.ports`` 的具体类，由组合根（bootstrap）注入到
service 层。本层不含任何业务逻辑，也不依赖 service / viewmodel / view。

**按需导入（改前先读）**：这里用模块级 ``__getattr__``（PEP 562）懒加载具体实现，
不在包导入时把所有子模块一次性拉起来 —— 旧写法 ``from csearch.infra import X`` 会
连带导入 UI 适配器（``import ui``）、托盘 / 热键（pystray / pynput）、SQLite 等重依赖，
让「只跑索引内核 / 基准 / 单元测试」的无头进程也付出整套 UI 栈的导入代价（且环境里
没有 ui 时直接导入失败）。真正的重依赖仍由 :mod:`csearch.preload` 在启动期并行预热，
运行时首次访问某个名字只是从 ``sys.modules`` 取已加载的模块，近乎零成本。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # 仅给静态检查与 IDE 补全用，运行期不触发导入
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

#: 公开名 → (模块路径, 属性名)。模块路径只在首次访问该名字时才 import。
_EXPORTS: dict[str, tuple[str, str]] = {
    "AsyncioEventBus": ("csearch.infra.event_bus", "AsyncioEventBus"),
    "ContentIndexEngine": ("csearch.infra.content", "ContentIndexEngine"),
    "DefaultBackgroundFactory": (
        "csearch.infra.background_factory",
        "DefaultBackgroundFactory",
    ),
    "JsonBookmarkStore": ("csearch.infra.json_store", "JsonBookmarkStore"),
    "JsonConfigStore": ("csearch.infra.json_store", "JsonConfigStore"),
    "LowLevelWheelBridge": ("csearch.infra.wheel", "LowLevelWheelBridge"),
    "MftIndexEngine": ("csearch.infra.mftidx.engine", "MftIndexEngine"),
    "PystrayTray": ("csearch.infra.tray", "PystrayTray"),
    "SqliteRunHistory": ("csearch.infra.run_history", "SqliteRunHistory"),
    "SystemFileOps": ("csearch.infra.file_ops", "SystemFileOps"),
    "UiNotifier": ("csearch.infra.notifier", "UiNotifier"),
    "UiTheme": ("csearch.infra.ui_theme", "UiTheme"),
    "UiWindowAdapter": ("csearch.infra.ui_window", "UiWindowAdapter"),
    "Win32Screen": ("csearch.infra.win32", "Win32Screen"),
    "normalize_key": ("csearch.infra.ui_events", "normalize_key"),
    "to_key_stroke": ("csearch.infra.ui_events", "to_key_stroke"),
    "to_window_event": ("csearch.infra.ui_events", "to_window_event"),
}


def __getattr__(name: str) -> Any:
    """按需解析公开名（PEP 562）：只 import 真正被访问的子模块。"""
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    module = importlib.import_module(target[0])
    value = getattr(module, target[1])
    globals()[name] = value  # 缓存到包命名空间，后续访问走普通属性查找
    return value


def __dir__() -> list[str]:
    """补全 ``dir(csearch.infra)``（含懒加载的公开名）。"""
    return sorted({*globals(), *__all__})
