"""核心数据结构（不可变优先的 dataclass，显示字段在读取时预计算）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from csearch.models.constants import (
    CONTENT_FLUSH_SECONDS,
    CONTENT_MAX_FILE_MB,
    DEFAULT_SCROLLBAR_MODE,
    DEFAULT_SCROLLBAR_WIDTH,
)
from csearch.models.enums import WindowEventKind

# 事件桥的负载结构：{"type": 事件名, 其余为负载字段}
type BridgeEvent = dict[str, Any]


@dataclass(frozen=True)
class MatchCard:
    """一条正文命中片段（内容搜索结果的第二行卡片，一处命中 = 一张卡）。

    ``before`` / ``hit`` / ``after`` 是同一行里连续的三段（界面分别上色，命中词加粗）；
    拼接起来就是完整卡片文案（悬挂提示也用它）。
    """

    line: int    # 命中所在行号（1 起）
    before: str  # 命中前上下文（空白已折叠为单空格；行首被截断时以 … 开头）
    hit: str     # 命中的原文片段
    after: str   # 命中后上下文（行尾被截断时以 … 结尾）

    @property
    def text(self) -> str:
        """整张卡片的纯文本（三段拼接）。"""
        return f"{self.before}{self.hit}{self.after}"


@dataclass
class ResultItem:
    """单条搜索结果（size_str/date_str 预计算，渲染零开销）。"""

    name: str
    path: str
    full_path: str
    size: int | None
    mtime: datetime | None
    is_folder: bool
    ext: str
    size_str: str
    date_str: str
    run_count: int = 0  # 本地运行历史次数（SQLite）
    # ---- 以下仅在「内容搜索」时有值（文件名搜索保持默认空值，不影响现有渲染） ----
    matched: int = 0     # 命中的查询词数（相关度第一维）
    tf: int = 0          # 命中词频合计（相关度第二维）
    matches: tuple[MatchCard, ...] = ()  # 命中卡片：每处命中一张（最多 CONTENT_CARD_MAX 张）


@dataclass(frozen=True)
class QuerySpec:
    """一次搜索的完整条件（引擎无关的结构化描述）。

    为什么不沿用上一版的扁平查询串：新内核按自己的 SQL 检索，查询串需要
    再解析一遍既多一层转义、也无法表达「分类/时间/大小」这些结构化条件。
    不可变 dataclass 还能直接参与 ``==`` 比较（``last_query`` 判别用）。
    """

    keyword: str = ""
    category: str = "all"
    time_range: str = "any"
    size_range: str = "any"
    regex: bool = False
    #: 搜索排除的文件夹（规范化的完整路径，见 ``normalize_folder_path``）：这些目录自身
    #: 及其全部子项都不进结果。进 spec 而不是存在引擎里，是因为它参与 ``last_query``
    #: 的比较（排除列表变了 → 条件变了 → 要重查），也直接成为内核命中缓存的键。
    exclude: tuple[str, ...] = ()
    #: 搜索范围：``name`` 文件名（默认，原有行为）/ ``content`` 文本文档内容（倒排索引）。
    #: 进 spec 是为了让「范围」参与 ``last_query`` 比较：切范围 = 条件变了 → 要重查。
    scope: str = "name"
    #: 前置路径限定（规范化的绝对路径，如 ``C:\\Users\\Shawn\\projects``）：
    #: 关键词非空时只在「该目录自身及其全部子项」里匹配；关键词为空时列出该目录子树
    #: 全部条目。由 ``build_query`` 从搜索框文本解析（见 ``models.querypath``），
    #: 进 spec 同样是为了参与 ``last_query`` 比较与命中缓存键。
    path: str = ""


@dataclass(frozen=True)
class SearchOutcome:
    """一次分页查询的结果（rows 为本次请求区间内的条目，total 为全量匹配数）。"""

    rows: list[ResultItem]
    total: int


@dataclass(frozen=True)
class EngineStatus:
    """索引引擎状态快照（available=引擎存在；ready=索引可查询）。"""

    available: bool
    message: str = ""
    ready: bool = True
    #: 0~1 的构建进度；-1 表示进度未知（不画进度条）
    progress: float = -1.0
    #: 可执行的补救动作："elevate"（需管理员重启）/ "retry" / ""
    action: str = ""
    #: 索引条目数（就绪后展示，未就绪为 0）
    count: int = 0


@dataclass(frozen=True)
class ContentStatus:
    """内容索引状态快照（轮询接口每次整体替换 → 值相等时界面零重算）。

    ``generation`` 与文件名索引的 ``generation`` 同义：内容有增/删/改就 +1，
    viewmodel 的同步循环只在它变化时重查当前结果页。
    """

    available: bool = True          # 内容引擎存在
    ready: bool = False             # 已完成首次对齐，可以搜内容
    building: bool = False          # 正在对齐 / 重建 / 增量追平
    incremental: bool = False       # 本次对齐是在已有持久化索引上做增量（非首次 / 重建）
    progress: float = -1.0          # 0~1 构建进度；-1 = 未知（不画进度条）
    docs: int = 0                   # 已索引文档数（含已扫描但无词条的文档）
    terms: int = 0                  # 词表大小
    postings: int = 0               # 倒排表项数（文档-词条对）
    size_bytes: int = 0             # 内容索引文件总体积（落盘后统计）
    elapsed_ms: float = 0.0         # 最近一次整卷对齐（构建 / 增量对齐）的耗时（毫秒）
    generation: int = 0             # 内容内容版本号（文档增删改即 +1）
    message: str = ""               # 状态文案（未就绪 / 构建中时展示）
    error: str = ""                 # 最近一次错误（非空则状态栏标红）


@dataclass
class Bookmark:
    """书签：搜索条件组合。"""

    id: str
    name: str
    query: str
    category: str
    time_range: str
    size_range: str


@dataclass
class WindowGeometry:
    """窗口几何（left/top 为 None 表示由系统决定）。"""

    width: int = 1040
    height: int = 680
    left: int | None = None
    top: int | None = None
    maximized: bool = False


@dataclass
class AppConfig:
    """应用配置（%APPDATA%/CSearch/config.json）。"""

    window: WindowGeometry
    hotkey: str
    start_hidden: bool = False
    theme: str = "system"  # system / light / dark
    #: 结果列表滚动条：显示方式（auto / always / hidden）与宽度档位（逻辑像素）
    scrollbar_mode: str = DEFAULT_SCROLLBAR_MODE
    scrollbar_width: int = DEFAULT_SCROLLBAR_WIDTH
    #: 非管理员启动时是否自动以管理员身份重启。
    #:
    #: 为什么默认开（改前先读）：读取 ``$MFT`` / USN 日志需要卷句柄，非管理员拿不到，
    #: 于是索引只能读不能更新 —— **新建的文件永远不会出现在结果里**。为这个体验
    #: 付一次 UAC 是划算的；不想提权的用户可以在 config.json 里关掉。
    elevate_on_start: bool = True
    #: 是否启用「实时搜索」（输入即搜）。默认开：输入防抖后自动搜索；
    #: 关掉后只能由回车 / 刷新（F5）触发搜索（存量的大结果集不会被打断）。
    realtime_search: bool = True
    #: 搜索排除的文件夹（规范化完整路径）。这些目录自身及其全部子项不出现在结果里。
    exclude_folders: list[str] = field(default_factory=list)
    #: 内容搜索的文件夹（规范化完整路径）：这些目录子树下的文本文档会被内容索引。
    content_folders: list[str] = field(default_factory=list)
    #: 内容索引：单文件体积上限（MB），超过则跳过
    content_max_file_mb: int = CONTENT_MAX_FILE_MB
    #: 内容索引：增量落盘间隔（秒）；0 = 只在退出时统一落盘
    content_flush_seconds: int = CONTENT_FLUSH_SECONDS


@dataclass(frozen=True)
class KeyStroke:
    """归一化后的按键输入（与 UI 框架无关）。"""

    key: str  # 小写、去空格的键名，如 "f5" / "arrowdown" / "enter"
    ctrl: bool = False


@dataclass(frozen=True)
class WindowEventData:
    """归一化后的窗口事件（与 UI 框架无关）。"""

    kind: WindowEventKind
