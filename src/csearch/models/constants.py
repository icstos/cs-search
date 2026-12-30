"""全局常量与界面调参（单一事实来源，五层均可依赖）。

只放「值」与由这些值派生的纯函数，不含任何 IO、状态或流程编排。
"""

from __future__ import annotations

import os
from dataclasses import dataclass

# --------------------------------------------------------------------- 应用元信息
APP_TITLE = "CSearch - 极速文件搜索"
#: 提权重启时传给子进程的标记。子进程看到它却仍非管理员 = 用户拒绝了 UAC，
#: 此时不能再自动提权（否则 UAC 弹窗会无限循环）。
ELEVATED_FLAG = "--elevated"
#: 标记落到环境变量后，viewmodel 据此判断「本进程已经尝试过提权」
ELEVATED_ENV = "CSEARCH_ELEVATED"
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

# --------------------------------------------------------------------- NTFS 索引
# 每个卷一份纯二进制索引：<盘符>_<卷序列号>.csidx（USN 游标就存在文件头里，和内容
# 同一次落盘，不再另设边车文件）。
# 索引只存「FRN + 父 FRN + 名字 + 属性」，完整路径全靠 FRN 父子关系实时拼接；
# 一个 $FILE_NAME（一条硬链接）就是一条条目，所以多硬链接文件在每个目录下都能搜到。
INDEX_FILE_SUFFIX = ".csidx"


def local_appdata_dir() -> str:
    """本地应用数据目录（``%LOCALAPPDATA%``）。

    为什么不能直接 ``os.environ.get("LOCALAPPDATA", Path.home())``（改前先读）：某些
    启动环境（Git Bash、部分终端 / 代理进程）不传 ``LOCALAPPDATA`` / ``APPDATA``，
    旧兜底直接落到用户主目录 —— 同一台机器上会读到另一份「空配置」（内容文件夹、
    书签、窗口几何全丢），表现为「设置里配好的文件夹不生效」。兜底改拼 Windows
    的真实目录 ``%USERPROFILE%\\AppData\\Local``，与变量存在时完全等价。
    """
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return base
    profile = os.environ.get("USERPROFILE") or os.path.expanduser("~")
    return os.path.join(profile, "AppData", "Local")


def roaming_appdata_dir() -> str:
    """漫游应用数据目录（``%APPDATA%``）—— 配置 / 书签 / 运行历史都在它下面。

    与 :func:`local_appdata_dir` 同一套兜底：环境变量缺失时拼
    ``%USERPROFILE%\\AppData\\Roaming``，不能退回主目录本身。
    """
    base = os.environ.get("APPDATA")
    if base:
        return base
    profile = os.environ.get("USERPROFILE") or os.path.expanduser("~")
    return os.path.join(profile, "AppData", "Roaming")


def default_index_dir() -> str:
    """索引目录（不依赖 UI / 平台模块，便于测试覆盖）。"""
    return os.path.join(local_appdata_dir(), "CSearch", "index")

# --------------------------------------------------------------------- 排除文件夹

def normalize_folder_path(path: str) -> str:
    r"""把用户给的文件夹路径规范成入库形态：反斜杠、去尾斜杠、去引号空格。

    为什么要统一形态（改前先读）：同一个目录会被好几种写法送进来 —— 目录框给
    ``C:\foo``、手改配置写 ``C:/foo/``、粘带引号的 ``"C:\foo"``，不规范化的
    结果是「同一个目录」在列表里出现两条，引擎的路径比对也会各认各的。规范化是
    纯字符串处理，不读盘（目录当下存不存在由调用方自己判）。

    Args:
        path: 原始路径文本（可以为空）。

    Returns:
        规范化后的路径；空输入返回空串。盘符根（``C:\``）保留尾部反斜杠 ——
        它就是目录名的一部分，去掉后就不成其为根了。
    """
    import ntpath

    text = (path or "").strip().strip('"').strip("'").strip()
    if not text:
        return ""
    normalized = ntpath.normpath(text.replace("/", "\\"))
    # ntpath.normpath("C:") 得到 ``C:``（盘符相对路径写法），补回反斜杠成卷根
    if len(normalized) == 2 and normalized.endswith(":"):
        normalized += "\\"
    return normalized


