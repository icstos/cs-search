"""全局常量与界面调参（单一事实来源，五层均可依赖）。

只放「值」与由这些值派生的纯函数，不含任何 IO、状态或流程编排。
"""

from __future__ import annotations

# --------------------------------------------------------------------- 应用元信息
APP_TITLE = "CSearch - 极速文件搜索"
# 正文/等宽字体交由 cs-ui 按运行平台选择（见 ui.core.fonts），应用不再自带字体资源
ICON_ASSET = "icon_windows.ico"

# --------------------------------------------------------------------- 主题
#: 明暗模式取值；"system" 跟随 Windows 的应用主题
THEME_MODES: tuple[str, ...] = ("system", "light", "dark")
DEFAULT_THEME = "system"

# --------------------------------------------------------------------- 全局热键
DEFAULT_HOTKEY = "alt+space"
#: 修饰键写法（含常见别名）；判定「热键是否为空转」的唯一依据
HOTKEY_MODIFIERS = frozenset(
    {"alt", "ctrl", "control", "shift", "win", "cmd", "super", "meta"}
)


def is_valid_hotkey(combo: str) -> bool:
    """热键规格是否合法：必须至少包含一个**非修饰键**，且不含空段。

    为什么这是硬性校验（改前先读）：pynput 的 ``HotKey`` 以「已按下键集合 == 组合
    集合」判定触发，所以纯修饰键组合（``alt`` / ``ctrl+alt``）就等于「单键热键」——
    仅按下 Alt 就会唤起窗口。而组合串解析会丢弃空段，于是 ``"alt+"`` 这种写错的
    组合也会静默退化成 ``<alt>``，同样一按 Alt 就激活。故在注册入口统一拒绝。
    """
    parts = [p.strip().lower() for p in (combo or "").split("+")]
    if any(not p for p in parts):
        return False  # "alt+" / "+space" / ""：残缺组合，会退化成单键热键
    return any(p not in HOTKEY_MODIFIERS for p in parts)


# --------------------------------------------------------------------- 搜索调参
PAGE_SIZE = 200  # 每页加载条数
MAX_LOADED = 5000  # 单会话最大加载量
DEBOUNCE_MS = 120  # 输入防抖毫秒数（索引端首屏 <5ms，防抖是主要感知延迟）
# FTS5 trigram 至少需要 3 个字符才有索引项；更短的关键词走名称序扫描兜底。
FTS_MIN_TOKEN = 3
# 排序查询的路径选择：命中稠密时「按排序索引顺序扫、命中即停」比「物化全部命中
# 再排序」快两个数量级；命中稀疏时顺序扫要走过大量不匹配的行，排序命中集更便宜。
# 判据是「预计要扫过的索引行数」与「命中数」的比值 —— 按索引扫一行和排序一行的
# 单价接近，所以扫描量超过命中数的这个倍数就退回排序。见 search_store._sorted_page。
ORDERED_SCAN_SLACK = 2.0

# --------------------------------------------------------------------- NTFS 索引
# 索引分两层（改前先读 src/csearch/infra/search_store.py 顶部说明）：
#   1) 源索引：py-ntfs-quick-index 在卷根 `<盘>:\pnqi.index.sqlite` 用 MFT 建、USN 增量；
#   2) 检索库：本应用在 %LOCALAPPDATA%/CSearch/index 下维护的 FTS5 派生库。
# 检索库可脱离源索引独立读取（无需管理员），因此只读模式也能极速搜索。
PNQI_INDEX_NAME = "pnqi.index.sqlite"
SEARCH_INDEX_NAME = "search_index.sqlite"
SEARCH_INDEX_SCHEMA = 2
# 名称序 rank 的间隙：新文件插入时取前后中点，65536 个间隙足够日常使用；
# 用尽时只在本地区间内重排（见 search_store._rebalance）。
RANK_GAP = 65536


def default_search_index_dir() -> str:
    """检索库目录（不依赖 UI / 平台模块，便于测试覆盖）。"""
    import os

    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "CSearch", "index")
# 结果落地分片大小 / 批间让出秒数。
# 每新增一行控件，flet 都要为它及其子树做一次注册（_configure_dataclass），实测约
# 0.9ms/行；片数越多，「整体重走一遍列表」的次数就越多，总开销随之上升。实测 200 条
# 结果落地：40/0.02 五片 ≈ 308ms，100/0.01 两片 ≈ 202ms。取 100 兼顾「批间让出事件
# 循环」与总开销。
RESULT_CHUNK = 100  # 结果落地分片大小：批间让出事件循环，输入/滚轮优先
CHUNK_RENDER_GAP = 0.01  # 分片之间让出的秒数

# --------------------------------------------------------------------- 外部变更同步
# 索引内核是我们自己的一条流水线（pnqi 的 USN 增量 → 检索库同步），因此不再需要
# 上一版「两级查询探针」：内核每次真正应用了变更就把 generation +1，viewmodel 只在
# generation 变化时重查一页并原地补丁，空闲时零查询开销。
INDEX_REFRESH_TICK_MS = 800  # 源索引 USN 增量节拍
INDEX_STATUS_TICK_MS = 600  # 索引构建进度的轮询节拍（UI 侧）
SYNC_TICK_MS = 500  # viewmodel 检查 generation 的节拍

