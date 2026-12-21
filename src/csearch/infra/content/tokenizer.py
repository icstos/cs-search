"""文本处理层：分词 + 归一化 + 停用词过滤 + 查询解析。

**索引与查询共用同一个分词函数** —— 索引时怎么切，搜索时就怎么切，两者永不脱节。

切词规则：

* ASCII 词：``[A-Za-z0-9_]+``，小写归一；长度 < 2 丢弃，> ``CONTENT_MAX_TERM_LEN``
  丢弃（哈希、base64 这类长串对检索没意义，只会把词表撑大）。
* 中文 / 日文 / 韩文连续字串：**两字切分（bigram）**。中文没有空格，bigram 是纯
  标准库下召回与索引体积最平衡的做法（「内容搜索」→ 内容 / 容搜 / 搜索，查询同样
  切法 → AND 命中）；单字成串时保留单字。单字查询由索引侧展开成「词表里所有含该
  字的词条」的并集，所以单字也能搜到。
* 可选轻量依赖 ``jieba``：装了就用它切中文（索引与查询都会走它，结果一致）；
  没装则用 bigram，**零依赖也能跑**。
* 停用词：英中最常见虚词不入索引（显著减少倒排项）；查询侧同样过滤。

查询语法（:func:`parse_query`）：空格 = AND；``OR`` / ``|`` = OR。
"""

from __future__ import annotations

import re
from typing import Any

from csearch.models.constants import CONTENT_MAX_TERM_LEN, CONTENT_TF_MAX