def is_volume_root(path: str) -> bool:
    r"""是否整卷根目录（``C:\``）—— 排除它等于把整个盘清空，设置里不允许。"""
    normalized = normalize_folder_path(path)
    return len(normalized) == 3 and normalized.endswith(":\\")


def clean_folders(folders: list[str] | tuple[str, ...]) -> list[str]:
    """文件夹列表规范化 + 去重（大小写不敏感，保持首次出现的顺序）。

    排除列表与内容文件夹共用：手改配置、目录选择框、粘贴都能把同一个目录写成不同
    形态（``C:/foo/`` / ``"C:\\foo"``）；不收口成一种形态，列表里就会出现两条一模
    一样的项，引擎侧的路径比对也会对不上。纯字符串处理，不读盘。
    """
    seen: set[str] = set()
    cleaned: list[str] = []
    for folder in folders:
        normalized = normalize_folder_path(folder)
        if not normalized:
            continue
        key = normalized.casefold()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(normalized)
    return cleaned

# --------------------------------------------------------------------- 内容搜索（文本文档内容索引）
# 每个卷一份内容索引：<盘符>_<序列号>.csctx，与文件名索引同目录、同前缀。
# 文档唯一 ID 直接复用 NTFS FRN（卷内唯一）；内容索引**不存路径 / 名称 / 时间戳原文**，
# 结果的路径、大小、修改时间一律实时向 FRN 文件名索引查（见 ports.ContentEngine）。
CONTENT_INDEX_SUFFIX = ".csctx"

#: 会被内容索引的文本文档扩展名（含点、小写）。刻意只收「纯文本」：
#: docx / xlsx / pdf 是二进制容器，按字节读只会得到乱码，不属于本功能的范围。
TEXT_EXTS: frozenset[str] = frozenset({
    # 文档 / 笔记 / 日志
    ".txt", ".md", ".markdown", ".mdx", ".rst", ".org", ".adoc", ".log", ".nfo",
    ".tex", ".bib", ".srt", ".ass", ".vtt", ".lrc",
    # 数据 / 配置
    ".csv", ".tsv", ".json", ".jsonl", ".ndjson", ".yaml", ".yml", ".toml",
    ".ini", ".cfg", ".conf", ".properties", ".env", ".xml", ".plist", ".reg",
    # 网页 / 样式 / 脚本 / 源码
    ".html", ".htm", ".xhtml", ".css", ".scss", ".sass", ".less", ".js", ".jsx",
    ".mjs", ".cjs", ".ts", ".tsx", ".vue", ".svelte", ".py", ".pyw", ".pyi",
    ".java", ".kt", ".kts", ".gradle", ".groovy", ".scala", ".c", ".h", ".cc",
    ".cpp", ".hpp", ".cxx", ".cs", ".go", ".rs", ".rb", ".php", ".swift", ".m",
    ".mm", ".lua", ".pl", ".r", ".jl", ".dart", ".sql", ".graphql", ".proto",
    ".sh", ".bash", ".zsh", ".bat", ".cmd", ".ps1", ".psm1", ".vbs", ".awk",
})
#: 文档筛选层在热路径上按字节比扩展名（免去逐条解码）：由 TEXT_EXTS 派生
TEXT_EXTS_BYTES: frozenset[bytes] = frozenset(e.encode("ascii") for e in TEXT_EXTS)

