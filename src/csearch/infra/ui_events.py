"""ui（flet）事件 → 领域事件 的归一化适配。

viewmodel 只认识 ``KeyStroke`` / ``WindowEventData``，不感知 ui 的事件对象；
所有框架细节（键名大小写与空间、事件类型枚举）在本模块收敛。

flet 1.2 适配口径（改前先读）：``KeyboardEvent.key`` 现在是 ``ft.KeyboardKey``
枚举（str 子类，字符串值形如 ``"Arrow Down"`` / ``"Escape"``）；枚举里没有的键
仍是普通字符串。两者在 :func:`normalize_key` 里统一成 viewmodel 使用的小写去空格
键名，所以业务键表（``keyboard.py`` 的 ``"arrowdown"`` / ``"escape"`` / ``"f5"``）
不需要知道 flet 的枚举。
"""

from __future__ import annotations

from typing import Any

from csearch.models.entities import KeyStroke, WindowEventData
from csearch.models.enums import WindowEventKind

_KIND_BY_NAME: dict[str, WindowEventKind] = {
    "CLOSE": WindowEventKind.CLOSE,
    "SHOW": WindowEventKind.SHOW,
    "RESTORE": WindowEventKind.RESTORE,
    "RESIZED": WindowEventKind.RESIZED,
    "MOVED": WindowEventKind.MOVED,
}


def normalize_key(key: Any) -> str:
    """把事件键名归一成 viewmodel 的键名（小写、去空格）。

    ``ui.KeyboardKey`` 枚举与普通字符串都接受：枚举是 str 子类，
    ``str(KeyboardKey.ARROW_DOWN)`` 就是它的字符串值 ``"Arrow Down"``，
    因此两条输入走同一条路径（未知键本来就是字符串）。
    """
    return str(key or "").lower().replace(" ", "")


def to_key_stroke(event: Any) -> KeyStroke:
    """Flet 键盘事件 → 归一化按键（键名形如 "Arrow Down"，此处去空格并小写）。"""
    return KeyStroke(
        key=normalize_key(getattr(event, "key", "")),
        ctrl=bool(getattr(event, "ctrl", False)),
    )


def to_window_event(event: Any) -> WindowEventData | None:
    """Flet 窗口事件 → 归一化窗口事件；无关类型返回 None。"""
    event_type = getattr(event, "type", None)
    name = getattr(event_type, "name", None)
    if not name:
        return None
    kind = _KIND_BY_NAME.get(str(name))
    return WindowEventData(kind) if kind is not None else None
