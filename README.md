# CSearch — 基于 NTFS 索引的极速文件搜索

在 Windows 10/11 上提供本地文件搜索体验：毫秒级回显、实时索引同步、系统托盘常驻、全局热键唤起。
**完全基于 py-ntfs-quick-index（MFT + USN）+ Python 3.12 + cs-ui 0.2（自有 UI 组件库，底层 Flet 1.1.2），
不依赖 Everything。**

## 快速开始

```powershell
cd D:\cstos\projects\cs-search
python -m pip install -e .   # 开发模式安装（首次 / 依赖变更后执行一次）
csearch                      # 控制台入口；等价于 python main.py
```

`pip install -e .` 以 src 布局注册 `[project.scripts] csearch` 入口；装完后从任意目录
都能 `import csearch`，源码改动即时生效，无需重复安装。未安装的机器仍可直接
`python main.py`（入口内置 src 路径引导）。

索引内核是 [py-ntfs-quick-index](https://github.com/GGN-2015/py-ntfs-quick-index)：在卷根
`<盘>:\pnqi.index.sqlite` 用 NTFS MFT 建立源索引、USN Journal 做增量；本应用再把它镜像成
`%LOCALAPPDATA%/CSearch/index/search_index.sqlite`（FTS5 trigram + 名称序 rank），查询只读这个库。

首次建源索引需要**管理员权限**（读取卷句柄 / MFT / USN）：非管理员启动时界面会给出
「以管理员身份重启」引导；源索引已存在时，普通权限也能极速搜索并跟随外部增量。

## 界面布局（单列）

```
┌──────────────────────────────────────────────────────────────┐
│ [搜索框.. .] [正则] [全部▾] [任意时间▾] [任意大小▾] [☆][⟳][⚙] │
├──────────────────────────────────────────────────────────────┤
│ 搜索框无内容 → 书签卡片区（点击一键应用，卡片可重命名/删除）      │
│ 输入关键词   → 结果列表（名称|路径|大小|修改时间，右键菜单操作）   │
├──────────────────────────────────────────────────────────────┤
│ 状态栏：结果数 / 耗时 · 引擎状态 / 版本号            [☀/🌙]     │
└──────────────────────────────────────────────────────────────┘
```

- 搜索行：搜索框 + 分类/修改时间/文件大小三联动筛选（与关键词叠加生效）+ 保存书签/刷新/热键设置。
- 搜索框无内容时**不显示搜索结果**，结果区展示书签面板；输入即搜（防抖 150ms）。
- 书签卡片显示名称与条件摘要，点击应用、菜单重命名/删除。
- 状态栏最右为明暗主题切换（点击在浅色/深色间切换并持久化，默认跟随系统）。

### 视觉体系（cs-ui 设计系统）

界面不写裸色值，全部走 `src/csearch/view/theme.py` 的三层令牌：

1. **结构色**引自 M3 角色（`SURFACE_CONTAINER_LOWEST` / `SURFACE_CONTAINER_LOW` /
   `OUTLINE_VARIANT` / `ON_SURFACE` …），明暗切换零成本；
2. **语义色**（success / warning / danger）是**函数**，按当前明暗实时取值，
   保证深色下对比度仍达标；
3. **尺寸**取自 `SPACE` / `RADIUS` / `FONT_SIZE` / `FONT_WEIGHT`，间距字号不出现裸数字。

主题由 `cs-ui` 的主题运行时驱动（`ui.theme_state()` + `ui.apply_theme(page, state)`），
强调色为蓝（`ui.PRIMARY_SEEDS["blue"]`）；对话框/菜单用 `ui.AlertDialog` 与
M3 浮层阴影，通知用 cs-ui 的 `ui.Message`（顶部居中浮动，不遮挡状态栏；系统级通报才用 `ui.Notification`）。

## 功能

1. 极速搜索：输入防抖 120ms；关键词按空格拆分（AND），在**文件名与目录路径**里做子串匹配，
   支持正则开关；结果懒加载（首批 200 条，滚动触底增量加载），表头点击切换四列排序。
   进程内实测（280 万条目合成索引、命中 34.7 万）：

   | 场景 | 耗时 |
   | --- | --- |
   | 输入即回显（名称序首屏 200 条） | **1.0~1.3 ms** |
   | 名称序第 5 页 / 分类过滤后首屏 | 1.2~1.3 ms |
   | 排序改「大小 / 时间」（首次） | 约 90 ms（一次性物化命中集） |
   | 同上，切列 / 翻页（复用命中集） | **1.4 ms** |
   | 排序改「路径」（复用命中集） | 约 20 ms |
   | 正则（5 000 命中，上限内全量过滤） | 约 13 ms |

   名称序之所以是 1ms：docid 直接编码名称序 rank，`ORDER BY rowid` 等于按名称排序，SQLite 可以
   流式取前 N 条、命中即停。其它列排序则先取命中集（临时表）再从排序索引顺序扫、命中即停，
   第二次起同一条件直接复用（换列、翻页都不再重建）；命中过稀时自动退回「只排命中集」。
   2 个字符（含 2 个汉字）没有 trigram 索引项：常见短词约 1ms，极冷门的 2 字符会退化成全表扫描（约 0.3s）。
2. 实时索引同步：pnqi 的 USN 增量每 0.8s 回放一次并同步进检索库（generation +1），界面只在
   代次变化时重查已加载区间并原地打补丁——不塌回一页、不跳回顶部、不受影响的行逐像素不变，
   选中按完整路径迁移，滚动位置保持不动。
3. 文件操作：右键菜单 + 快捷键，多选批量（打开 / 定位 / 复制路径 / 复制文件名 /
   删除），删除默认移入回收站（无需确认，可恢复）。
4. 多维过滤：分类（全部/文件夹/文档/图片/视频/音频/压缩包/可执行文件）、修改时间范围、大小区间。
5. 书签：保存"关键词+过滤器"组合，卡片式展示，一键应用，重命名/删除，JSON 持久化。
6. 全局热键 + 系统托盘：默认 `Alt+Space`（可自定义），关闭窗口最小化托盘
   （pystray 托盘 + pynput 热键，守护子线程运行，跨平台；托盘左键单击切换窗口、
   右键菜单 显示/隐藏/退出）。
7. 键盘导航：`↓` 搜索框→列表，`↑/↓` 移动选中，`Enter` 打开，`Delete` 删除到回收站（无需确认），
   `Esc` 清空，`F5` 刷新，`Ctrl+D` 复制路径，`Ctrl+E` 定位，`Ctrl+A` 全选。
8. 窗口状态记忆：自动保存/恢复尺寸位置。

## 架构（MVVM + 五层依赖倒置）

严格单向依赖，高层依赖抽象接口，禁止跨层与反向依赖：

```
View ──▶ ViewModel ──▶ Service ──▶ Infra
  └──────────┴───────────┴──────────┘
              Models（五层均可依赖）
```

```
main.py                  极简入口（src 路径引导 + 委托 bootstrap.run）
app.py                   独立介绍站点（ui 组件库，flet run app.py）
src/                     src 布局：源码包根目录，安装与打包的单一来源
└── csearch/
    ├── bootstrap.py     组合根：装配 infra → service → viewmodel，接页面与全局事件
    ├── preload.py       启动预热（重依赖导入与客户端拉起并行）
    ├── _paths.py        项目 assets 目录定位（src / 打包摊平结构通用）
    ├── models/          模型层：数据结构 / 枚举 / 常量 / 抽象接口，无业务逻辑
    │   ├── constants.py 常量与界面调参（单一事实来源）
    │   ├── enums.py     Focus / DialogKind / MenuKind / WindowEventKind / BridgeEventType
    │   ├── entities.py  ResultItem / SearchOutcome / Bookmark / EngineStatus / 配置 / 事件
    │   ├── errors.py    领域错误（EngineUnavailable / SearchTimeout）
    │   └── ports.py     全部抽象接口（Protocol）：九大基础设施端口 + 视图/工厂端口
    ├── infra/           基础设施层：底层技术实现，不含业务逻辑
    │   ├── ntfs_engine.py       索引引擎门面（构建/增量/状态，SearchEngine 端口实现）
    │   ├── ntfs_source.py       pnqi 源索引（卷发现 / MFT 构建 / USN 增量 / usn 索引）
    │   ├── search_store.py      FTS5 检索库（名称序 rank / 增量同步 / 查询与分页）
    │   ├── file_ops.py           系统文件操作（打开 / 定位 / 复制 / 回收站 / 管理员重启）
    │   ├── json_store.py         配置与书签 JSON（容错读取 + 原子写入）
    │   ├── run_history.py        运行历史（SQLModel / SQLite，惰性导入）
    │   ├── win32.py              Win32 能力（修饰键 / 光标 / 多屏几何 / 窗口置前）
    │   ├── wheel.py              WH_MOUSE_LL 滚轮桥（部分客户端滚轮失效兜底）
    │   ├── tray.py               托盘（pystray）+ 全局热键（pynput），守护线程
    │   ├── event_bus.py          跨线程事件桥（后台线程 → asyncio 主循环）
    │   ├── ui_window.py          ui Page.window → Window 端口适配
    │   ├── ui_events.py          ui 事件 → KeyStroke / WindowEventData 归一化
    │   ├── notifier.py           ui.Message → Notifier 端口适配
    │   └── background_factory.py 托盘 / 滚轮桥工厂（service 不感知具体类型）
    ├── service/         服务层：编排核心业务流程，只依赖抽象接口
    │   ├── search.py    查询构建 → 分页检索 → 运行次数回填（一次线程往返）
    │   ├── files.py     文件动作（全部入线程池）
    │   ├── history.py   运行历史（同步仓储 → 异步 API）
    │   ├── bookmarks.py 书签业务规则（默认命名 / ID 生成 / 增删改）
    │   ├── config.py    配置业务规则（非法热键回退默认）
    │   └── session.py   启动装配（后台服务 / 引擎探测 / 托盘 / 热键）与退出
    ├── viewmodel/       视图模型层：持有 UI 状态、中转业务调用与状态回调
    │   ├── state.py     AppState（@ui.observable 单一状态源）
    │   ├── container.py Services（viewmodel 可见的全部能力，只含端口与 service）
    │   ├── context.py   AppContext（state + 全部 VM，view 的唯一入口）
    │   ├── search.py    防抖 / 分页 / 增量加载 / 静默刷新 / 排序过滤正则 / 滚动
    │   ├── selection.py 选中 / 双击分发 / 键盘移动 / 焦点域
    │   ├── actions.py   文件动作、运行次数、索引补救（提权 / 重试）
    │   ├── bookmarks.py 书签保存 / 应用 / 重命名 / 删除
    │   ├── columns.py   列宽拖拽（双通道）与缩放自适应
    │   ├── settings.py  全局热键 / 自定义大小
    │   ├── menu.py      右键菜单状态与坐标夹紧
    │   ├── window.py    托盘显隐 / 唤回抢焦 / 几何记忆 / 窗口事件 / 退出
    │   ├── keyboard.py  页面级快捷键路由
    │   └── session.py   初始化编排 + 事件桥消费循环
    └── view/            视图层：纯 ui 组件，UI = f(状态)，无业务逻辑
        ├── theme.py     设计令牌（颜色/间距/边框/对齐，单一来源）
        ├── icons.py     文件类型 → 图标/颜色
        ├── events.py    事件坐标读取（交给 VM 的纯数据）
        ├── scroller.py  ListView → ScrollTarget 端口适配
        └── app / searchbar / results / bookmarks / statusbar / dialogs / menu
```

src 布局约定：包发现由 `pyproject.toml` 的 `[tool.setuptools.packages.find] where = ["src"]` 负责；
`main.py` 内置极简 `sys.path` 引导，`python main.py` 无需先安装即可运行，也兼容
`pip install -e .` 与打包流程。`assets/` 仍在项目根，经 `csearch._paths` 定位，
与包所在层级解耦。

分层落点：

| 层 | 允许依赖 | 禁止 |
| --- | --- | --- |
| models | 无（仅标准库） | 任何其它层 |
| infra | models | service / viewmodel / view |
| service | models（抽象接口） | infra 具体实现 / viewmodel / view |
| viewmodel | models、service | infra 具体实现 / view 控件 |
| view | models、viewmodel | service / infra |

设计要点：

- **依赖倒置**：service / viewmodel / view 只 import `models.ports` 里的 Protocol；
  具体实现在组合根 `bootstrap._build_services()` 里构造并注入，换实现不改调用方。
- **声明式范式**：`UI = f(state)`，组件仅用 `use_state/use_effect/use_memo/use_ref/use_dialog`，
  状态变更自动驱动重绘，无命令式控件操作。
- **VM 不碰控件**：滚动经 `ScrollTarget`、提示经 `Notifier`、窗口经 `Window`、
  屏幕能力经 `Screen` 端口下发；按键/窗口事件在 infra 归一化为
  `KeyStroke` / `WindowEventData` 后再进 VM。
- **异步铁律**：所有 SDK/系统同步调用在 service 层经 `asyncio.to_thread` 入线程池，
  事件循环零阻塞。
- **Python 3.12 原生语法**：`match-case`（键盘 / 窗口 / 桥事件 / 尺寸区间分发）、
  `int | None` 联合类型、`type` 别名、`StrEnum`、`Protocol`，无任何低版本兼容逻辑。
- **启动并行**：`preload` 在模块导入期把 pnqi / 各层门面的导入丢给守护线程，
  与「拉起桌面客户端」并行，省下开窗时间。
- **索引两段式**：pnqi 的 MFT/USN 源索引（需要管理员）→ 本应用的 FTS5 检索库（不需要管理员）。
  检索库的 docid 直接编码名称序 rank（间隔 65536），`ORDER BY rowid` 即按名称排序，
  2.8M 条目首屏约 1ms；大小/时间/路径各有一条排序索引，配合「命中集临时表 + 索引顺序扫描」
  把按列排序从「物化全部命中再排序」（175ms）降到 1~20ms；细节见 `infra/search_store.py` 顶部。
- 其余性能要点（分页查询、结果分片落地、行控件缓存、双通道列宽拖拽、
  generation 增量同步）均在各模块 docstring 中标注「改前先读」。


## 数据与启动

- 配置/书签：`%APPDATA%/CSearch/config.json` + `bookmarks.json`
- 启动即搜索：设置环境变量 `CSEARCH_QUERY=关键词`（如 `readme`）可在启动时自动执行该搜索；
  默认未设置时启动显示书签面板。
- 列宽调整：结果表头列间有分隔条（悬停高亮、光标变为双向箭头），按住并左右拖动即可调整
  各列宽度，窗口缩放时弹性列自动适配；拖拽中表头实时跟手、行按节流重排，保证流畅。
- 运行次数：结果列表含"次数"列，记录每个文件的打开/运行历史（SQLModel + SQLite，
  `%APPDATA%/CSearch/runs.db`）；打开文件自动 +1，右键菜单"设置运行次数"可手动调整；
  该列为本地数据，不参与索引排序。
- 索引数据：源索引在各卷根 `pnqi.index.sqlite`（pnqi 所有，可被其 CLI/GUI 复用）；
  检索库在 `%LOCALAPPDATA%/CSearch/index/search_index.sqlite`，删除后下次启动自动重建。
  检索库带 schema 版本（当前 2）：版本不符时自动重建一次（280 万条目约 65s），之后启动只做增量。
- 退出：托盘菜单"退出程序"；关闭窗口仅最小化托盘

## 已知限制

- **建源索引需要管理员权限**（MFT / USN 要卷句柄）；检索库与查询不需要。非管理员且没有可用
  源索引时，界面引导「以管理员身份重启」。
- 仅索引**固定 NTFS 卷**（跳过 U 盘 / 网络盘 / 光驱）；首次在管理员下启动会依次为缺失索引的
  卷建库，大容量盘可能需要几分钟，界面显示进度。
- 不支持 Everything 的 `ext:` / `content:` 查询语法：分类筛选请用工具栏下拉框，内容搜索
  不在本地索引范围内（只索引元数据）。
- 2 个字符（尤其是 2 个汉字）的短查询无法命中 trigram 索引，走名称序扫描兜底；
  3 个字符起回到毫秒级。
- 删除默认移入回收站（send2trash），可恢复，无需确认。