#: 单文件体积上限（MB）：超过则跳过（不读内容、不入索引），可在设置里改
CONTENT_MAX_FILE_MB = 10
#: 「单文件上限 MB」的可配范围
CONTENT_MAX_MB_RANGE = (1, 2048)
#: 大文件按行截断：单个文档最多读取开头这么多字节（截到最后一个完整行）
CONTENT_READ_LIMIT = 512 * 1024
#: 增量落盘间隔（秒）。0 = 只在退出时统一落盘（避免频繁写盘）
CONTENT_FLUSH_SECONDS = 60
#: 「自动落盘间隔秒」的可配范围（0 = 只在退出时统一落盘）
CONTENT_FLUSH_RANGE = (0, 86_400)
#: 运行期变更防抖（秒）：一次保存 / 复制会连发几十条 USN，合并成一批再处理
CONTENT_DEBOUNCE_SECONDS = 0.6
#: 词条最大长度（超出丢弃：哈希、base64 之类长串对检索没有意义，只会撑大词表）
CONTENT_MAX_TERM_LEN = 48
#: 词频饱和上限：4 bit 就能装进倒排表的低位，打分已足够区分相关度
CONTENT_TF_MAX = 15
#: 命中片段回读：生成命中卡片时每篇最多读开头这么多字节（避免为片段整篇重读大文件）
SNIPPET_SCAN_BYTES = 128 * 1024
#: 命中卡片里命中位置前后各取多少字符（一张卡片只有一行，取太长也会被截断）
SNIPPET_RADIUS = 16


def human_size(size: int) -> str:
    """字节数 → 人类可读文本（``size <= 0`` 返回空串，供结果列与状态栏共用）。"""
    if size <= 0:
        return ""
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} PB"


# 结果落地分片大小 / 批间让出秒数。
# 每新增一行控件，flet 都要为它及其子树做一次注册（_configure_dataclass），实测约
# 0.9ms/行；片数越多，「整体重走一遍列表」的次数就越多，总开销随之上升。实测 200 条
# 结果落地：40/0.02 五片 ≈ 308ms，100/0.01 两片 ≈ 202ms。取 100 兼顾「批间让出事件
# 循环」与总开销。
RESULT_CHUNK = 100  # 结果落地分片大小：批间让出事件循环，输入/滚轮优先
CHUNK_RENDER_GAP = 0.01  # 分片之间让出的秒数

# --------------------------------------------------------------------- 外部变更同步
# 索引内核是我们自己的一条流水线（$MFT 全量 + USN 增量），因此不需要「查询探针」：
# 内核每次真正应用了变更就把 generation +1，viewmodel 只在 generation 变化时重查
# 一页并原地补丁，空闲时零查询开销。
# USN 增量节拍。取 400ms：一拍的成本是「打开卷句柄 + 一次 FSCTL_READ_USN_JOURNAL」，
# 实测约 0.5~1ms，占单核 0.2%；换来的是新建/改名/删除在半秒内可见。
INDEX_REFRESH_TICK_MS = 400
INDEX_STATUS_TICK_MS = 600  # 索引构建进度的轮询节拍（UI 侧；快照未变时零赋值）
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
#: 结果列表 ListView 的上下内边距（逻辑像素，与 results.py 的 padding 共用）：
#: 可滚动范围 = 内容总高 + 2 * 该值 - 视口高，两边必须用同一个常量。
RESULT_LIST_PAD_Y = 4
#: 滚轮聚合节拍（秒）：一帧内连续到达的多次滚轮合并成一次 ``scroll_to``（约 60 帧/秒）
WHEEL_FRAME_SEC = 0.016
#: 滚轮停止后的静止确认时间（秒）：等客户端 ``on_scroll`` 回传真实位置后再切回基准
WHEEL_SETTLE_SEC = 0.12
#: 视口探测偏移（逻辑像素）：几乎不可察觉地触发一次 ``on_scroll``，换回 viewport 尺寸
SCROLL_PROBE_OFFSET = 0.01
#: 结果列表滚动条显示方式：(键, 显示名)。键写入 config.json 的 scrollbar_mode。
SCROLLBAR_MODES: tuple[tuple[str, str], ...] = (
    ("auto", "自动"),
    ("always", "常显"),
    ("hidden", "隐藏"),
)
#: 结果列表滚动条宽度档位：(逻辑像素, 显示名)。键写入 config.json 的 scrollbar_width。
SCROLLBAR_WIDTHS: tuple[tuple[int, str], ...] = (
    (6, "细"),
    (10, "标准"),
    (14, "宽"),
)
#: 默认：常显、标准宽度 10px（用户可在设置 → 外观里调整）。
DEFAULT_SCROLLBAR_MODE = "always"
DEFAULT_SCROLLBAR_WIDTH = 10


