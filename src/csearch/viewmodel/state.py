"""UI 状态（声明式单一状态源）：UI = f(state)。

``@ui.observable`` 数据类，字段整体替换即自动触发引用它的组件重绘；
本层只描述「界面需要知道的一切」，不承载流程编排（编排见各 ViewModel）。
"""

from __future__ import annotations

from dataclasses import dataclass, field

import ui

from csearch.models.constants import (
    CONTENT_CARD_COLUMNS,
    CONTENT_FLUSH_SECONDS,
    CONTENT_MAX_FILE_MB,
    DEFAULT_COL_WIDTHS,
    DEFAULT_SCROLLBAR_MODE,
    DEFAULT_SCROLLBAR_WIDTH,
)
from csearch.models.entities import Bookmark, ContentStatus, QuerySpec, ResultItem
from csearch.models.enums import DialogKind, Focus, MenuKind


@dataclass
@ui.observable
class AppState:
    """唯一状态源：字段整体替换即自动触发声明式组件重绘。"""

    # ---- 搜索条件 ----
    query: str = ""
    # 程序化写入搜索框文本（清空 / 应用书签 / 启动回填）。搜索框控件由
    # SearchBar 用 use_memo 长期持有，只有它推进时才会重建并把文本下发客户端；
    # 用户输入路径走 on_change → state.query，期间绝不下发。
    query_set: str = ""
    query_set_seq: int = 0
    #: 当前搜索框前置路径限定的解析结果（空串 = 未限定；只用于界面反馈，
    #: 真正的过滤在 QuerySpec.path）。由 ViewModel 随输入同步更新。
    path_filter: str = ""
    category: str = "all"
    time_range: str = "any"
    size_range: str = "any"
    use_regex: bool = False  # 正则开关（正则在检索库里用 Python 正则过滤）
    #: 搜索范围：``name`` 文件名（默认，原有行为）/ ``content`` 文档内容（倒排）
    scope: str = "name"
    sort_col: str = "name"
    sort_desc: bool = False

    # ---- 外观 ----
    # 明暗模式（system / light / dark）。只作为「重绘触发器 + 持久化来源」：
    # 实际生效模式由 cs-ui 的主题运行时解析（system 时跟随系统亮度）。
    theme_mode: str = "system"
    #: 结果列表滚动条：显示方式（auto / always / hidden）与宽度档位（逻辑像素）
    scrollbar_mode: str = DEFAULT_SCROLLBAR_MODE
    scrollbar_width: int = DEFAULT_SCROLLBAR_WIDTH

    # ---- 结果 ----
    results: list[ResultItem] = field(default_factory=list)
    total: int = 0
    searching: bool = False
    elapsed_ms: float = 0.0

    # ---- 索引引擎状态 ----
    engine_ok: bool = True          # 引擎存在（可用）
    engine_ready: bool = False      # 索引可查询
    engine_msg: str = ""
    engine_version: str = ""
    engine_progress: float = -1.0   # 0~1；-1 = 未知（不画进度条）
    engine_action: str = ""         # "" / "elevate" / "retry"
    engine_count: int = 0           # 索引条目数
    #: 只读：索引能搜，但拿不到卷句柄 → 不会跟随文件系统变更（新建文件不出现）。
    #: 界面必须把这件事说出来，否则用户会以为「搜索坏了」。
    engine_readonly: bool = False
    #: 已发起提权重启（同进程只允许一次：防连点/启动自动提权并发拉起多份 UAC 与多开）
    elevating: bool = False

    # ---- 选中（集合变更时整体替换以触发重绘） ----
    selected: set[int] = field(default_factory=set)
    anchor: int = -1

    # ---- 内容搜索的命中卡片（每命中一处一张卡片，排在文件行下方） ----
    card_columns: int = CONTENT_CARD_COLUMNS  # 每行卡片数（窗口缩放时由 columns.adapt 更新）
    #: 已点过「展开全部」的文档（完整路径）：不展开时只显示前 CONTENT_CARD_PREVIEW 张
    expanded_matches: set[str] = field(default_factory=set)

    # ---- 焦点导航（key 重挂载实现 autofocus 切换） ----
    focus: Focus = Focus.SEARCH
    focus_epoch: int = 0

    # ---- 结果列宽（表头与行共用；单位逻辑像素） ----
    col_widths: dict[str, int] = field(default_factory=lambda: dict(DEFAULT_COL_WIDTHS))
    drag_col: str | None = None       # 正在拖拽调整的列
    hover_col: str | None = None      # 鼠标悬停的分隔条列
    row_width_snap: dict[str, int] | None = None  # 行重建节流快照（拖拽时低频更新）

    # ---- 设置（来自 config.json，启动时由 session 回填） ----
    settings_tab: str = "general"       # 设置对话框左侧大项：general / appearance / search / content
    #: 实时搜索（输入即搜）。关掉后输入不自动搜，等回车 / 刷新（F5）才搜。
    realtime_search: bool = True
    #: 搜索排除的文件夹（规范化完整路径）。丢进 QuerySpec.exclude → 内核查询期过滤。
    exclude_folders: list[str] = field(default_factory=list)
    #: 内容搜索的文件夹（规范化完整路径）：这些目录子树下的文本文档会被内容索引
    content_folders: list[str] = field(default_factory=list)
    content_max_file_mb: int = CONTENT_MAX_FILE_MB
    content_flush_seconds: int = CONTENT_FLUSH_SECONDS
    #: 设置面板「内容搜索」里的两个输入框（文本，点应用才解析落盘）
    content_max_mb_text: str = str(CONTENT_MAX_FILE_MB)
    content_flush_text: str = str(CONTENT_FLUSH_SECONDS)
    #: 内容索引状态快照（轮询整体替换；值相等时界面零重算）
    content: ContentStatus = field(default_factory=ContentStatus)

    # ---- 对话框（None = 关闭；删除无需确认，直接移入回收站） ----
    dialog: DialogKind | None = None
    bm_edit_id: str | None = None
    bm_name: str = ""
    hotkey_text: str = ""
    size_min: str = ""
    size_max: str = ""
    run_count_text: str = "0"
    run_count_path: str = ""
    #: 重命名对话框：目标文件的当前完整路径 + 正在编辑的新名称
    rename_path: str = ""
    rename_text: str = ""

    # ---- 右键菜单覆盖层（页面逻辑坐标；MenuKind 为 None 表示未打开） ----
    menu_kind: MenuKind | None = None
    menu_x: float = 0.0
    menu_y: float = 0.0
    menu_row: int = -1          # 目标结果行
    menu_bookmark: str = ""     # 目标书签 id

    # ---- 书签 ----
    bookmarks: list[Bookmark] = field(default_factory=list)

    # ---- 搜索编排内部 ----
    seq: int = 0              # 竞态防护：最新查询序号
    last_query: QuerySpec | None = None  # 最近执行的条件（增量加载复用）
    last_sort_col: str = "name"
    last_sort_desc: bool = False
    applied_gen: int = 0      # 已落地的索引代次（sync_loop 据此判断是否要重查）
    applied_cgen: int = 0     # 已落地的内容索引代次（内容模式据此判断是否要重查）
    loading_more: bool = False
    balloon_shown: bool = False
    quitting: bool = False
