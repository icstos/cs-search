"""核心数据结构（不可变优先的 dataclass，显示字段在读取时预计算）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from csearch.models.enums import WindowEventKind

# 事件桥的负载结构：{"type": 事件名, 其余为负载字段}
type BridgeEvent = dict[str, Any]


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


@dataclass(frozen=True)
class KeyStroke:
    """归一化后的按键输入（与 UI 框架无关）。"""

    key: str  # 小写、去空格的键名，如 "f5" / "arrowdown" / "enter"
    ctrl: bool = False


@dataclass(frozen=True)
class WindowEventData:
    """归一化后的窗口事件（与 UI 框架无关）。"""

    kind: WindowEventKind