@dataclass(frozen=True)
class ScrollbarSpec:
    """结果列表滚动条的解析结果（与 UI 框架无关的纯数据，便于测试与复算）。"""

    visible: bool
    thumb_visibility: bool
    track_visibility: bool
    thickness: float
    radius: float
    interactive: bool


def normalize_scrollbar_mode(mode: object) -> str:
    """规范化滚动条显示方式；未知值回退默认。"""
    text = str(mode or "").strip().lower()
    if any(key == text for key, _ in SCROLLBAR_MODES):
        return text
    return DEFAULT_SCROLLBAR_MODE


def normalize_scrollbar_width(width: object) -> int:
    """规范化滚动条宽度档位；非档位值回退默认。"""
    try:
        value = int(width)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return DEFAULT_SCROLLBAR_WIDTH
    if any(value == candidate for candidate, _ in SCROLLBAR_WIDTHS):
        return value
    return DEFAULT_SCROLLBAR_WIDTH


def normalize_scrollbar(mode: object, width: object) -> tuple[str, int]:
    """一次规范化 (显示方式, 宽度) 组合（配置加载 / 保存共用）。"""
    return normalize_scrollbar_mode(mode), normalize_scrollbar_width(width)


def scrollbar_spec(mode: object, width: object) -> ScrollbarSpec:
    """(显示方式, 宽度) → ListView 的 ``scroll=Scrollbar(...)`` 参数表。

    隐藏模式 ``visible=False``（视图传 ``scroll=None``）；自动模式滑块随滚动淡入
    （轨道不常驻）；常显模式滑块与轨道都常驻；圆角取宽度一半形成胶囊滑块。
    """
    normalized_mode, normalized_width = normalize_scrollbar(mode, width)
    thickness = float(normalized_width)
    radius = thickness / 2.0
    if normalized_mode == "hidden":
        return ScrollbarSpec(False, False, False, thickness, radius, False)
    if normalized_mode == "auto":
        return ScrollbarSpec(True, False, False, thickness, radius, True)
    return ScrollbarSpec(True, True, True, thickness, radius, True)