#: 一个词：「ASCII 词」或「CJK 连续字串」（一次正则扫描把文本切成两类块）
_TOKEN = re.compile(r"[A-Za-z0-9_]{2,}|[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
#: 单字 CJK（单字查询 / 词表展开用）
_CJK_ONE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
#: OR 分隔：`` OR ``（不区分大小写）或 ``|``
_OR_SPLIT = re.compile(r"\s+or\s+|\s*\|\s*", re.IGNORECASE)

#: 英文停用词（虚词 / 代词 / 助动词）
EN_STOPWORDS: frozenset[str] = frozenset({
    "a", "about", "above", "after", "again", "against", "all", "am", "an", "and",
    "any", "are", "as", "at", "be", "because", "been", "before", "being", "below",
    "between", "both", "but", "by", "can", "cannot", "could", "did", "do", "does",
    "doing", "down", "during", "each", "few", "for", "from", "further", "had",
    "has", "have", "having", "he", "her", "here", "hers", "herself", "him",
    "himself", "his", "how", "i", "if", "in", "into", "is", "it", "its", "itself",
    "just", "ll", "me", "more", "most", "must", "my", "myself", "no", "nor", "not",
    "now", "of", "off", "on", "once", "only", "or", "other", "ought", "our", "ours",
    "ourselves", "out", "over", "own", "re", "same", "she", "should", "so", "some",
    "such", "than", "that", "the", "their", "theirs", "them", "themselves", "then",
    "there", "these", "they", "this", "those", "through", "to", "too", "under",
    "until", "up", "ve", "very", "was", "we", "were", "what", "when", "where",
    "which", "while", "who", "whom", "why", "will", "with", "would", "you", "your",
    "yours", "yourself", "yourselves",
})

#: 中文停用词（单字 + 高频双字虚词）。刻意只收虚词：「工作 / 时间 / 问题」这类
#: 实词必须能搜，不能进停用词表。
ZH_STOPWORDS: frozenset[str] = frozenset({
    "的", "了", "是", "在", "我", "有", "和", "就", "不", "人", "都", "也", "很",
    "到", "说", "要", "去", "你", "会", "着", "看", "好", "这", "那", "他", "她",
    "它", "们", "与", "及", "或", "而", "把", "被", "让", "给", "但", "却", "又",
    "还", "并", "且", "为", "以", "于", "之", "其", "此", "则", "啊", "吧", "呢",
    "吗", "呀", "哦", "嗯",
    "我们", "你们", "他们", "她们", "它们", "咱们", "大家", "自己", "这个", "那个",
    "这些", "那些", "这么", "那么", "这样", "那样", "这里", "那里", "哪里", "什么",
    "怎么", "怎样", "因为", "所以", "因此", "于是", "但是", "可是", "不过", "然而",
    "虽然", "即使", "如果", "假如", "要是", "只要", "只有", "除非", "无论", "不管",
    "而且", "并且", "或者", "还是", "以及", "与其", "不如", "然后", "接着", "最后",
    "首先", "其次", "另外", "此外", "同时", "其中", "之一", "一样", "一些", "一点",
    "一下", "一直", "一定", "一切", "一般", "一起", "已经", "曾经", "正在", "将要",
    "可以", "可能", "应该", "必须", "需要", "能够", "愿意", "觉得", "认为", "知道",
    "进行", "通过", "对于", "关于", "由于", "为了", "按照", "根据", "除了", "作为",
    "成为", "属于", "包括", "例如", "比如", "等等", "之类", "方面", "时候", "现在",
    "不是", "没有", "不会", "不能", "不要", "不用", "不同", "不断", "不少", "很多",
    "许多", "所有", "每个", "各种", "各个", "任何", "其他", "其它", "别的", "本身",
    "本来", "原来", "确实", "其实", "当然", "也许", "大概", "几乎", "比较", "非常",
    "十分", "特别", "尤其", "相当", "更加", "越来越",
})

_JIEBA_STATE: list[object] = []  # [已尝试?, 模块或 None]


def _jieba() -> Any:
    """返回 jieba 模块（装了才有）；结果缓存，未安装只尝试一次。"""
    if not _JIEBA_STATE:
        try:
            import jieba  # type: ignore[import-not-found]

            _JIEBA_STATE.extend([True, jieba])
        except Exception:  # noqa: BLE001 —— 可选依赖：没装就用 bigram
            _JIEBA_STATE.extend([True, None])
    return _JIEBA_STATE[1]


def is_cjk_char(char: str) -> bool:
    """是否单个 CJK 汉字（单字查询走词表展开）。"""
    return bool(_CJK_ONE.fullmatch(char))


def _cjk_terms(run: str) -> list[str]:
    """一段 CJK 连续字 → 词条列表（bigram；装了 jieba 则用 jieba 切词）。"""
    jieba = _jieba()
    if jieba is not None:
        return [word for word in jieba.lcut(run) if word.strip()]
    if len(run) == 1:
        return [run]
    return [run[i : i + 2] for i in range(len(run) - 1)]


def tokenize(text: str) -> dict[str, int]:
    """索引侧：文本 → ``{词条: 词频}``（词频饱和到 ``CONTENT_TF_MAX``，停用词已滤）。

    Args:
        text: 已解码的文档文本。

    Returns:
        词条 → 词频（1 ~ CONTENT_TF_MAX）；空文本 / 全停用词返回空字典。
    """
    counts: dict[str, int] = {}
    for match in _TOKEN.finditer(text):
        chunk = match.group(0)
        if _CJK_ONE.match(chunk):
            for term in _cjk_terms(chunk):
                if term in ZH_STOPWORDS:
                    continue
                count = counts.get(term, 0)
                if count < CONTENT_TF_MAX:
                    counts[term] = count + 1
        else:
            term = chunk.lower()
            if len(term) > CONTENT_MAX_TERM_LEN or term in EN_STOPWORDS:
                continue
            count = counts.get(term, 0)
            if count < CONTENT_TF_MAX:
                counts[term] = count + 1
    return counts


def query_terms(text: str) -> list[str]:
    """查询侧：文本 → 去重词条（保持首次出现顺序）。"""
    terms: list[str] = []
    seen: set[str] = set()
    for term in tokenize(text):
        if term not in seen:
            seen.add(term)
            terms.append(term)
    return terms


def parse_query(text: str) -> list[list[str]]:
    """查询文本 → 若干「AND 组」（组间为 OR）。

    * ``python 教程``     → ``[[python, 教程]]``：同时包含才算命中；
    * ``python OR rust``  → ``[[python], [rust]]``：任一命中即结果；
    * ``python | rust``   → 同上（``|`` 是 OR 的简写）。

    Returns:
        组列表；每个组内的词条需全部命中。空文本（或全是停用词）返回 ``[]``。
    """
    groups: list[list[str]] = []
    for part in _OR_SPLIT.split(text or ""):
        terms = query_terms(part)
        if terms:
            groups.append(terms)
    return groups


def flatten(groups: list[list[str]]) -> list[str]:
    """把查询组摊平成去重词条列表（生成摘要时找命中位置用）。"""
    out: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for term in group:
            if term not in seen:
                seen.add(term)
                out.append(term)
    return out