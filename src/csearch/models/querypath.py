"""搜索框「前置路径」语法的解析（纯函数，无 IO）。

用户可以在关键词前写一个绝对路径，把搜索范围限定在该目录（含全部子目录）里；
路径与关键词之间用空格分隔::

    C:\\Users\\Shawn\\Desktop\\cstos\\projects\\cs-music-player 上海滩
    "C:\\Program Files\\My App" config
    C:\\Users\\Shawn\\Desktop\\cstos\\projects\\cs-music-player   ← 只写路径 = 列出该目录全部条目

规则（为什么这样定，改前先读）：

* **只认盘符开头的绝对路径**（``C:\\...`` 或 ``C:/...``，正斜杠会归一为反斜杠）：
  普通关键词、``abc*`` 前缀、``"完整名字"`` 精确匹配的语义原样保留，不会被误判。
* **未加引号时只取第一个空白之前的整段作为路径**：这能覆盖绝大多数不带空格的路径；
  路径里带空格时用双引号包住（否则无法区分空格是路径的一部分还是关键词的分隔符）。
* 路径可写 ``C:\\``、``C:`` 或末尾带 ``\\``，统一规范化为无尾斜杠（盘符根保留 ``C:\\``）。
"""

from __future__ import annotations

import re

#: 盘符开头的绝对路径：``C:\`` / ``C:/`` / 仅有 ``C:``（视为该盘根目录）
_DRIVE_PATH = re.compile(r"^[A-Za-z]:(?:[\\/]|$)")


def is_path_like(text: str) -> bool:
    """文本是否像一个盘符绝对路径（用于判定前置路径，不检查是否存在）。"""
    stripped = text.strip()
    if len(stripped) >= 2 and stripped[0] == '"' and stripped[-1] == '"':
        stripped = stripped[1:-1]
    return bool(_DRIVE_PATH.match(stripped))


def normalize_path(text: str) -> str:
    """规范化路径文本：去首尾空白/引号、``/`` → ``\\``、去末尾多余反斜杠。"""
    path = text.strip()
    if len(path) >= 2 and path[0] == '"' and path[-1] == '"':
        path = path[1:-1].strip()
    if len(path) >= 2 and path[1] == ":":
        path = path[0] + ":" + path[2:].replace("/", "\\")
    # 盘符根（C:\）保留反斜杠，其余路径去掉末尾多余反斜杠
    while len(path) > 3 and path.endswith("\\"):
        path = path[:-1]
    return path


def split_path_prefix(text: str) -> tuple[str, str]:
    """把搜索框文本拆成 ``(路径限定, 剩余关键词)``。

    Args:
        text: 搜索框原文。

    Returns:
        ``path``：规范化后的绝对路径，未识别到前置路径时为空串；
        ``keyword``：去掉路径前缀（及其后分隔空白）后的剩余文本，原样保留
        （引号、``*`` 等匹配语法不受影响）。
    """
    raw = text.strip()
    if not raw:
        return "", ""

    if raw[0] == '"':
        end = raw.find('"', 1)
        if end > 0:
            inner = raw[1:end]
            if is_path_like(inner):
                return normalize_path(inner), raw[end + 1 :].strip()
        # 不是路径：原样交还给文件名/内容匹配（保持 "完整名字" 的精确匹配语义）
        return "", raw

    if not _DRIVE_PATH.match(raw):
        return "", raw

    # 未加引号：取第一个空白之前的整段
    cut = len(raw)
    for i, ch in enumerate(raw):
        if ch.isspace():
            cut = i
            break
    path = normalize_path(raw[:cut])
    rest = raw[cut:].strip()
    return path, rest