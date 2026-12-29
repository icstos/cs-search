"""文本读取与编码识别：把磁盘上的字节安全地变成可分词的文本。

要解决的问题（都有真实麻烦）：

* **编码**：Windows 上同一堆 .txt 可能是 UTF-8（有无 BOM）、UTF-16（记事本旧版
  默认）、GBK（中文旧文本）。识别靠「BOM → 严格试解 → 可选第三方探测」三层，
  全部失败就**放弃并记日志**（不拿 ``errors="ignore"`` 硬解——那只会把二进制
  垃圾当文本索引进去）。
* **二进制防护**：改了扩展名的二进制（.txt 里装的就是 zip / exe）不能误索引：
  看文件头 —— 含 NUL，或不可打印控制字符占比超过 10% 就判二进制。
* **大文件按行截断**：最多读 ``limit`` 字节，并截到该前缀里最后一个换行符 ——
  只丢掉尾部不完整的行，不会把一行从中间切断（多字节字符也就不会被劈成半个）。

低依赖：编码探测优先标准库；装了 ``charset_normalizer`` / ``chardet`` 才会用到它们。
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

#: BOM → 编码。先判 4 字节的 UTF-32（否则 ``FF FE`` 会被误认为 UTF-16）
_BOMS: tuple[tuple[bytes, str], ...] = (
    (b"\xff\xfe\x00\x00", "utf-32"),
    (b"\x00\x00\xfe\xff", "utf-32"),
    (b"\xef\xbb\xbf", "utf-8-sig"),
    (b"\xff\xfe", "utf-16"),
    (b"\xfe\xff", "utf-16"),
)

#: 文本里允许出现的控制字符：\t \n \v \f \r ESC
_TEXT_CONTROLS = frozenset(b"\t\n\x0b\x0c\r\x1b")
#: 二进制 sniff 只看文件头这么多字节
_SNIFF_BYTES = 4096
#: 字节 → 是否为「不可打印控制字符」的映射表（0/1）：
#: 用 C 层 bytes.translate + count 代替逐字节 Python 循环（每个文件都要嗅探）
_CONTROL_TABLE = bytes(
    1 if byte < 32 and byte not in _TEXT_CONTROLS else 0 for byte in range(256)
)


def _looks_binary(head: bytes) -> bool:
    """文件头特征判二进制：含 NUL，或不可打印控制字符占比超过 10%。"""
    if not head:
        return False
    if b"\x00" in head:
        return True
    return head.translate(_CONTROL_TABLE).count(1) * 10 > len(head)


def _decode_strict(raw: bytes, codec: str, *, truncated: bool) -> str | None:
    """严格解码；``truncated`` 时允许末尾有 1~3 字节的「半个多字节字符」。

    截断前缀只可能在最后留一个不完整字符；把它削掉再试（最多 3 个字节），
    而不是用 ``errors="ignore"`` —— ignore 会让任意二进制都「解码成功」。
    """
    try:
        return raw.decode(codec)
    except UnicodeDecodeError:
        if not truncated:
            return None
    for cut in range(1, 4):
        if cut >= len(raw):
            break
        try:
            return raw[:-cut].decode(codec)
        except UnicodeDecodeError:
            continue
    return None


def _decode_optional(raw: bytes) -> str | None:
    """可选的第三方编码探测（装了才用）：charset_normalizer → chardet。"""
    try:
        from charset_normalizer import from_bytes  # type: ignore[import-not-found]

        best = from_bytes(raw).best()
        if best is not None:
            return str(best)
    except Exception:  # noqa: BLE001 —— 可选依赖：没装 / 探测失败都继续
        pass
    try:
        import chardet  # type: ignore[import-not-found]

        guess = chardet.detect(raw[:65536]).get("encoding")
        if guess:
            return raw.decode(guess, "replace")
    except Exception:  # noqa: BLE001
        pass
    return None


def decode_text(raw: bytes, *, truncated: bool = False) -> str | None:
    """字节 → 文本；二进制 / 编码识别失败返回 ``None``。

    顺序（改前先读）：BOM → 二进制 sniff → UTF-8 严格 → GB18030 严格 → 可选探测。

    Args:
        raw: 原始字节（可能是一段被截断的前缀）。
        truncated: ``raw`` 是否只是文件的前缀（允许末尾半个多字节字符）。

    Returns:
        解码后的文本；判定为二进制或无法识别编码时为 ``None``。
    """
    if not raw:
        return ""
    for bom, encoding in _BOMS:
        if raw.startswith(bom):
            try:
                return raw.decode(encoding, errors="replace")
            except UnicodeDecodeError:
                return None
    if _looks_binary(raw[:_SNIFF_BYTES]):
        return None
    for codec in ("utf-8", "gb18030"):
        text = _decode_strict(raw, codec, truncated=truncated)
        if text is not None:
            return text
    return _decode_optional(raw)


def load_text(path: str, max_bytes: int) -> tuple[str, bool] | None:
    """读取并解码文件 → ``(text, truncated)``；二进制 / 未知编码 / 读失败 → ``None``。

    Args:
        path: 文件完整路径。
        max_bytes: 最多读取的字节数（超出则按行截断）。

    Returns:
        ``(文本, 是否被截断)``；返回 ``None`` 时原因已写入日志（跳过该文件，
        由调用方记为「无词条的文档」以免下次重复读）。

    Note:
        读失败与二进制/未知编码都是**单文件**问题：只记日志返回 ``None``，
        绝不能让一个坏文件打断整次索引。
    """
    try:
        with open(path, "rb") as handle:
            raw = handle.read(max_bytes + 1)
    except OSError as exc:
        logger.info("内容索引：读取失败 %s：%s", path, exc)
        return None
    truncated = len(raw) > max_bytes
    if truncated:
        raw = raw[:max_bytes]
        cut = raw.rfind(b"\n")
        if cut >= 0:
            raw = raw[: cut + 1]
    text = decode_text(raw, truncated=truncated)
    if text is None:
        logger.info("内容索引：跳过（二进制或无法识别编码）%s", path)
        return None
    return text, truncated