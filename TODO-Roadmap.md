
# Roadmap

# 概述
> 下方 ini 块为已按当前实现校准的项目规格；TODO 段保留历史修复记录，便于追溯踩坑原因。

## 特性
- 替代开始菜单
- 替代文件搜索
- 直接进行web搜索
- 剪贴板搜索

## 优点
- 速度快：
- 界面美观
- 可定制：主题、快捷键盘
- 实用易用

参考 Everything 的交互，用本地 NTFS 索引实现文件名/路径搜索；文本文档内容由独立的内容倒排索引搜索（文档 ID 复用 FRN，见 2026-12-18 记录）
```ini
# 项目目标
使用 Python(3.12+) + cs-ui（自有 UI 组件库，底层 Flet）+ 自研 NTFS 索引内核，在 Windows 平台实现本地 NTFS 文件搜索工具。索引内核从零实现「FRN 树 + 纯二进制索引」：直读 $MFT、USN 增量、内存名称序二分；不依赖 Everything / py-ntfs-quick-index / 任何第三方搜索 SDK。采用声明式 UI 架构，实现原生级极速搜索体验，界面简洁高效，操作顺滑无卡顿。

## 技术栈强制约束
1.  UI 框架：cs-ui 1.2（`import ui`，唯一 UI 依赖、自带同系列 flet 1.2.x，不再直接依赖 flet；严格遵循声明式写法，基于控件组合构建界面）
2.  搜索内核：自研（`src/csearch/infra/mftidx/`）。直读 $MFT 建 FRN 树（只存 FRN / 父FRN / 名字 / 属性 / 体积 / 时间，**不存完整路径**）、USN Change Journal 增量、纯二进制落盘（struct + bisect 标准库）；MFT 结构解析仅依赖 `dissect.ntfs`，其余全用标准库
3.  异步规则：所有 SDK 同步调用必须通过 `asyncio.to_thread` 放入线程池执行，**严禁阻塞 UI 事件循环**，保证 UI 全程无冻结
4.  配套依赖：
    - 文件操作：使用系统原生 API（os.startfile、subprocess 调用资源管理器并选中文件）
    - 剪贴板：cs-ui 的 Clipboard 服务（文本复制；文件对象复制 / 剪切走系统原生 CF_HDROP）
    - 全局热键：pynput
    - 回收站删除：Win32 Shell API（`SHFileOperationW` + `FOF_ALLOWUNDO`，仅标准库 ctypes）
    - 数据持久化：本地 JSON 文件存储书签与配置
5.  运行平台：Windows 10/11，适配高 DPI 显示

## 核心功能（必须完整实现）
### 1. 极速搜索引擎
- 实时输入搜索：搜索框输入防抖 120ms，输入即触发搜索，结果毫秒级回显（2.13M 条目首屏 1.0ms）
- 搜索语法：空格分隔关键词（AND）、文件名子串匹配、`abc*` 前缀、`"完整名字"` 精确、正则表达式；分类/时间/大小走结构化筛选（分类位图 O(1) 判定）
- 结果排序：支持按文件名、路径、大小、修改时间排序，表头点击切换升降序（名称序 = 名称序数组直取，1ms；前缀/精确走 bisect ≤1ms；其它列一次性排序命中集并缓存，翻页 1~3ms）
- 高性能列表：结果懒加载，首次默认加载前 200 条，滚动触底增量加载，避免万级结果导致 UI 卡顿
- 状态反馈：底部状态栏实时显示命中结果总数、搜索耗时、引擎状态与版本号

### 2. 实时索引同步
- 索引变更走 USN 增量：每 0.8s 回放一批并就地更新内存索引（增/删/改名/写盘），generation +1；界面只在代次变化时重查已加载区间并原地打补丁（实测 0.3~0.9s 内可见）
- 界面无闪烁增量更新，不打断用户当前选中状态
- 启动时检测各卷的二进制索引；缺失时（管理员）后台用 $MFT 全量建库并显示进度，非管理员给出提权引导；残留槽位过多时后台重压索引文件（不影响查询）

### 3. 全量文件操作（右键菜单 + 快捷键）
右键菜单包含以下操作，全部支持系统原生交互，支持多选批量执行：
- 打开文件：调用系统默认程序打开选中文件
- 打开文件所在位置：在资源管理器中打开并高亮选中对应文件
- 复制完整路径：将文件绝对路径写入剪贴板
- 复制文件名：仅将文件名写入剪贴板
- 删除文件：删除选中项到回收站（无需确认，可恢复），删除后自动刷新结果并选中下一项

### 4. 多维过滤器
- 搜索行内提供分类/修改时间/大小下拉筛选，全部与当前搜索关键词叠加生效
- 内置分类：全部、文件夹、文档、图片、视频、音频、压缩包、可执行文件
- 支持按修改时间范围筛选（今天、本周、本月、本年）
- 支持按文件大小区间筛选

### 5. 书签系统
- 支持将当前搜索条件（关键词+过滤器组合）保存为书签，可自定义命名
- 书签持久化存储到本地配置文件，程序启动自动加载
- 搜索框为空时主区展示书签卡片，点击一键应用对应搜索条件
- 支持书签重命名、删除管理

### 6. 全局热键与系统托盘
- 默认全局热键 `Alt + Space`，一键唤起/隐藏主窗口，唤起后自动聚焦搜索框
- 关闭窗口默认最小化到系统托盘，后台常驻不退出
- 托盘图标支持右键菜单：显示主窗口、退出程序
- 支持在设置中自定义热键

### 7. 键盘快捷导航
- 搜索框按 `↓` 直接跳转至结果列表第一项
- 结果列表支持 `↑/↓` 键切换选中项，`Enter` 直接打开文件
- `ESC` 一键清空搜索框内容
- 配套常用快捷键：F5 刷新、Ctrl+D 复制路径、Ctrl+E 打开所在位置

## UI/UX 设计规范
1.  布局结构：顶部搜索栏 + 主区（结果列表 / 书签面板） + 底部状态栏
2.  视觉风格：简洁轻量化，参考 Everything 紧凑布局，降低信息干扰，美观、科学、清晰
    - 列表为平整内容面（无斑马纹），靠选中态反馈位置
    - 不同文件类型展示对应系统默认图标，提升辨识度
    - 字体大小适中，行高紧凑，保证单屏展示更多结果
3.  交互反馈：所有操作给出 ui.Message 轻提示（如复制成功、删除完成），整体操作自然丝滑
4.  窗口特性：支持调整窗口大小、最大化，自动记忆上次关闭时的窗口尺寸与位置

## 代码架构要求
1.  声明式设计：所有 UI 采用 cs-ui 控件组合声明，业务逻辑与 UI 层完全分离
2.  模块化拆分：按 models / infra / service / viewmodel / view 五层拆分，禁止跨层与反向依赖
    - `infra/mftidx/`：自研索引内核（codec / winvol / mft / usn / binfmt / volume / engine）
    - `infra/file_ops.py`：系统原生文件操作
    - `service/bookmarks.py`：书签业务规则（持久化在 infra/json_store.py）
    - `infra/tray.py`：全局热键监听与系统托盘
    - `view/` 目录：搜索栏、结果列表、书签面板、状态栏、对话框、右键菜单
3.  状态管理：统一管理搜索状态、选中状态、过滤器状态，状态变更自动驱动 UI 更新
4.  异常处理：所有 SDK 调用、系统调用增加异常捕获，错误提示友好，程序不崩溃

## 交付要求
- 输出可直接运行的完整项目代码，提供入口文件与 pyproject.toml 依赖说明
- 核心逻辑附带必要注释，关键性能优化点标注说明
- 优先保证搜索流畅度与操作手感，贴近原生 Everything 的使用体验
```