HEADER_HEIGHT = 34  # 表头高度：比行高多 4px，给列标题与升降序箭头留视觉呼吸
DEFAULT_COL_WIDTHS: dict[str, int] = {
    "name": 260,
    "path": 400,
    "size": 90,
    "mtime": 140,
    "run_count": 70,
    # 内容搜索用
    "rel": 96,
}
MIN_COL_WIDTHS: dict[str, int] = {
    "name": 80,
    "path": 100,
    "size": 60,
    "mtime": 80,
    "run_count": 50,
    "rel": 60,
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
# 内容搜索的列：与文件名模式同一套列，但「次数」换成「相关度」（命中词数 · 命中处数）。
# 正文命中不占列 —— 它是文件行下方的「命中卡片」区（见下方卡片布局段落）。
# 两套列共用同一个 col_widths 字典（列键互不重名），切换范围不丢各自拖好的宽度。
CONTENT_COLUMNS: list[tuple[str, str, int]] = [
    ("name", "名称", -1),
    ("path", "路径", -1),
    ("size", "大小", 1),
    ("mtime", "修改时间", 0),
    ("rel", "相关度", 1),
]
#: 内容搜索里可以点表头排序的列（相关度按命中词数 + 词频）
CONTENT_SORTABLE: frozenset[str] = frozenset({"name", "path", "size", "mtime", "rel"})


def columns_for(scope: str) -> list[tuple[str, str, int]]:
    """当前搜索范围对应的列定义（``name`` 文件名 / ``content`` 内容）。"""
    return CONTENT_COLUMNS if scope == "content" else COLUMNS


# --------------------------------------------------------------------- 内容搜索结果：命中卡片
# 内容搜索的结果是「两行」：第一行是文件（上面的表格列），第二行是正文命中 —— 每命中
# 一处一张卡片（命中词高亮 + 所在行号）。卡片**定宽定高**并按行排成网格，于是
# 一项结果占多少像素可以直接算出来（``content_item_height``）：键盘跟随滚动与
# 列表的滚动估算都无需先排版。
CONTENT_CARD_WIDTH = 300      # 卡片宽（逻辑像素）
CONTENT_CARD_HEIGHT = 30      # 卡片高
CONTENT_CARD_GAP = 6          # 卡片之间的横 / 纵间距
CONTENT_CARD_INSET = 12       # 卡片区相对文件行的左右缩进
CONTENT_CARD_TOP_GAP = 2      # 文件行与卡片区的间距
CONTENT_CARD_BOTTOM_GAP = 8   # 卡片区下沿与下一项之间的留白
CONTENT_CARD_PREVIEW = 6      # 折叠时每篇文档展示的卡片数（再多就点「展开全部」）
CONTENT_CARD_MAX = 200        # 每篇文档最多生成的卡片数（病态文档的兜底上限）
CONTENT_CARD_COLUMNS = 3      # 每行卡片数（默认窗口宽 1040 下的值；窗口缩放时由 adapt 更新）


def content_card_columns(width: float) -> int:
    """窗口宽 → 每行能排几张卡片（至少 1 张）。"""
    usable = float(width) - 2 * CONTENT_CARD_INSET
    return max(
        1, int((usable + CONTENT_CARD_GAP) // (CONTENT_CARD_WIDTH + CONTENT_CARD_GAP))
    )


def content_cards_visible(total: int, expanded: bool) -> int:
    """当前展示的卡片数：折叠只给前 ``CONTENT_CARD_PREVIEW`` 张，展开给全部。"""
    return total if expanded else min(total, CONTENT_CARD_PREVIEW)


def content_toggle_label(total: int, expanded: bool) -> str:
    """卡片区末尾「展开 / 收起」胶囊的文案；空串 = 不需要胶囊。"""
    if total <= CONTENT_CARD_PREVIEW:
        return ""
    return "收起" if expanded else f"展开全部 {total} 处"


def content_card_cells(total: int, expanded: bool) -> int:
    """卡片区要占的格子数（含「展开 / 收起」那一格）。"""
    return content_cards_visible(total, expanded) + (1 if total > CONTENT_CARD_PREVIEW else 0)


def content_item_height(total: int, expanded: bool, columns: int) -> int:
    """内容搜索一条结果的总高度：文件行 + 卡片网格（含「展开 / 收起」格）。"""
    if total <= 0:
        return ROW_HEIGHT
    cells = content_card_cells(total, expanded)
    lines = -(-cells // max(1, columns))  # 向上取整
    return (
        ROW_HEIGHT
        + CONTENT_CARD_TOP_GAP
        + lines * CONTENT_CARD_HEIGHT
        + (lines - 1) * CONTENT_CARD_GAP
        + CONTENT_CARD_BOTTOM_GAP
    )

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
MENU_ROW_ITEM_COUNT = 11  # 结果行菜单项数
MENU_BOOKMARK_ITEM_COUNT = 2  # 书签菜单项数
MENU_SEPARATOR_HEIGHT = 9  # 分隔线：1px 线 + 上下各 1 格外边距
MENU_ROW_SEPARATOR_COUNT = 3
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


