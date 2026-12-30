"""本地 JSON 持久化：应用配置 + 书签（%APPDATA%/CSearch/）。

本层只做「读写与容错」，不含业务规则（热键合法性回退、默认命名等由 service 负责）。

- 读取容错：文件缺失/损坏/字段非法时回退默认值，绝不抛到上层；
- 写入原子化：先写临时文件再替换，避免写一半崩溃导致配置损坏；
- 配置按 key 合并：保存窗口几何/热键时保留其余字段。
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, fields
from pathlib import Path
from typing import Any

from csearch.models.constants import (
    CONTENT_FLUSH_SECONDS,
    CONTENT_MAX_FILE_MB,
    DEFAULT_HOTKEY,
    DEFAULT_SCROLLBAR_MODE,
    DEFAULT_SCROLLBAR_WIDTH,
    DEFAULT_THEME,
    THEME_MODES,
    roaming_appdata_dir,
)
from csearch.models.entities import AppConfig, Bookmark, WindowGeometry

#: 配置 / 书签目录：%APPDATA%/CSearch。环境变量缺失时用 Windows 真实目录兜底（
#: 不能退回主目录 —— 那会读到另一份空配置，看上去就是「设置里的内容搜索文件夹丢了」）
_DIR = Path(roaming_appdata_dir()) / "CSearch"
_CFG_PATH = _DIR / "config.json"
_BM_PATH = _DIR / "bookmarks.json"

_DEFAULT_GEO = WindowGeometry()
_BOOKMARK_FIELDS = {f.name for f in fields(Bookmark)}


def _load(path: Path) -> dict[str, Any]:
    try:
        with path.open(encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save(path: Path, data: object) -> None:
    try:
        _DIR.mkdir(parents=True, exist_ok=True)
        # 同目录临时文件 + os.replace 原子替换
        fd, tmp = tempfile.mkstemp(dir=_DIR, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
    except Exception:  # noqa: BLE001
        pass


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class JsonConfigStore:
    """ConfigStore 端口的 JSON 实现。"""

    def load_config(self) -> AppConfig:
        raw = _load(_CFG_PATH)
        win = raw.get("window")
        win = win if isinstance(win, dict) else {}
        geo = WindowGeometry(
            width=_as_int(win.get("width"), _DEFAULT_GEO.width),
            height=_as_int(win.get("height"), _DEFAULT_GEO.height),
            left=win.get("left"),
            top=win.get("top"),
            maximized=bool(win.get("maximized", False)),
        )
        hotkey = str(raw.get("hotkey", DEFAULT_HOTKEY)).strip() or DEFAULT_HOTKEY
        theme = str(raw.get("theme", DEFAULT_THEME)).strip().lower()
        raw_exclude = raw.get("exclude_folders")
        raw_content = raw.get("content_folders")
        return AppConfig(
            window=geo,
            hotkey=hotkey,
            start_hidden=bool(raw.get("start_hidden", False)),
            # 非法值（手改配置）一律退回跟随系统，不让界面卡在未知模式
            theme=theme if theme in THEME_MODES else DEFAULT_THEME,
            # 滚动条：原始取值由 ConfigService.load 统一规范化
            scrollbar_mode=str(raw.get("scrollbar_mode") or DEFAULT_SCROLLBAR_MODE),
            scrollbar_width=_as_int(
                raw.get("scrollbar_width"), DEFAULT_SCROLLBAR_WIDTH
            ),
            # 手改成 "false"/0 都算关；缺省视为开（新用户直接拿到实时索引）
            elevate_on_start=bool(raw.get("elevate_on_start", True)),
            # 实时搜索：缺省视为开（输入即搜是默认体验）
            realtime_search=bool(raw.get("realtime_search", True)),
            # 排除列表：只收非空字符串项，规范化与去重在 ConfigService 里做
            exclude_folders=[
                item.strip()
                for item in (raw_exclude if isinstance(raw_exclude, list) else [])
                if isinstance(item, str) and item.strip()
            ],
            # 内容搜索文件夹 / 选项：规范化与范围夹紧在 ConfigService 里做
            content_folders=[
                item.strip()
                for item in (raw_content if isinstance(raw_content, list) else [])
                if isinstance(item, str) and item.strip()
            ],
            content_max_file_mb=_as_int(
                raw.get("content_max_file_mb"), CONTENT_MAX_FILE_MB
            ),
            content_flush_seconds=_as_int(
                raw.get("content_flush_seconds"), CONTENT_FLUSH_SECONDS
            ),
        )

    def save_window(self, geometry: WindowGeometry) -> None:
        raw = _load(_CFG_PATH)
        raw["window"] = {k: v for k, v in asdict(geometry).items() if v is not None}
        _save(_CFG_PATH, raw)

    def save_hotkey(self, hotkey: str) -> None:
        raw = _load(_CFG_PATH)
        raw["hotkey"] = hotkey
        _save(_CFG_PATH, raw)

    def save_theme(self, theme: str) -> None:
        raw = _load(_CFG_PATH)
        raw["theme"] = theme
        _save(_CFG_PATH, raw)

    def save_scrollbar(self, mode: str, width: int) -> None:
        raw = _load(_CFG_PATH)
        raw["scrollbar_mode"] = mode
        raw["scrollbar_width"] = width
        _save(_CFG_PATH, raw)

    def save_realtime_search(self, enabled: bool) -> None:
        raw = _load(_CFG_PATH)
        raw["realtime_search"] = bool(enabled)
        _save(_CFG_PATH, raw)

    def save_exclude_folders(self, folders: list[str]) -> None:
        raw = _load(_CFG_PATH)
        raw["exclude_folders"] = list(folders)
        _save(_CFG_PATH, raw)

    def save_content(
        self, folders: list[str], max_file_mb: int, flush_seconds: int
    ) -> None:
        raw = _load(_CFG_PATH)
        raw["content_folders"] = list(folders)
        raw["content_max_file_mb"] = int(max_file_mb)
        raw["content_flush_seconds"] = int(flush_seconds)
        _save(_CFG_PATH, raw)


class JsonBookmarkStore:
    """BookmarkStore 端口的 JSON 实现。"""

    def load_bookmarks(self) -> list[Bookmark]:
        try:
            with _BM_PATH.open(encoding="utf-8") as f:
                data = json.load(f)
        except Exception:  # noqa: BLE001
            return []
        if not isinstance(data, list):
            return []
        bookmarks: list[Bookmark] = []
        for item in data:
            # 仅取已知字段且必须含 id，单条损坏不影响其余
            if not isinstance(item, dict) or "id" not in item:
                continue
            try:
                bookmarks.append(
                    Bookmark(**{k: v for k, v in item.items() if k in _BOOKMARK_FIELDS})
                )
            except TypeError:
                continue
        return bookmarks

    def save_bookmarks(self, bookmarks: list[Bookmark]) -> None:
        _save(_BM_PATH, [asdict(b) for b in bookmarks])
