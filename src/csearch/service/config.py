"""配置服务：承载配置的业务规则（热键合法性回退、文件夹列表规范化、内容索引选项夹紧）。"""

from __future__ import annotations

from csearch.models.constants import (
    CONTENT_FLUSH_RANGE,
    CONTENT_MAX_MB_RANGE,
    DEFAULT_HOTKEY,
    clean_folders,
    is_valid_hotkey,
    normalize_scrollbar,
)
from csearch.models.entities import AppConfig, WindowGeometry
from csearch.models.ports import ConfigStore


def clamp_content_options(max_file_mb: int, flush_seconds: int) -> tuple[int, int]:
    """把内容索引的两个数值选项夹到合法范围（手改配置写歪了也不会把引擎弄坏）。"""

    def clamp(value: int, low: int, high: int) -> int:
        try:
            number = int(value)
        except (TypeError, ValueError):
            number = low
        return max(low, min(high, number))

    return (
        clamp(max_file_mb, *CONTENT_MAX_MB_RANGE),
        clamp(flush_seconds, *CONTENT_FLUSH_RANGE),
    )


def _clean_folders(folders: list[str]) -> list[str]:
    """文件夹列表的规范化 + 去重（排除列表与内容文件夹共用 ``constants.clean_folders``）。"""
    return clean_folders(folders)


class ConfigService:
    """应用配置读写。"""

    def __init__(self, store: ConfigStore) -> None:
        self._store = store

    def load(self) -> AppConfig:
        """读取配置；热键非法时回退默认，文件夹列表规范化去重，内容选项夹紧。

        为什么在服务层做回退：历史/手改配置里可能出现空转热键（纯修饰键、
        末尾多写 ``+`` 等），注册它会变成「按修饰键即唤起窗口」或直接注册失败
        导致全局唤起键彻底失效。此处统一兜底，读取方无需重复判断。
        """
        config = self._store.load_config()
        if not is_valid_hotkey(config.hotkey):
            config.hotkey = DEFAULT_HOTKEY
        config.exclude_folders = _clean_folders(config.exclude_folders)
        config.content_folders = _clean_folders(config.content_folders)
        config.content_max_file_mb, config.content_flush_seconds = clamp_content_options(
            config.content_max_file_mb, config.content_flush_seconds
        )
        config.scrollbar_mode, config.scrollbar_width = normalize_scrollbar(
            config.scrollbar_mode, config.scrollbar_width
        )
        return config

    def save_window(self, geometry: WindowGeometry) -> None:
        self._store.save_window(geometry)

    def save_hotkey(self, hotkey: str) -> None:
        self._store.save_hotkey(hotkey)

    def save_theme(self, theme: str) -> None:
        self._store.save_theme(theme)

    def save_scrollbar(self, mode: str, width: int) -> tuple[str, int]:
        """保存结果列表滚动条设置（规范化后落盘），返回生效的 (显示方式, 宽度)。"""
        normalized_mode, normalized_width = normalize_scrollbar(mode, width)
        self._store.save_scrollbar(normalized_mode, normalized_width)
        return normalized_mode, normalized_width

    def save_realtime_search(self, enabled: bool) -> None:
        self._store.save_realtime_search(enabled)

    def save_exclude_folders(self, folders: list[str]) -> list[str]:
        """保存排除列表，返回规范化去重后的结果（调用方据此回写 UI 状态）。"""
        cleaned = _clean_folders(folders)
        self._store.save_exclude_folders(cleaned)
        return cleaned

    def save_content(
        self, folders: list[str], max_file_mb: int, flush_seconds: int
    ) -> tuple[list[str], int, int]:
        """保存内容搜索设置（文件夹规范化去重 + 选项夹紧），返回生效值。"""
        cleaned = _clean_folders(folders)
        mb, seconds = clamp_content_options(max_file_mb, flush_seconds)
        self._store.save_content(cleaned, mb, seconds)
        return cleaned, mb, seconds