# --------------------------------------------------------------------- 文件分类
# 分类 → 扩展名集合（含点，小写）。folder 走 is_dir，不在此表。
CATEGORY_EXTS: dict[str, frozenset[str]] = {
    "doc": frozenset({
        ".txt", ".md", ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt",
        ".pptx", ".csv", ".rtf", ".odt", ".ods", ".odp", ".epub", ".mobi",
        ".wps", ".et", ".dps", ".tex", ".log",
    }),
    "pic": frozenset({
        ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".svg", ".ico",
        ".tif", ".tiff", ".heic", ".heif", ".raw", ".psd", ".ai",
    }),
    "video": frozenset({
        ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm", ".m4v",
        ".mpg", ".mpeg", ".ts", ".rmvb", ".3gp",
    }),
    "audio": frozenset({
        ".mp3", ".flac", ".wav", ".aac", ".ogg", ".m4a", ".wma", ".ape",
        ".opus", ".aiff",
    }),
    "archive": frozenset({
        ".zip", ".rar", ".7z", ".gz", ".bz2", ".xz", ".tar", ".iso",
        ".cab", ".jar", ".war", ".zst",
    }),
    "exe": frozenset({
        ".exe", ".msi", ".bat", ".cmd", ".com", ".ps1", ".vbs", ".scr",
        ".appx", ".msix",
    }),
    "lnk": frozenset({".lnk", ".url"}),
}

# --------------------------------------------------------------------- 窗口
MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT = 760, 480

# --------------------------------------------------------------------- 结果列表
ROW_HEIGHT = 30  # 固定行高（逻辑像素）：懒加载估算滚动范围 + 键盘跟随滚动
HEADER_HEIGHT = 34  # 表头高度：比行高多 4px，给列标题与升降序箭头留视觉呼吸
DEFAULT_COL_WIDTHS: dict[str, int] = {
    "name": 260,
    "path": 400,
    "size": 90,
    "mtime": 140,
    "run_count": 70,
}
MIN_COL_WIDTHS: dict[str, int] = {
    "name": 80,
    "path": 100,
    "size": 60,
    "mtime": 80,
    "run_count": 50,
}
MAX_COL_WIDTH = 900
# 列定义：(列键, 标题, 对齐 -1 左 / 0 中 / 1 右)
COLUMNS: list[tuple[str, str, int]] = [
    ("name", "名称", -1),
    ("path", "路径", -1),
    ("size", "大小", 1),
    ("mtime", "修改时间", 0),
    ("run_count", "次数", 1),
]

# --------------------------------------------------------------------- 过滤器选项
CATEGORIES: list[tuple[str, str]] = [
    ("all", "全部"),
    ("folder", "文件夹"),
    ("doc", "文档"),
    ("pic", "图片"),
    ("video", "视频"),
    ("audio", "音频"),
    ("archive", "压缩包"),
    ("exe", "可执行文件"),
    # 快捷方式：.lnk（本地快捷方式）+ .url（网页快捷方式），按扩展名筛选。
    ("lnk", "快捷方式"),
]

TIME_RANGES: list[tuple[str, str]] = [
    ("any", "任意时间"),
    ("today", "今天"),
    ("week", "本周"),
    ("month", "本月"),
    ("year", "本年"),
]

SIZE_RANGES: list[tuple[str, str]] = [
    ("any", "任意大小"),
    ("lt1mb", "小于 1MB"),
    ("1mb-100mb", "1MB - 100MB"),
    ("100mb-1gb", "100MB - 1GB"),
    ("gt1gb", "大于 1GB"),
    ("custom", "自定义…"),
]

# --------------------------------------------------------------------- 自绘右键菜单几何
# 面板与命中夹紧共用：面板宽度、单条目高度、面板内边距、条目数（贴边夹紧用）。
MENU_WIDTH = 220
MENU_ITEM_HEIGHT = 30
MENU_PANEL_PADDING = 4  # 面板四周内边距（渲染）
MENU_ROW_ITEM_COUNT = 7  # 结果行菜单项数
MENU_BOOKMARK_ITEM_COUNT = 2  # 书签菜单项数
MENU_SEPARATOR_HEIGHT = 9  # 分隔线：1px 线 + 上下各 1 格外边距
MENU_ROW_SEPARATOR_COUNT = 2
MENU_BOOKMARK_SEPARATOR_COUNT = 1


def menu_height(item_count: int, separator_count: int = 0) -> float:
    """菜单面板的实际像素高度（贴边夹紧用）。

    分隔线也要算进去：少算十几像素，菜单的边缘就会压到屏幕外。
    """
    return (
        item_count * MENU_ITEM_HEIGHT
        + separator_count * MENU_SEPARATOR_HEIGHT
        + MENU_PANEL_PADDING * 2
    )