# TODO
2026-12-31：修复 BUG「搜索框聚焦时按 Ctrl+A 把最多 5000 条结果全部选中（随后回车批量打开）」（版本 4.6.2）。根因：页面级 `page.on_keyboard_event` 是窗口级回调，搜索框聚焦时同样会收到按键（输入框自己也处理同一按键）；`KeyboardViewModel.handle` 只有 Ctrl+C / Ctrl+X / F2 / Enter / Delete 等带 `state.focus == Focus.LIST` 守卫，Ctrl+A（全选结果）、Ctrl+D（复制路径）、Ctrl+E（定位）、F5 没有焦点判断——搜索框里按 Ctrl+A 会把 `state.selected` 设成全部已加载结果，焦点仍是 SEARCH，紧接着回车走 `submit()` 的「已有选中直接打开」→ `open_selected()` 批量 `os.startfile`。修复：① `keyboard.py` 新增 `_SEARCH_FOCUS_ALLOWED` 白名单（`(False, escape)`、`(False, arrowdown)`、`(False, f5)`），`handle` 在对话框 / 冷却判断之后、分发之前对 `state.focus == Focus.SEARCH` 且不在白名单的按键直接 return，其余键交还输入框原生行为；② Ctrl+A 分支补 `state.focus == Focus.LIST` 守卫（与其他列表快捷键一致）；③ 回归：`tests/test_file_actions.py::ShortcutTests` 新增 `test_ctrl_a_does_not_select_results_in_search_focus`（不选中、不扩大原有选中）、`test_ctrl_a_selects_all_results_in_list_focus`、`test_page_shortcuts_blocked_in_search_focus_except_allowlist`（Ctrl+D/E/F2/Delete/Enter 不触发，F5 刷新 / Esc 清空 / ↓ 进列表仍生效）。验证：修复前临时探针（沿用测试壳 `KeyboardViewModel`，Focus.SEARCH，3 条结果）`Ctrl+A` → selected=3/3、Ctrl+D/E 触发 copy_paths/reveal；修复后同探针 selected=0/3、Ctrl+D/E 无动作、F5 触发 search、列表焦点 Ctrl+A 仍全选 [0,1,2]；`tests.test_file_actions` 40 例与全量 `unittest`、`compileall` 通过。
2026-12-31：修复 BUG「ProgressBar() got an unexpected keyword argument 'left'」并适配 cs-ui 1.2.2 组件参数面（版本 4.6.1）。根因：cs-ui 近期把 `ProgressBar` 从 `@ft.control class ProgressBar(ft.ProgressBar)` 改成随主题重绘的函数构建器，参数收窄为显式白名单（`progress / role / color / bgcolor / bar_height / border_radius / width / height / semantics_*`），不再继承 flet 的 `left / top / right / bottom` 与 `value`；本应用三处调用仍传旧字段：`view/results.py` 搜索中顶部进度条传 `left=0, top=0, right=0`，索引构建卡与内容构建卡传 `value=progress`（后两处同样是下一次进入该分支才炸的隐患）。修复：① 两张构建进度卡改传 `progress=progress`（0~1 比例，对应 cs-ui 新语义）；② 抽出 `_search_progress_bar()`，Stack 贴边定位交给外层 `ui.Container(left=0, top=0, right=0, height=2, ignore_interactions=True)`，内层 `ui.ProgressBar(height=2, color=ACCENT, bar_height=2)` 只负责不确定动画，且不拦截结果行点击；③ 依赖与文档基线同步到 cs-ui 1.2.2 / flet 1.2.2（`pyproject.toml>=1.2.2,<1.3`、README、AGENTS）；④ 回归护栏：`tests/test_ui_baseline.py` 的控件树扫描补入 `_search_progress_bar / _indexing_card / _content_card(progress=…)`，新增 `SearchProgressBarTests`（容器定位断言）与 `CsUiCallContractTests`（AST 扫全部 `ui.*(...)` 调用点，用 `inspect.signature` 对账 cs-ui 组件可接受的关键字，同类契约漂移直接红灯）。验证：全量 `unittest` 与 `compileall` 通过；修复前 `ui.ProgressBar(left=...)` / `ui.ProgressBar(value=...)` 均复现 `TypeError`，修复后三处控件树构建与 validate 全绿。
2026-12-31：修复 BUG「每次启动都对内容索引做全量重建，持久化 `.csctx` 没被复用」（版本 4.6.0）。根因：内容引擎线程与 MFT 索引线程同时起步，`ContentIndexEngine._load_existing` 启动最初扫描 `volumes()` 时 `.csidx` 还在后台加载（为空），什么都没恢复；随后卷就绪触发整卷对齐（`_plan_volume`）直接 `ContentIndex(root, serial)` 新建空索引，于是每次启动重读 / 重分词 / 重写全部文档并覆盖 `.csctx`。修复：① 持久化恢复收敛为唯一按需入口 `_index_for(handle)`（每卷每序列号只读一次盘，缺失 / 版本不符 / 损坏 / 卷序列号变化才从空索引开始），`_load_existing`、`_plan_volume`、`_apply_changes` 共用，无论卷何时就绪都先恢复 `.csctx` 再按基线增量对齐；② 对齐不再预先拼全部候选路径：`VolumeIndex._text_file_slots` 统一候选扫描，`text_file_meta` 只返回 `(FRN, 槽位, 体积, 日期码)`，`DocumentSelector.scan / document` 只对真正需要读盘的文档物化路径（原 `list_text_files` 语义不变）；③ `.csctx` 格式版本 2：文件头持久化 `max_file_mb` 配置指纹，上限变化只摘除体积大于 `min(旧, 新)` 上限的文档基线交给对齐重算（调大重读、调小剔除词条，其余零重读），运行期 `configure` 改上限同样生效；④ 仅改 `content_flush_seconds` 时发 `flush` 唤醒而不再触发整卷对齐；⑤ 状态文案区分首次建库「正在索引内容」与重启增量「正在增量更新内容索引」（`ContentStatus.incremental`，结果页卡片标题同步），无变更的启动不闪烁构建态。新增回归 `test_restart_with_late_volume_reuses_persisted_index`（晚到卷重启 0 次读盘）、`test_restart_with_late_volume_indexes_only_changed_document`（仅改动文档 1 次读盘）、`test_limit_change_reindexes_only_oversized_documents`（持久化 + 运行期上限变化只重算受影响文档）、`test_text_file_meta_matches_list_text_files`（候选元数据与完整列表一致可复算）。验证：全量 `unittest` 193 例通过、`compileall` 通过；临时探针复现旧实现第二次启动读 2 篇 → 修复后读 0 篇并清理探针。
2026-12-30：滚动条实现代码清理（版本 4.5.9）。① 归一化逻辑收敛：`models/constants.py` 新增 `normalize_scrollbar(mode, width)`
组合入口，`ConfigService` 的加载 / 保存与 `SettingsViewModel` 共用；JSON 存储只保留空值兜底与透传，不再重复 `strip/lower`
与类型强转。② 设置写入去重：`SettingsViewModel` 的显示方式 / 宽度切换统一走 `_apply_scrollbar`，规范化 → 比较 → 落盘 →
回写一次完成，`set_scrollbar_width` 直接接受界面字符串，外观页删除 `_set_scrollbar_width` 解析函数。③ 视图复用：外观页抽取
`_segmented_button` / `_choice_row`，主题、滚动条显示方式与宽度三处分段控件共用同一构建逻辑。④ 主题入口复用：
`ui_theme.apply_page_theme` 统一「种子色 + 模式 + `ui.apply_theme` + `style_scrollbars`」，启动（`bootstrap._configure_page`）
与运行时切换（`UiTheme.apply`）共用，删除 `bootstrap._apply_theme`。⑤ 清理面向旧实现 / 旧配置的兼容措辞与冗余注释，同步精简
滚动条相关文档注释。验证：全量 `unittest` 189 例通过、`compileall` 通过。
2026-12-30：修复 BUG「配置搜索结果滚动条后右侧仍无滚动条显示」（版本 4.5.8）。根因：cs-ui 1.2 的主题不仅把滚动条
配色设为 `TRANSPARENT`，还设了 `scrollbar_theme.cross_axis_margin=-10`（负外边距把滑块推到滚动区右缘外 10px）。本应用
页面 `padding=0` 全幅铺满，ListView 右缘贴窗口边，10px 宽的滑块整条落在窗口之外被裁剪，所以即使控件级
`ui.Scrollbar(thumb_visibility=True, track_visibility=True)`、配色已覆盖、事件与数据都正常，窗口右侧仍完全看不到滚动条。
修复：`infra/ui_theme.py::style_scrollbars` 在覆盖滑块 / 轨道配色的同时把 `cross_axis_margin` 收回 `2.0`（模块常量
`_SCROLLBAR_CROSS_AXIS_MARGIN`，滑块留在视口内、距右缘 2px 呼吸间距，保留 cs-ui 的 4px / 圆角 10 / `main_axis_margin=5`
几何）；`tests/test_scrollbar.py::ScrollbarThemeStylingTests` 增补断言 `cross_axis_margin` 等于该常量且非负。验证：隔离配置
启动真实应用（`CSEARCH_QUERY=row`，1723 条结果）截图实测右侧 10px 胶囊滑块与淡轨道常显、可滚轮联动；全量 `unittest`
189 例通过、`compileall` 通过；临时诊断脚本与探针进程已全部清理。
2026-12-30：配置搜索结果滚动条功能（版本 4.5.7）。根因：① cs-ui 1.2 主题把滚动条滑块 / 轨道颜色都设为 `TRANSPARENT`，结果列表即使传 `ui.Scrollbar(thumb_visibility=True, track_visibility=True, thickness=10)` 也看不见，且滚轮桥兜底掩盖了滚动条的缺失；② 原参数硬编码（常显、10px、无圆角），无法按桌面习惯调整显示方式与粗细。改动：① `models/constants.py` 新增单一换算源：`SCROLLBAR_MODES`（auto 自动淡入 / always 常显 / hidden 隐藏）、`SCROLLBAR_WIDTHS`（6 细 / 10 标准 / 14 宽）、默认 `always` + `10`（保持既有行为）、`ScrollbarSpec` 与纯函数 `normalize_scrollbar_mode / normalize_scrollbar_width / scrollbar_spec`（非法值回退默认、圆角 = 宽度一半、hidden → visible=False）；② 配置链路：`AppConfig` / `ConfigStore` / `JsonConfigStore` / `ConfigService` 新增 `scrollbar_mode`、`scrollbar_width`（旧配置缺省回默认、加载时规范化手改非法值、`save_scrollbar` 按 key 合并保留其它字段）；③ `state` / `SessionViewModel.init` 回填；`SettingsViewModel.set_scrollbar_mode / set_scrollbar_width` 即时落盘并回写状态（重复选择不重复写盘）；④ 视图：`view/dialogs.py` 外观页新增「结果滚动条」显示方式与宽度分段控件；`view/results.py::_result_scrollbar` 由 `scrollbar_spec` 派生 `ListView.scroll`（hidden 传 `None`），并把两项配置纳入整树 `use_memo` 依赖即时生效；`infra/ui_theme.py::style_scrollbars` 在 `ui.apply_theme` 后覆盖浅 / 深两套主题的滚动条配色（滑块 `ON_SURFACE_VARIANT` 0.38 / 0.62 / 0.72、轨道 0.08，保留 cs-ui 的 4px / 圆角 / 边距几何），`bootstrap._apply_theme` 与 `UiTheme.apply` 均调用；⑤ 新增 `tests/test_scrollbar.py`（13 例：换算表与非法回退、配置读写与规范化、设置 VM、视图接线、外观分段控件回调、双主题配色非透明）；验证：全量 `unittest` 189 例通过、`compileall` 通过。
2026-12-30：极致优化第二轮（版本 4.5.6）——极致响应与超低资源占用。根因（逐条有实测）：① 子串命中每个命中都 `bisect_right` 全库偏移表（60 万库 17.9 万命中 129ms）；② 装载索引逐名字 `isascii+lower` 折名 60 万次 ~350ms，且逐条 `rfind` 算分类位图 ~180ms（多数查询用不到分类）；③ 目录表 `_dirs` 存「FRN → (父FRN, 名字字符串)」，15 万目录 31MB + `_build_dirs` 97ms，按路径排序后 `_paths` 备忘录再占 28MB；④ `encode_names` 每对相邻名字调 `common_prefix` 60 万次；⑤ `.csctx` 倒排表 varint 逐项调 `_read_varint`、`ContentIndex._install` 加载即反推百万项 `_doc_terms`；⑥ `from_scan` 去重每个名字组都 `set().clear/add`。改动：① `volume._hits_substring` 用递增槽位窗口提示（`_SLOT_HINT=4`）二分，密集 129 → 92ms；前缀无残留槽位时 `order[lo:hi]` C 层切片 3.1 → 0.05ms；`_in_name_order` 稀疏排序键去方法调用、密集阈值按成本模型调为 1/8；② 新增 `_fold_columns`：整块 `name.lower()` + 只对非 ASCII 名字 casefold 修正（`isascii` 64KB 分块 + 仅非 ASCII 块跑正则；casefold 长度变化才逐条重建），from_payload 823 → 444ms；`_cat` 改懒构建（`_category_column()`，`_append_slot` 同步维护）；③ `_dirs` 改 `FRN → 槽位`（父 FRN/名字直接读槽位列），内存 105 → 84MB、`_build_dirs` 97 → ~20ms；`_dir_path` 改从槽位取名字解码；`_dir_path_ranks` 改 `array('I', map(rank_of.get, parent, repeat(0)))` 并在排完后清空 `_paths`；④ `binfmt.encode_names` 内联公共前缀位运算 + 双长度单字节快路（565 → 463ms）；`from_scan` 去重懒建 set（256 → ~230ms）；⑤ `store._decode_postings` 内联 varint 解码、`save` 增双字节快路（加载 99 → ~50ms、落盘 48 → ~37ms）；`ContentIndex._doc_terms` 懒构建（`_doc_terms_complete` 标志；`_install` 不再反推，`remove` 首次需要时 `_ensure_doc_terms`）；⑥ 新增/更新回归：`test_performance`（子串窗口密集+dead 槽位+跨名边界暴力对照、前缀 fast path、懒分类列、fold 长度变化连字重建）、`test_content`（加载后懒 `_doc_terms` 的 add/remove 一致性）、`test_usn_apply`（`_dirs` 槽位语义）。⑥ `view/results._row_cells` 只给「路径」列留内层 GestureDetector（其余列交行外层统一接），每行 20→16 控件、200 行冷构建 116→~80ms；验证：真机 C: 索引（600,064 条）from_payload 823→444ms、常驻 105→84MB、`windows` 168→122ms、`microsoft dll` 217→167ms；真实 UI 栈（cs-ui 1.2.2 / flet 1.2.2）下全量 `unittest` 175 例通过 + `compileall` 通过 + `tools/bench.py 200000` 可复算。
2026-12-29：性能与资源占用深度优化（版本 4.5.5）——根因：① `csearch.infra` 包导入即拉起 UI / 托盘 / SQLite 全部子模块（无头基准与测试也被迫加载整套 UI 栈）；② `@ui.observable` 赋值不去重，`watch_index` 每 600ms 无条件写 7 个引擎状态字段 + 线程池往返 → 空闲时持续驱动整树重算；③ USN 增量每 400ms 新分配 256KB `DeviceIoControl` 输出缓冲，追赶积压时每拍再开一次卷句柄；④ 内容索引全量对齐吃满 CPU / 磁盘，命中卡片每次搜索 / 翻页 / 换排序都重读 128KB 文档并重编译正则，单篇大文档按 10MB 上限整篇读取分词；⑤ `from_payload` 物化两份百万级 `list[bytes]`、`to_payload` 物化百万个 `bytes` 对象、硬链接分组每次加载都 Counter 百万级数组，加载 / 落盘内存峰值高。改动：① `infra/__init__.py` 改 PEP 562 按需导入，`preload.py` 显式预热实现模块；② `SessionViewModel.apply_engine_status` 逐字段比较后写入，新增 `SearchService.check_status_now()` 纯内存快照轮询；③ `usn._ioctl` 按线程复用输出缓冲，`IndexManager._apply_usn` 在同一个卷句柄上顺带判断 `pending` 是否追平（删去 `_caught_up` 二次开句柄），OSError 时清 `pending` 防热循环；④ 新增 `infra/thread_priority.py`（后台线程 `BELOW_NORMAL`），内容线程每 8ms 让出 2ms、进度按 150ms 节流，`_index_document` 超 `max_file_mb` 跳过（记基线）且上限内只读 `CONTENT_READ_LIMIT`（512KB 按行截断），命中卡片 LRU 缓存（路径+mtime+size+词条）+ `snippets` 正则编译 LRU + `ContentIndex.snapshot_docs()` 批量对齐；⑤ `VolumeIndex.from_payload` 流式解码并接管 payload 列、`_multi_frn` 懒构建、`to_payload` 用 `_OrderedNames` 惰性视图 + 名字区快照、`binfmt` / `store` 用 `memoryview` 零拷贝切分区段；⑥ `viewmodel/search.py` 分片末片不再白等 `CHUNK_RENDER_GAP`；`wheel.py` 缓存 Win32 绑定与 argtypes。新增测试：`test_content` 命中卡片缓存（重复搜索 0 次读盘）、`test_performance` 惰性名字视图与状态去重。验证：`compileall` 通过；`tools/bench.py 200000` 合成索引实测 from_scan 369→~315ms、load 269→~230ms；`tracemalloc` 峰值 load 56.6→17.1MB、save 20.5→14.3MB；无头 + stub UI 跑全量 156 例通过（本机 flet 1.2.0 低于 cs-ui 要求 1.2.1 的 UI 模块导入受限，非本次改动导致）。
2026-12-26：彻底去除 send2trash 依赖，移入回收站改用 Win32 Shell API（版本 4.5.4）。根因：项目只面向 Windows 10/11，send2trash 是为跨平台引入的第三方库，还需惰性导入且报错文案不可控；直接用系统 Shell API 即可完成可撤销删除并保持与资源管理器一致的行为。改动：① 新增 `infra/recycle_bin.py`（仅 ctypes 标准库）：`build_path_block(paths)` 构造 `SHFILEOPSTRUCTW.pFrom` 的 UTF-16 双 NUL 路径块，`DELETE_FLAGS = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_NOERRORUI | FOF_SILENT`（0x0454），`recycle_path(path)` 预检存在性后按 STA 初始化 COM（配对 `CoUninitialize`）调用 `SHFileOperationW(FO_DELETE)`，校验返回码与 `fAnyOperationsAborted`；② `infra/file_ops.py` 的 `delete_to_trash` 删除 send2trash 惰性导入，逐项调用 `recycle_path` 并保留原有「成功路径 / 失败文案」返回语义；③ `pyproject.toml` 删除 `send2trash>=2.1.0`，`preload.py` 文档同步；④ 新增 `tests/test_recycle_bin.py`（flags 常量 / 双 NUL 路径块 / 缺失路径 `FileNotFoundError` / `delete_to_trash` 逐项成功与失败汇总）+ `test_ui_baseline` 的 send2trash 零引用守卫。验证：全量 `unittest` 与 `compileall` 通过；临时探针文件调用 `recycle_path` 实测移入回收站成功（原路径消失，回收站条目已清理）。
2026-12-26：彻底去除 pyperclip 依赖，文本剪贴板改走 cs-ui（flet）的 Clipboard 服务（版本 4.5.3）。根因：pyperclip 是同步 Win32 剪贴板实现，需入线程池且与 UI 栈重复；cs-ui 已导出页面级异步 `ui.Clipboard`，桌面 / Web 通用。改动：① `models/ports.py` 新增异步 `Clipboard` 端口（`set_text(text) -> str | None`，成功返回 None / 失败返回错误文案），`FileOps` 移除 `copy_paths / copy_names`；② `infra/file_ops.py` / `service/files.py` 删除文本复制与 `_copy_to_clipboard`，保留纯文件系统的 `copy_files / cut_files`（CF_HDROP 移动语义不能用 `set_files` 替代）；③ `view/app.py` 新增 `UiClipboard` 适配器并 `ui.use_ref(ui.Clipboard)` 注册到 `Services.clipboard`（必须在组件上下文构造页面级服务）；④ `viewmodel/actions.py` 的 `copy_paths / copy_names` 改为直接 `await Clipboard.set_text`（换行拼接仍在 VM，不再走线程池），未就绪或写入失败给出友好提示；⑤ `app.py` 介绍站去掉 `_copy_text`，用 `ui.Clipboard.set` + `page.run_task` 异步复制；⑥ `pyproject.toml` 删除 `pyperclip>=1.8`，`preload.py` 文档同步。验证：新增 `test_ui_baseline` 的 pyperclip 零引用守卫与 `UiClipboard` 适配器用例、`test_file_actions` 的路径 / 文件名复制成功、失败、未选中文案用例；全量 `unittest` 与 `compileall` 通过。
2026-12-25：适配 cs-ui 1.2.1 / flet 1.2.1 正式版（按项目实际按需优化，不破业务）—— cs-ui 今日提交至 V1.2.1（flet 1.2.1 正式版基线，清理旧版本兼容与冗余设计）：输入类控件边框零散字段已弃用、键盘事件键名改为 `KeyboardKey` 枚举、`SegmentedButton.selected` 固定为 `set[str]`、`Text(spans=...)` 省略号与 `Dropdown` 尾部/弹层宽度修正、新能力（`DataTable` 滚动模式 / 柱顶数值 / `use_page_size` 等）在本项目无对应场景故不引入。改动：① 依赖基线：`pyproject.toml` 的 `cs-ui>=0.2.0` → `cs-ui>=1.2.1,<1.3`（唯一 UI 依赖，自带同系列 flet 1.2.x；退役的 cs-ui 0.2 声明已过期）；② 视图层去弃用字段：`searchbar._dropdown` 去掉 `Dropdown.border_radius`（flet 1.2 标弃用、1.3 删除；已配 `NoInputBorder` 无需圆角，改前 flet `validate` 会报弃用警告），文字样式由裸 `ui.TextStyle(size,color)` 改为 `ui.text_style("small", color=TEXT)` 保留 cs-ui 随包字族；③ 公共面收敛：`view/theme.py` 的令牌与 `current_mode()` 改从 `ui` 顶层导出导入（不再深引 `ui.core.tokens` / `ui.core.theme`），`dialogs._switch_row` 补注释说明为何用 `ui.ft.Switch`（cs-ui 同名 `Switch` 是带标签/说明的表单字段组件，`ui.ft` 是 cs-ui 1.2 的兼容门面）；④ 事件归一：`infra/ui_events.py` 新增纯函数 `normalize_key`，统一承接 flet 1.2 的 `KeyboardKey` 枚举（str 子类，值如 `"Arrow Down"`）与普通字符串键名，`to_key_stroke` 走它，业务键表无需感知枚举；`_picked_value` 保持兼容 `e.data` 列表与 `selected` 集合；⑤ 文档与 AI/开发体验：README 更新 UI 栈版本（cs-ui 1.2.1 / Flet 1.2.1）、补「UI 依赖基线（cs-ui 1.2.1 / flet 1.2.1）」一节、删掉已不存在的 `.cstate` 边车说明、修正防抖数字（150→120ms）；`app.py` 介绍站去掉已移除的 `py-ntfs-quick-index` 表述；新增 `AGENTS.md`（面向 AI 智能体/新人的命令、硬约束、改哪里、改完同步）；⑥ 回归：新增 `tests/test_ui_baseline.py`（12 例：依赖下限与 cs-ui `FLET_MIN` / `FLET_SERIES` 咬合且不直接声明 flet、包版本一致、`KeyboardKey`/字符串键名归一、`_picked_value` 集合语义、搜索栏/设置四页/对话框/结果行 230+ 控件的 flet `validate` 无弃用警告、源码 AST 禁回流弃用输入边框字段/旧 `InputBorder` 成员/直接 `import flet` 与未登记 `ui.ft` 直通）；全量 156 例通过、`compileall` 通过。版本 4.5.2。
2026-12-21：修复 BUG「滚轮不能持续稳定响应、滚动不流畅」——实测 flet 客户端 `scroll_to(offset)` 直接 `jumpTo`、**不做边界夹紧**：越界会先跳到越界像素再由弹性物理缓慢弹回（数百 ms 内连发 on_scroll），且列表换 controls 不会自动回顶/上报视口，追加行后上报的最大范围仍是旧值或 Sliver 估算值。原实现每次滚轮都 `await scroll_to(绝对偏移)` 并阻塞事件桥、用 `on_scroll` 回写同一个累计值、按陈旧 max 夹紧 → 连发时周期性丢步、页边界卡死、越界回弹互相打架；高分辨率滚轮的小数档被四舍五入为 0 又被吞掉。修复：① `models/constants.py` 新增滚动常量（`RESULT_LIST_PAD_Y`、`WHEEL_FRAME_SEC=0.016`、`WHEEL_SETTLE_SEC=0.12`、`SCROLL_PROBE_OFFSET=0.01`），`results.py` 的 ListView padding 改用同一常量；② `SearchViewModel` 本地按「内容总高 + 2×上下内边距 − 视口高」精确算可滚动上限（文件名定高行 / 内容模式复用 `content_item_height` 前缀和；窗口缩放按「页高 − 版面占高」实时折算视口）；③ 新增单飞滚动泵 `_scroll_pump`：16ms 帧节拍把同帧内多次滚轮合并为一次 `scroll_to`，`scroll_results(delta)` 立即返回不阻塞事件桥，键盘行跳转走 `_scroll_jump` 可立即唤醒泵并取消待应用滚轮；滚动期间以目标为基准（晚到的旧 `on_scroll` 不拽回 `wheel_acc`），静止 120ms 后才切回真实位置；④ 新结果集 `_reset_scroll()` 作废旧泵 + `_reset_scroll_top()` 以 0.01px 探测滚动显式置顶并换回 `viewport`；视口未知时泵内自动探测；⑤ 触底自动加载阈值改用精确布局上限；⑥ `infra/wheel.py` 新增 `wheel_pixel_delta(rest, delta)` 累计小数余量，小数档不再丢；⑦ 顺手修 `load_more` 逐片追加把前序片重复加一遍的 BUG（每页多 100 行重复结果，翻页时额外拖慢渲染）。新增 `tests/test_scroll.py`（16 例：小数累计、精确上限/缩放折算、帧合并、旧 on_scroll 不回拽、页边界夹紧与跨页续滚、键盘跳转取消滚轮、视口探测、翻页无重复），全量 144 例通过；真索引 + 真客户端注入 210 档滚轮实测：滚动偏移严格单调/夹紧、160 档连续滚轮合并为 108 次平滑 scroll_to、穿越页边界无卡死无回弹。版本 4.5.1。
2026-12-21：性能强化（4.5.0，索引 / 搜索 / 滚动 / 加载极速响应）+ 全量类型注解。① 索引装载：`VolumeIndex._install_columns` 按列批量构造（`array(map(...))`、`bytes.join`、前缀和偏移、分类位图单独一趟），`from_scan` 名字只编码 / 折叠一次，`from_payload` 校验列长并复用批量入口；`_build_multi_frn` 用 `Counter`，`_build_dirs` 先筛目录槽位。② 查询：`_filter_token` 用折叠名字区区间 `find/startswith` 去拷贝；`_hits_substring` 循环局部化；`_in_name_order` 阈值按库大小比例（密命中 >20% 走打表）；`_ordered_hits` 名称降序直接反序；`_dir_path` 路径压缩缓存每一级。③ 编解码：`codec.common_prefix` 大端 XOR + `bit_length`（60 万对 0.69→0.37s）；`binfmt.encode_names` / `iter_names` 与 `store` 对单字节 varint 走行内快路径（逐字节等价，测试背书）；`store.save` 倒排 fast path；`to_payload` 按列 gather + memoryview 一次拷贝。④ 引擎：单卷查询快速路径；`_fmt_dt` 按日期码 `lru_cache`。⑤ 内容索引：`ContentIndexEngine.search` 缓存未排序命中 + 排序全序（键含内容代次 / 文件名索引代次 / 当日日期），翻页与换排序只做切片；`_reset_indexes` 经 `_mark_dirty` 推代次；`ContentIndex.match` 单组 / 单词快路径；`snippets._with_lines` 线性数行号（旧实现每卡从 0 重数）。⑥ 视图模型：`state.max_ext` 移到非可观测 `Services.max_extent`（滚动帧不再触发全树通知）；滚动连发只起一个 `load_more` 任务；内容模式 `row_offset` 前缀和按引用身份缓存；⑦ 运行历史：`SqliteRunHistory` 整表计数缓存（写入同步维护；5000 行回填 10ms → <0.05ms）。⑧ 全量类型注解：34 处函数补全参数 / 返回值（bootstrap / clipboard_files / tray / win32 / wheel / tokenizer / volume / view 五个组件文件）。⑨ 测试：新增 `tests/test_performance.py`（AST 注解完整性、往返一致、查询分支、密命中打表、分页、`common_prefix` 参考对比、编码往返、行号、运行次数缓存、视图模型缓存 / 滚动不变量）与 `tests/test_content.py::ContentEngineTests.test_search_reuses_cached_hits_and_invalidates` 缓存断言；新增 `tools/bench.py` 可复算基准。实测（本机 C: 604,025 条 `.csidx`）：加载 1.69→0.85s、`encode_names` 0.81→0.39s、`to_payload` 0.43→0.34s、子串 `windows`（179k 命中）202→153ms、多词 `microsoft dll` 326→199ms、同步重查 5000 行 34.6→14.2ms；全量 128 例通过。
2026-12-21：新增「前置路径限定搜索」——搜索框开头写绝对路径 + 空格 + 关键词（如 `C:\Users\Shawn\Desktop\cstos\projects\cs-music-player 上海滩`）只在该目录自身及全部子目录里匹配；只写路径则列出该目录子树全部条目；路径含空格可用双引号包住，正斜杠自动归一为反斜杠，大小写不敏感。实现：① `models/querypath.py`（纯函数 `split_path_prefix` / `normalize_path`：只认盘符开头的绝对路径，未加引号取第一个空白前整段，非路径的引号关键词原样保留精确匹配语义）；② `QuerySpec` 新增 `path` 字段（进 `last_query` 比较与命中缓存键），`MftIndexEngine.build_query` 负责拆出路径与剩余关键词（正则/前缀/精确语法作用于剩余关键词）；③ `VolumeIndex._apply_path_scope`：「路径 + 目录树版本」缓存子树目录 FRN 集合，命中集过滤只需一次 set 成员判定（与排除列表同一套做法），目录/文件两种条目都按 FRN 判定，路径不存在或换卷返回空命中；`filter_slots` 同步生效，内容搜索的命中同样受路径限定；内容范围只写路径时列出该路径子树下全部已索引文档；④ ViewModel 允许「只有路径没有关键词」的查询，`state.path_filter` 同步给界面反馈：状态栏左侧显示「限定路径 <末级目录>」、结果空态区分「该路径下没有匹配…」并提示核对路径/引号；⑤ 测试 `tests/test_path_query.py` + `tests/test_content.py::test_path_scope`（解析 / 路径过滤 / 缓存失效 / 仅路径列表 / 内容范围）。
2026-12-21：修复 BUG「新建/移动后的文件搜不到，或结果路径异常（打开文件夹失败 WinError 2，中间少文件夹层级）」。根因：`IndexManager._apply_records` 在整批 USN 记录前先按 FRN 全局挑最长的新名字（`best_name`，本意是去掉 8.3 短名/长名重复记录）；当同一批里「先用长名字创建、随后又改名成较短名字」（临时文件名 → 正式名、新建文件夹 → 改名/移动）时，CREATE 的长名字被选中，RENAME_NEW 的短名字被跳过，而随后的 RENAME_OLD 又把刚插入的长名字删掉 → 文件/目录彻底从索引消失；目录丢失后其子项仍在索引里但 `_dirs` 找不到父 FRN，路径拼到一半就断（显示缺失层级、打开文件夹 WinError 2）。修复：① `_apply_records` 改为严格按日志顺序应用，仅对「同 frn、同父目录、中间无 OLD/DELETE」的连续 CREATE/RENAME_NEW 视为同一次命名操作的长短名去重（保留更长者；短名先到则替换成长名），遇到 OLD/DELETE 立即重置，不再跨步骤丢最终名字；② `VolumeIndex._drop_slot` 删除目录槽位时只在 `_dirs[frn]` 仍指向该槽位（同父同名）才删映射，避免旧槽位误删新名字的目录映射；③ 索引格式 `VERSION` 2→3：旧索引已累积的缺目录/缺条目无法从日志恢复（游标已越过），版本不符自动走 `$MFT` 全量重建；④ 新增 `tests/test_usn_apply.py`（覆盖同批长名创建后改短名、目录移动+子项路径、8.3 长短名去重两个顺序、连续改名链、创建即删除、旧槽位不误删新目录映射）。版本 4.3.3。
2026-12-20：对搜索结果文件的右键菜单新增「复制（Ctrl+C）/ 剪切（Ctrl+X）/ 重命名（F2）/ 属性」，并适配相应能力——① 剪贴板：新增 `infra/clipboard_files.py`（纯 ctypes）：`build_dropfiles / build_drop_effect / set_file_clipboard` 写 `CF_HDROP`（DROPFILES 头 + 双 NUL 结尾的 UTF-16LE 路径表）与 `Preferred DropEffect`（复制=1 / 剪切=移动=2），资源管理器可 Ctrl+V 粘贴副本 / 移动原文件；剪贴板所有者优先用主窗口，否则建隐藏窗口（OpenClipboard(NULL)+EmptyClipboard 会让 SetClipboardData 失败）；② 重命名：`models/filename.py`（`invalid_name_reason` / `ext_of` 纯函数：非法字符、控制字符、结尾空格/点、保留设备名、255 长），`SystemFileOps.rename`（仅大小写变化不被 `exists()` 误拦；FileNotFound/Exists/Permission 映射友好提示），`DialogKind.RENAME` + `view/dialogs.py::_rename_shell` + `state.rename_path/rename_text`；`ActionsViewModel.confirm_rename / _do_rename / _apply_renamed` 成功后只换目标行的对象（其余行复用，行控件零重建）、同步 `expanded_matches` 的路径、`RunHistory.rename_path` 迁移次数；失败保留对话框；名称未改直接关闭；③ 属性：`SystemFileOps.show_properties` 用 `SHELLEXECUTEINFOW` + `SEE_MASK_INVOKEIDLIST` + `properties`，以主窗口为父窗，工作线程先 `CoInitializeEx(STA)`；④ 菜单：`view/menu.py` 结果行菜单重排为 11 项 / 4 组（打开组…；复制/剪切/复制完整路径/复制文件名；重命名/设置运行次数…/属性；删除到回收站），`MENU_ROW_ITEM_COUNT=11 / SEPARATOR_COUNT=3`，`F2` 加入键帽提示；⑤ 快捷键：`keyboard.py` 新增 Ctrl+C / Ctrl+X（仅列表焦点、无对话框）与 F2（改 `selection.lead_index()` 焦点行），并按焦点层修正：**模态对话框打开期间页面快捷键全部让位**（Esc 统一关对话框），关闭后的 0.25s 冷却（`Services.dialog_closed_at`，`dialogs()` 在状态转 None 时打点）吞掉同一次 Enter 的页面事件——修「在重命名框按 Enter 确认后又把选中文件打开」的按键穿透；⑥ `ActionsViewModel.copy_files / cut_files / show_properties`、`FileService / FileOps` 端口与 `SystemFileOps` 对应实现；⑦ 顺手修时间问题：sqlmodel 0.0.51 拒绝无时区 datetime → `increment / set_count` 静默失败（runs.db 一直 0 行），改用 `datetime.now(UTC)`，`rename_path` 用 SQLAlchemy Core 语句搬迁（`last_run` 原样搬，不经 datetime 绑定）；⑧ 新增 `tests/test_file_actions.py`（33 例：命名规则 / 剪贴板负载 / 真实 FS 重命名 / ViewModel 成功+失败+校验 / 历史迁移 / 快捷键与模态拦截 / lead_index），全量 82 例通过。实测（真客户端 + 临时离线索引）：菜单 11 项渲染正常；右键「属性」弹出系统属性对话框；右键复制/剪切与状态栏 toast 正确，回读剪贴板 `CF_HDROP` 路径与 effect（1/2）正确；右键「重命名」→ 对话框预填 → 确定后目录立刻改名、结果行即时刷新、toast「已重命名为…」；Esc 关对话框正常。版本 4.3.2。
2026-12-20：优化「提权重启后任务栏常驻一个 python.exe 控制台窗口」——根因：`relaunch_elevated` 用 `ShellExecuteW(..., "runas", ...)` 拉起的是控制台子系统解释器 `python.exe`，Windows 会给子进程新建专属 conhost 窗口并常驻任务栏（界面已有一个窗口，黑框多余；被误关还会直接硬杀进程绕过退出落盘）。改动：① `infra/file_ops.py` 新增纯函数 `elevated_launch` + `_sibling_pythonw`：开发态优先用同目录 `pythonw.exe`（GUI 子系统、不分配控制台），缺失才退 `python.exe`，打包态重启自身 exe，参数/工作目录计算收拢到一处；② 新增 `csearch/_console.py`（仅标准库）：`hide_owned_console()` 用 `GetConsoleWindow` + `GetConsoleProcessList == 1` 只在控制台**仅附着本进程**时 `ShowWindow(SW_HIDE)`，`main.py` 在导入重模块前、`bootstrap.run()` 对其他入口兜底调用 —— 终端里共享的控制台绝不碰；③ `state.elevating` 同一进程只提权一次（防连点与启动自动提权撞车拉起多份 UAC / 多实例）；④ `WindowViewModel.quit` 的 `window.destroy()` 加 3s 超时（索引已落盘，超时直接退出），防止客户端无响应时旧 python.exe 永远驻留。⑤ 新增 `tests/test_elevated_relaunch.py`（6 例纯函数决策表 + 2 例真实子进程：新控制台被藏、共享控制台不动）。实测：`pythonw.exe main.py --elevated` 能正常拉起 flet 窗口、无控制台；退回 `python.exe --elevated`（`CREATE_NEW_CONSOLE` 模拟 ShellExecute）控制台窗口 `visible=False` 且界面窗口正常。版本 4.3.1。
2026-12-18：内容搜索结果改成「两行式」：第一行文件（名称|路径|大小|修改时间|相关度，去掉了老「摘要」列），第二行是文件内命中的卡片网格 —— 正文每命中一处一张卡片（`L行号` + 前后文，命中词主色加粗，悬停看整段），定宽 300/高 30，按窗口宽自动排 3~4 列；折叠时每篇先给 6 张 + 「展开全部 N 处 / 收起」胶囊。① 新 `infra/content/snippets.py`：`find_matches(text, terms)` 查询期现切（索引不存位置）——正则一次扫出全部出现，bigram 相邻命中并成一处（同处不重复收同一词条；「内容搜索」1 张卡而不是 2 张），ASCII 词要词边界，空白折叠成一行，每篇最多 200 张；engine 里 `_snippet` → `_matches` 返回 `MatchCard` 元组。② 模型：`entities.MatchCard(line,before,hit,after)`、`ResultItem.matches`（替掉 `snippet`）、`constants` 卡片布局常量 + 纯函数 `content_card_columns / content_cards_visible / content_toggle_label / content_item_height`（高度可复算：视图与滚动偏移同一套）。③ viewmodel：`state.card_columns`（adapt 按窗口宽更新，session.init 初始化）、`state.expanded_matches`（完整路径集合）、`SearchViewModel.toggle_matches / row_offset`（内容模式按卡片网格高度累加，替换 row*ROW_HEIGHT）；`_row_key` 换成 matches。④ 视图：`results._build_content_row / _match_cards / _match_card / _match_toggle`（卡片不挂手势，走外层行手势；行号与片段合成一个 Text 的 spans）；ListView 内容模式不传 item_extent（行高可变，交给客户端按实际排版）；主题加 CARD_* 四个色。⑤ 实测（真索引 + 真客户端冒烟）：内容模式搜「测试」→ 未命名.md 一行 + 卡片 6 张（折叠）+「展开全部 64 处」，点胶囊后展开 64 张（TOGGLE 日志确认）；200 行×7 卡构建 260ms（基线 89ms），缓存/点选/展开单行 1~2ms。测试 41 例通过（新增 snippets / 布局 / toggle / row_offset）。版本 4.3.0。
2026-12-18：修复 BUG「已配置的内容搜索文件夹（C:\Users\Shawn\Desktop\cstos\projects\docs）里 .md 文档内容搜不到」。根因：配置目录按 `os.environ.get("APPDATA", Path.home())` 取 —— Git Bash / 部分终端 / 代理进程不传 `APPDATA`，兜底直接落到 `C:\Users\<name>\CSearch\config.json`（另一份空配置）：content_folders / 书签 / 窗口几何全丢，内容模式显示「还没有设置内容搜索文件夹」（索引却正常，因为 default_index_dir 用的是 LOCALAPPDATA，兜底路径恰好是对的）。修：`constants.local_appdata_dir() / roaming_appdata_dir()` 统一解析（缺环境变量时按 `%USERPROFILE%\AppData\Local|Roaming` 兜底，不再退回主目录），`json_store._DIR` 与 `run_history._DIR` 改用它，`default_index_dir` 也走同一 helper。附带：内容引导卡片里动作行居中（「去设置」按钮原来靠左）。新增 `tests/test_app_paths.py`（5 例）。实测（无 APPDATA 的 Git Bash 环境）：内容模式搜「测试」→ 命中 未命名.md（摘要 + 1 词·15 次），状态栏「共 1 条结果」。
2026-12-18：修复 BUG「提权刷新功能失效」——①根因：非管理员时索引只读（USN 游标停在落盘时刻），过一阵提权重启后游标已落后到日志被覆盖，`read_journal` 抛 `UsnError`；`_refresh_loop` 把它当成「日志失效→readonly」，于是提权后的新进程**仍然只读**（界面照样显示「只读 · 提权刷新」），怎么点都回不去（实测：提权子进程 TokenElevation=True、状态栏仍「只读 · 提权刷新」、USN 增量不跑）。改为 `IndexManager._recover_usn`：`UsnError` → 查日志（日志被删则 `create_journal` 重建空日志）→ 用 `$MFT` 全量重建该卷（界面显示进度：USN 游标已失效，正在重建…）→ 游标与 journal_id 取当下值，增量恢复；连卷句柄都拿不到才是真只读。②`SessionViewModel.init` 里的「启动自动提权」拿的是引擎刚构造时的状态快照（索引还在后台加载、`ready` 几乎必为 False）→ 永远不触发；改到 `watch_index` 轮询里首次见到「就绪 + 只读」时评估（`_maybe_auto_elevate`，仍只评估一次，`ELEVATED_ENV` 防 UAC 循环）。③`IndexManager.stop()` 只回写非只读卷（只读卷内存=磁盘，回写会与同时起步的提权子进程抢同一索引文件）。④新增 `tests/test_usn_recovery.py`（4 例：游标失效→重建不退回只读、日志被删→重建日志再重建、卷不可读→真只读、增量循环接线）。
2026-12-18：新增「内容搜索」（文本文档内容索引，文档 ID 复用 FRN）——①设置新增「内容搜索」页：内容文件夹列表（添加/移除，`content_folders`）、单文件上限（`content_max_file_mb`，默认 10MB）、自动保存间隔（`content_flush_seconds`，默认 60s，0 = 退出时写入）、索引统计与「重建索引」；②搜索栏新增「内容」胶囊（文件名 ⇄ 文档内容），内容模式结果列 = 名称/路径/摘要/大小/修改时间/相关度，默认按相关度降序（空格 = AND、OR/| = OR），分类/时间/大小/排除文件夹照常生效；不配文件夹→引导去设置，对齐中→进度卡片；③`infra/content/`：textio（UTF-8/GBK/UTF-16 识别 + 二进制防护 + 大文件按行截断）→ tokenizer（停用词，中文 bigram，jieba 可选）→ index（单卷倒排，FRN 为文档 ID）→ store（`.csctx`：前置编码词表 + varint 倒排 + 文档基线表）→ selector（文档筛选层：内容文件夹子树 + 文本白名单 → 候选 FRN）→ watcher（复用 USN 变更 → 防抖汇流）→ engine（启动对齐 / 增量 / 落盘 / 跨卷搜索 + 摘要）；④FRN 内核扩展：`VolumeIndex.lookup_slot / entry / subtree_dirs / list_text_files / filter_slots`、`IndexManager._notify` 变更监听（目录事件→整卷复核）；⑤修 `VolumeIndex.needs_compaction` 改用 `_dead_count`（原用「总槽位 - 可见条目」，落盘后仍为真→每拍重写索引）。
2026-12-17：完善设置面板 + 新增「排除列表」——①设置改为左右两列（左大项：常规 / 外观 / 搜索；右子项），原「全局热键」对话框并入常规页（热键输入框 + 应用），新增「实时搜索」开关（默认开；关闭后输入不自动搜，按 Enter / 点刷新才搜）；②搜索支持排除文件夹：设置里「添加文件夹 / 移除」，存 `config.json` 的 `exclude_folders`（规范化 + 去重），查询期由内核按「排除目录 FRN → 子树」过滤（`_excluded_dirs` O(1) 成员判定；排除配置或目录树变化才重算，文件写盘不重算）。
2026-12-16：修复「新创建的文件无法搜索到」——①非管理员=只读模式时索引完全不跟随变更（新建文件永不出现），改为启动时自动提权重启一次 + 状态栏「只读·提权刷新」入口 + 一次性提示；②USN 节拍 800→400ms、单拍追赶预算与批量加大、启动不再阻塞追平（先发布 ready 再连续追赶）。实测常驻时新建文件 66~117ms 可见。
2026-12-16：修复「部分文件搜不到」——NTFS 一条记录多个 `$FILE_NAME`（硬链接）时只入库了优先命名空间的那一个（如 `System32\CodeIntegrity\driversipolicy.p7b`）；改为「一条 `$FILE_NAME` 一条条目」+ 扩展记录归并基记录 + 删掉会被增量推前的 `.cstate` 游标边车。索引格式升 v2，升级后首次启动自动重建。
2026-10-31：基于 Everything 索引加速的文件与应用搜索（2026-12-14 换掉 EveryTools → pnqi，同日再换为自研 MFT + FRN 树内核）

