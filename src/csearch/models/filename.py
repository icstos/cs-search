"""Windows 文件名校验与扩展名提取（纯函数，无 IO）。

重命名对话框（即时校验提示）与文件系统层（兜底校验）共用同一套规则：
- 非法字符：``< > : " / \\ | ? *`` 与控制字符；
- 不能以空格或句点结尾；
- 保留设备名（CON / PRN / AUX / NUL / COM1-9 / LPT1-9，含带扩展名的写法如 CON.txt）；
- 名称最长 255 个字符。
"""

from __future__ import annotations

_INVALID_CHARS = frozenset('<>:"/\\|?*')
_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
MAX_NAME_LENGTH = 255


def ext_of(name: str) -> str:
    """文件名的小写扩展名（含点）；没有扩展名返回空串（与索引层 ``_ext_of`` 口径一致）。"""
    dot = name.rfind(".")
    if dot <= 0:
        return ""
    return name[dot:].casefold()


def invalid_name_reason(name: str) -> str | None:
    """不合规时返回给用户看的原因；合规返回 None。"""
    if not name or not name.strip():
        return "名称不能为空"
    if name in (".", ".."):
        return "名称不能是 . 或 .."
    if len(name) > MAX_NAME_LENGTH:
        return f"名称过长（最多 {MAX_NAME_LENGTH} 个字符）"
    if any(ch in _INVALID_CHARS or ord(ch) < 32 for ch in name):
        return '名称不能包含 \\ / : * ? " < > | 等字符'
    if name.endswith((" ", ".")):
        return "名称不能以空格或句点结尾"
    if name.split(".", 1)[0].rstrip(" ").upper() in _RESERVED:
        return "该名称是 Windows 保留设备名，请换一个"
    return None