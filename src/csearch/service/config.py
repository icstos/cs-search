"""配置服务：承载配置的业务规则（热键合法性回退、排除列表规范化、实时搜索开关）。"""

from __future__ import annotations

from csearch.models.constants import (
    DEFAULT_HOTKEY,
    is_valid_hotkey,
    normalize_folder_path,
)
from csearch.models.entities import AppConfig, WindowGeometry
from csearch.models.ports import ConfigStore


def _clean_folders(folders: list[str]) -> list[str]:
    """排除列表的规范化 + 去重（大小写不敏感，保持首次出现的顺序）。

    为什么收口在服务层：手改配置、目录选择框、剪贴板粘贴都可能把同一个目录写成
    不同形态（``C:/foo/`` / ``"C:\\foo"``）。不在这里统一成一种形态，列表里就会
    出现两条一模一样的排除项，而引擎侧的路径比对也会对不上。
    """
    seen: set[str] = set()
    cleaned: list[str] = []
    for folder in folders:
        normalized = normalize_folder_path(folder)
        if not normalized:
            continue
        key = normalized.casefold()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(normalized)
    return cleaned


class ConfigService:
    """应用配置读写。"""

    def __init__(self, store: ConfigStore) -> None:
        self._store = store

    def load(self) -> AppConfig:
        """读取配置；热键非法时回退默认，排除列表规范化去重。

        为什么在服务层做回退：历史/手改配置里可能出现空转热键（纯修饰键、
        末尾多写 ``+`` 等），注册它会变成「按修饰键即唤起窗口」或直接注册失败
        导致全局唤起键彻底失效。此处统一兜底，读取方无需重复判断。
        """
        config = self._store.load_config()
        if not is_valid_hotkey(config.hotkey):
            config.hotkey = DEFAULT_HOTKEY
        config.exclude_folders = _clean_folders(config.exclude_folders)
        return config

    def save_window(self, geometry: WindowGeometry) -> None:
        self._store.save_window(geometry)

    def save_hotkey(self, hotkey: str) -> None:
        self._store.save_hotkey(hotkey)

    def save_theme(self, theme: str) -> None:
        self._store.save_theme(theme)

    def save_realtime_search(self, enabled: bool) -> None:
        self._store.save_realtime_search(enabled)

    def save_exclude_folders(self, folders: list[str]) -> list[str]:
        """保存排除列表，返回规范化去重后的结果（调用方据此回写 UI 状态）。"""
        cleaned = _clean_folders(folders)
        self._store.save_exclude_folders(cleaned)
        return cleaned