- 应用场景：Windows+NTFS格式分区
- 
2026-12-14之前：基于 Everything的SDK 索引加速的文件与应用搜索
- 需要本地安装everything，速度、使用良好
（2026-12-14 换掉 EveryTools → pnqi，同日再换为自研 MFT + FRN 树内核）
2026-12-14：换掉 EveryTools → py-ntfs-quick-index：MFT 全量扫描 + USN 增量更新 + SQLite 持久化索引
- 读取 NTFS 文件系统的 MFT 主文件表做全量索引，通过 USN 变更日志做增量更新，BUT，索引文件很大，且在C盘与D盘的根目录
2026-12-14：从零自研（AI研）核心实现：可以基于 Windows 原生 API 从零实现，核心分为 4 个模块：卷操作、MFT 解析、USN 增量监听、内存索引
- FRN 树形二进制自研索引：完全复刻 Everything 底层逻辑：利用 NTFS 原生的 FRN（文件引用号，64 位卷内唯一 ID） 构建目录树，不存储完整路径字符串，仅保存「FRN + 父 FRN + 文件名 + 基础属性」。搜索时先匹配文件名，再通过父 FRN 递归向上拼接完整路径。
- 豆包说该方案：
  - 优点：体积极致、加载速度快、无第三方依赖、搜索延迟最低
  - 缺点：需自行实现路径拼接、持久化、增量更新逻辑，开发量相对较大
  - 笑死，deepseek主开发，根本没有缺点。
