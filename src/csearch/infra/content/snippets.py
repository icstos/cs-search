"""命中片段（卡片）：在正文里定位每一次出现，切出上下文小窗。

为什么在**查询期**做（改前先读）：索引里只存「词条 → 文档 + 词频」，没有位置信息 ——
存位置会让倒排表膨胀数倍，与「极速压缩」的取向相背。命中卡片只有**当前这一页**
（≤ 200 篇）要看，查询时把这几篇读一遍当场切出来就够了（与原来的「摘要」一样一次
读取，读文件开头 ``SNIPPET_SCAN_BYTES``）。

切词要点：

* 用**正则**在原文上匹配（词条各自 ``re.escape`` 后并成 ``a|b|c``）：C 层扫描，且
  span 直接就是原文坐标 —— 不用先 lower 一遍，也避开了「某些语言 lower 会变长」
  导致坐标对不上的坑。
* **相邻的命中也并成一处（仅限同一处词条不重复）**：中文 bigram 词的每次出现把
  一句「内容搜索」切成了 内容 / 搜索 两段（或者 内容 / 容搜 / 搜索 三段），不并的话
  一个短语就会出现好几张长得差不多的卡片。规则：后一处命中紧挨着上一处（中间没有
  任何字符）且它的词条在本处还没用过 → 归入同一张卡；同一词条重复出现（搜「搜索」
  碰到「搜索搜索」）不并 —— 那是两次命中，该是两张卡。
* 纯 ASCII 词条要求**词边界**（前后不是字母数字下划线）：否则「cat」会把
  「category」里的 cat 也当命中（而分词时它们是两个不同的词）。
* 片段 = 命中前 ``radius`` 字符 + 命中原文 + 命中后 ``radius`` 字符；空白折叠成单空格
  （多行命中在卡片里也只占一行）；两端被截断的地方补省略号。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from functools import lru_cache

from csearch.models.constants import CONTENT_CARD_MAX, SNIPPET_RADIUS
from csearch.models.entities import MatchCard

#: 纯 ASCII 词条（与 tokenizer 的 ASCII 词同形）：匹配时要求词边界
_ASCII_WORD = re.compile(r"[A-Za-z0-9_]+")


def _collapse(text: str) -> str:
    """空白折叠：连续空白（含换行）→ 一个空格，并去掉两端。"""
    return " ".join(text.split())


def _drop_partial_head(piece: str) -> str:
    """截断点可能落在英文单词中间：从下一个空白之后起（中文无空白则保持原样）。"""
    for index, char in enumerate(piece):
        if char.isspace():
            return piece[index + 1 :]
    return piece


def _drop_partial_tail(piece: str) -> str:
    """截断点可能落在英文单词中间：截到上一个空白之前（中文无空白则保持原样）。"""
    for index in range(len(piece) - 1, -1, -1):
        if piece[index].isspace():
            return piece[:index]
    return piece


def _before(text: str, start: int, radius: int) -> str:
    """命中前上下文；行首被截断时以省略号开头。"""
    low = max(0, start - radius)
    piece = text[low:start]
    if low > 0:
        return "…" + _collapse(_drop_partial_head(piece))
    return _collapse(piece)


def _after(text: str, end: int, radius: int) -> str:
    """命中后上下文；行尾被截断时以省略号结尾。"""
    high = min(len(text), end + radius)
    piece = text[end:high]
    if high < len(text):
        return _collapse(_drop_partial_tail(piece)) + "…"
    return _collapse(piece)


@lru_cache(maxsize=64)
def _compiled_pattern(words: tuple[str, ...]) -> re.Pattern[str]:
    """词条元组 → 编译好的正则（LRU 缓存：一页 200 篇文档共用同一组词条）。"""
    parts: list[str] = []
    for word in sorted(words, key=len, reverse=True):
        body = re.escape(word)
        if _ASCII_WORD.fullmatch(word):
            body = rf"(?<![A-Za-z0-9_]){body}(?![A-Za-z0-9_])"
        parts.append(body)
    return re.compile("|".join(parts), re.IGNORECASE)


def _pattern(words: list[str]) -> re.Pattern[str]:
    """词条 → 正则：长词在前（同位置优先吃更长的词）；ASCII 词加词边界。"""
    return _compiled_pattern(tuple(words))


def find_matches(
    text: str,
    terms: Iterable[str],
    *,
    radius: int = SNIPPET_RADIUS,
    limit: int = CONTENT_CARD_MAX,
) -> tuple[MatchCard, ...]:
    """在一段正文里定位每个词条的全部出现 → 命中卡片（按出现顺序，最多 ``limit`` 张）。

    Args:
        text: 已解码的正文（读多少切多少，与索引时的读取窗口一致）。
        terms: 查询词条（:func:`tokenizer.flatten` 的输出：已归一化、去重前的形式）。
        radius: 命中前后各取多少个字符作上下文。
        limit: 最多生成多少张卡片（全部命中仍会被扫描计数，但卡片就此封顶）。

    Returns:
        命中卡片元组；无命中 / 无词条 / 空文本返回 ``()``。
    """
    words = [term for term in dict.fromkeys(terms) if term]
    if not text or not words:
        return ()

    regex = _compiled_pattern(tuple(words))
    spans: list[list] = []  # [起点, 终点, 已占用词条集（同一处不重复收同一个词）]
    for match in regex.finditer(text):
        start, end = match.span()
        term = match.group(0).lower()
        last = spans[-1] if spans else None
        if last is not None and start <= last[1] and term not in last[2]:
            # 紧挨着上一处（中间没有任何字符）且词条未在本处出现过 → 并成一处
            last[1] = max(last[1], end)
            last[2].add(term)
            continue
        if len(spans) >= limit:
            break  # 卡片封顶（只停在新开一处时，最后一处的合并不会被截断）
        spans.append([start, end, {term}])

    return tuple(
        MatchCard(
            line=line,
            before=_before(text, span[0], radius),
            hit=_collapse(text[span[0] : span[1]]),
            after=_after(text, span[1], radius),
        )
        for line, span in _with_lines(text, spans)
    )


def _with_lines(text: str, spans: list[list]) -> Iterable[tuple[int, list]]:
    """给每个命中 span 配上行号（按 span 顺序**递增**数换行，一趟扫完）。

    旧写法每张卡片都 ``text.count("\\n", 0, span[0])``：200 张卡片 × 128KB 文本
    等于反复重扫开头（O(命中数 × 文本长)）；这里只数上一处与当前处之间的换行，
    总扫描长度 = 文本长度（O(文本长)）。

    Args:
        text: 正文。
        spans: 已按起点升序的 ``[起点, 终点, 词条集]`` 列表。

    Yields:
        ``(行号, span)``：行号 1 起。
    """
    line = 1
    scanned = 0
    for span in spans:
        start = span[0]
        if start > scanned:
            line += text.count("\n", scanned, start)
            scanned = start
        yield line, span