- 2026-12-18：添加文本内容搜索：纯 Python 自研精简倒排索引 + 目录级增量监听

整体流程：提出问题，让AI给出合适的解决方案，选一个最合适的，再让AI输出vibe coding的提示词，微调下再扔给deepseek

搜索网页：快捷键盘：Alt+Enter
输入前缀 b + 内容搜索并浏览器书签。
快捷键操作：全程快捷键操作，无需触碰鼠标
多语言支持：简体中文、英文、繁体中文
轻量开源：完全免费，无广告、资源占用少


- [ ] 2026-10-26：修复BUG：双击文件/文件夹打开时，次数并未加一
- [x] 2026-09-27：修复BUG：避免仅按下Alt键时会异常激活界面（根因：`_to_pynput` 丢弃空段 + 缺校验，使 `alt` / `alt+` / `ctrl+alt` 被注册成「单键热键」；且 pynput `HotKey` 状态集合只增不减，一次释放丢失就会让后续单按 Alt 补齐组合。修复：注册入口拒绝纯修饰键/残缺组合，触发瞬间按 `GetAsyncKeyState` 复核组合键真实按下，配置非法值回退默认）
- [x] 2026-09-26：修复BUG：更新输入框内容但没有匹配内容时，搜索结果不进行更新（需要更新为无搜索结果状态）
- [x] 2026-09-17：修复BUG：搜索框用中文输入法输入时被实时搜索结果更新打断（受控 `TextField` 每次重绘都把滞后的 `state.query` 回写客户端、清空 IME composing region → 改为 `use_memo` 长期持有控件、打字期间属性零下发，程序化写入走 `set_query`）
- [x] 2026-09-17：修复BUG：关闭键无法关闭程序（`page.on_window_event` 在 flet 1.0 无此字段→改为 `page.window.on_event`；托盘不可用时点 X 降级为真退出）
- [x] 2026-09-02：快捷键激活界面时，自动选中输入框中的内容
- [x] 2026-09-08：修复BUG，避免劫持滚轮（存在程序不在前端时占用滚轮的问题）
- [x] 2026-08-30：优化：取消删除确认与永久删除，删除默认移入回收站无需确认，删除后刷新结果并选中下一项
- [ ] 2026-08-30：优化：Delete键删除时也需要刷新结果可并选中下一项
- [x] 2026-08-30：修复BUG：删除到回收站无效（需点击有效，且选中行后Delete键也可直接删除到回收站）
- [x] 2026-08-26：修复BUG：搜索到的结果无法上下滚动
- [x] 2026-08-26：输入搜索内容，直接按回车时，选中运行次数最大的搜索结果（若搜索结果中没有已运行过的结果，选中第一个），再次按回车时，打开选中的搜索结果
- [x] 2026-08-26：热键alt+space激活窗口（不是在显示与隐藏间切换，而是每次都确保激活到窗口置顶）
- [x] 2026-08-25：去除左侧列，整体采用一列布局，将分类、修改时间、文件大小置于搜索框右侧，搜索框无内容时不显示搜索结果，下方结果处显示书签。合理化整体布局，要求遵循桌面端软件交互直觉，符合用户体验，界面美观、科学、清晰，操作自然丝滑
- [x] 2026-08-25：修复BUG，搜索结果的表头：路径与结果的对应内容在左右位置上存在偏差。需要名称与路径左对齐，大小右对齐，修改时间居中对齐。表头存在拖拽区域调整左侧列的宽度
- [x] 2026-08-25：提高拖拽表头区域调整左侧列宽度的灵敏度，优化拖拽的响应性能，保持整体操作自然丝滑。
- [x] 2026-08-25：基于sqlmodel+sqlite，增加搜索结果的运行历史/次数，增加搜索结果列：运行次数，对搜索结果行，可右键设置运行次数
- [x] 2026-08-25：参考everything的功能，双击搜索结果行的路径列区域时，打开对应文件夹
