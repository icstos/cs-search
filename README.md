# CSearch — 基于 NTFS 索引的极速文件搜索

在 Windows 10/11 上提供本地文件搜索体验：毫秒级回显、实时索引同步、系统托盘常驻、全局热键唤起。
**索引内核是从零自研的「FRN 树 + 纯二进制索引」**：直接读 NTFS 的 ``$MFT``、以 FRN（文件引用号）
建目录树、USN Change Journal 做增量 —— 不依赖 Everything、py-ntfs-quick-index 或任何第三方
搜索 SDK；唯一的第三方库是 ``dissect.ntfs``（解析 ``$BOOT`` / ``$MFT`` 的物理分布）。
UI 栈：Python 3.12 + cs-ui 0.2（自有组件库，底层 Flet 1.1.2）。

## 快速开始

```powershell
cd D:\cstos\projects\cs-search
python -m pip install -e .   # 开发模式安装（首次 / 依赖变更后执行一次）
csearch                      # 控制台入口；等价于 python main.py
```

`pip install -e .` 以 src 布局注册 `[project.scripts] csearch` 入口；装完后从任意目录
都能 `import csearch`，源码改动即时生效，无需重复安装。未安装的机器仍可直接
`python main.py`（入口内置 src 路径引导）。

索引是一个**纯二进制文件**（每卷一份，`%LOCALAPPDATA%/CSearch/index/<盘符>_<序列号>.csidx`）：

```
$MFT（MFT 主文件表，2.49M 条记录 / 1.20M 有效条目，C:）
  │  ① 全量扫描：dissect.ntfs 拿 $MFT 的物理分布，struct 直读 FILE 记录（2.6µs/条）
  ▼
FRN 树：每个条目只存「FRN + 父 FRN + 名字 + 属性 + 体积 + 修改时间」
  │  ② 名字按 casefold 排序 → 块内前置编码（32 个名字一块，共享前缀 72.6%）
  │  ③ 体积/时间/属性 → 定宽数组（u32），加载时 array.frombytes 零解析
  ▼
.csidx（纯二进制：128B 头 + 名字块 + 定宽数组，1.20M 条 = 29.9 MiB）
  │  ④ USN Change Journal 增量：每 0.8s 回放一批，就地在内存索引里增/删/改名
  ▼
查询：内存里的「名称序数组」二分（前缀/精确）+ C 层 find（子串）+ FRN 父子链拼路径
```

**索引里没有任何完整路径**：`C:\Windows\WinSxS\FileMaps\$$.cdf-ms` 这样的结果显示时才由
`FRN → 父 FRN` 逐级上溯拼出（只对真正要显示的那一页算），1.2M 条目因此省下几百 MB 的前缀冗余。

首次建索引需要**管理员权限**（读 `$MFT` / USN 需要卷句柄）：非管理员启动时界面给出
「以管理员身份重启」引导；索引已存在时，普通权限也能毫秒级搜索（只读模式，等待提权后
才会跟随增量）。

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

- 搜索行：搜索框 + 分类/修改时间/文件大小三联动筛选（与关键词叠加生效）+ 保存书签/刷新/设置。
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

1. 极速搜索：输入防抖 120ms；关键词按空格拆分（AND），在**文件名**里做子串匹配，
   支持 `abc*` 前缀、`"完整名字"` 精确、以及正则开关；结果懒加载（首批 200 条，滚动触底
   增量加载），表头点击切换四列排序。

   本机真实索引实测（C: 1,166,026 + D: 958,800 = **2,124,826 条**，已含所有硬链接名）：

   | 场景 | 首次 | 翻页 / 滚动 |
   | --- | --- | --- |
   | 前缀 `setup*`（631 命中，名称序二分） | **1.0 ms** | 1.5 ms |
   | 精确 `"desktop.ini"`（138 命中） | **0.7 ms** | 0.1 ms |
   | 子串 `windows`（86,470 命中） | 7.0 ms | 1.1 ms |
   | 子串 `driversipolicy`（10 命中） | **0.08 ms** | 0.01 ms |
   | 子串 `系统`（中文，42 命中） | 0.25 ms | 0.03 ms |
   | 多词 `microsoft dll`（20,162 命中） | 7.5 ms | 1.5 ms |
   | 按大小排序 + 前缀（631 命中） | 1.2 ms | 1.5 ms |
   | 空条件首屏（2.12M 直接名称序切片） | **1.3 ms** | 1.1 ms |

   前缀/精确走 `bisect`（21 次比较），稳定在 **1ms 以内**；子串是 C 层 `bytes.find` 扫 20MB
   名字区，命中越多越慢（8 万命中约 7ms，20 万命中约 60ms），第一次查询的结果连命中集
   一起缓存，翻页/滚动/重绘全部 1~3ms。改排序列时一次性重排命中集（数千条几十毫秒，
   百万级 0.4~0.6s），之后同样缓存。
2. 实时索引同步：USN Change Journal 每 **0.4s** 回放一次变更（增/删/改名/写盘），就地更新
   内存索引（`generation` +1），界面只在代次变化时重查已加载区间并原地打补丁——不塌回一页、
   不跳回顶部、不受影响的行逐像素不变，选中按完整路径迁移，滚动位置保持不动。

   实测（2,124,826 条索引，App 常驻、无积压）：**新建文件 66~117ms 出现在列表里**（中位
   117ms），不需要重新输入关键词；改名 / 删除同为亚秒级。启动时若有积压（上次退出到
   现在积累的变更），会先「连续追平」再回到 0.4s 节拍，积压几十万条约 4s 消化完。
   USN 游标只与索引一起落盘，进程被强杀也不会「跳过」一段变更（最多回放 2 分钟）。

   > **权限**：读 `$MFT` 与 USN 日志都需要卷句柄（管理员）。非管理员启动时索引**能搜但不更新**
   > ——新建的文件永远不会出现。因此程序默认在检测到「只读模式」时**主动以管理员身份重启一次**
   > （弹一次 UAC）；不想提权的话把 `%APPDATA%/CSearch/config.json` 里的
   > `"elevate_on_start": false` 关掉，此时状态栏会常驻一个「只读 · 提权刷新」入口。
3. 文件操作：右键菜单 + 快捷键，多选批量（打开 / 定位 / 复制路径 / 复制文件名 /
   删除），删除默认移入回收站（无需确认，可恢复）。
4. 多维过滤：分类（全部/文件夹/文档/图片/视频/音频/压缩包/可执行文件）、修改时间范围、大小区间。
5. 书签：保存"关键词+过滤器"组合，卡片式展示，一键应用，重命名/删除，JSON 持久化。
6. 全局热键 + 系统托盘：默认 `Alt+Space`（可自定义），关闭窗口最小化托盘
   （pystray 托盘 + pynput 热键，守护子线程运行，跨平台；托盘左键单击切换窗口、
   右键菜单 显示/隐藏/退出）。
7. 键盘导航：`↓` 搜索框→列表，`↑/↓` 移动选中，`Enter` 打开，`Delete` 删除到回收站（无需确认），
   `Esc` 清空，`F5` 刷新，`Ctrl+D` 复制路径，`Ctrl+E` 定位，`Ctrl+A` 全选。
8. 设置面板（左右两列）：左列大项「常规 / 外观 / 搜索」，右列对应子项。
   - 常规：**实时搜索**开关（默认开；关闭后输入不自动搜，按 `Enter` 或点刷新才搜）、全局热键；
   - 外观：主题三态（跟随系统 / 浅色 / 深色）；
   - 搜索：**排除文件夹列表**（添加文件夹 / 移除）——该目录及其全部子项不出现在搜索结果里，
     列表存 `%APPDATA%/CSearch/config.json` 的 `exclude_folders`。
9. 窗口状态记忆：自动保存/恢复尺寸位置。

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
    │   ├── mftidx/              自研索引内核（不依赖第三方搜索 SDK）
    │   │   ├── codec.py         LEB128 变长整数、FILETIME → 27 位日期码
    │   │   ├── winvol.py        管理员校验 / 固定 NTFS 卷枚举 / 原始卷扇区对齐读取
    │   │   ├── mft.py           $MFT 全量扫描（dissect 定位 + struct 直读字段）
    │   │   ├── usn.py           USN Change Journal（DeviceIoControl 查询 / 读取 / 解析）
    │   │   ├── binfmt.py        纯二进制索引文件（128B 头 + 名字块 + 定宽数组）
    │   │   ├── volume.py        单卷内存索引（名称序数组 / 二分 / 子串 / FRN 路径拼接）
    │   │   └── engine.py        引擎门面（多卷合并 / 排序分页 / USN 增量节拍）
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
- **启动并行**：`preload` 在模块导入期把 dissect.ntfs / 各层门面的导入丢给守护线程，
  与「拉起桌面客户端」并行，省下开窗时间。
- **索引内存结构**（细节见 `infra/mftidx/volume.py` 顶部）：槽位（slot）追加式物理编号 +
  `_order` 名称序数组。新条目只追加、不搬家；删除只把槽位标死。于是 USN 增量是
  「二分定位 + O(1) 写入」，永远不需要搬动 20MB 的名字区，也不存在「删一个改一百万偏移」。
- **条目粒度 = 一个 `$FILE_NAME`**（不是一条 MFT 记录）：NTFS 的多硬链接在记录里就是多个
  `$FILE_NAME`，只保留一个会让其它链接路径彻底搜不到（`System32\CodeIntegrity\driversipolicy.p7b`
  就是这么消失的）；属性列表延伸出去的**扩展记录**里的名字归并回基记录，不产生幽灵条目。
- **落盘 29.3 MiB / 116.6 万条（26.4 B/条）**：名字区前置编码（共享前缀 72.6%）+ 定宽数组。
  百万文件折算约 **26 MB**，满足「≤30MB」的体积约束。
- **USN 游标只跟索引一起落盘**（存在 128B 文件头里）：增量只改内存，游标不动；落盘时
  游标与内容同时写定。落盘触发条件＝残留槽位过多或距上次落盘超过 120s，因此进程被强杀
  最多回放 2 分钟日志，绝不会「跳过」一段变更。
- **启动不阻塞在「追平」上**：索引加载完立刻发布 `ready`（用户马上能搜），关闭期间的积压
  交给增量循环连续追赶（`pending` 标记 + 1.5s/拍预算，追完才回到 0.4s 节拍）。以前在
  `_open_volume` 里同步追平，积压大时要干等十几秒才出第一个结果。
- **只读必须可见**：没有管理员权限时索引只能读不能更，界面用状态栏
  「只读 · 提权刷新」+ 一次性提示说明这件事，并在启动时自动提权重启一次（见上文权限段）。
- **子串为什么够快**：名字按 casefold 排序后连续存成一个大 `bytearray`，子串就是一次
  `bytes.find`（C 层扫 20MB 约 10~20ms）；命中位置用 `bisect` 映射回槽位（0.6µs/条）。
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
- 索引数据：`%LOCALAPPDATA%/CSearch/index/<盘符>_<序列号>.csidx`（纯二进制，每卷一份，
  可单独删除；删掉后下次以管理员启动会用 `$MFT` 重建该卷）。同目录的 `.cstate` 是 24 字节
  USN 游标边车，删掉只会让下次启动多回放一段日志。
  环境变量覆盖：`CSEARCH_INDEX_DIR`（索引目录）、`CSEARCH_VOLUMES`（限定卷，如 `C:\;D:\`）、
  `CSEARCH_OFFLINE=1`（只加载已有索引，不扫 MFT、不读 USN —— 演示 / 无权限环境用）。
- 重建耗时（C: 1.20M 条）：MFT 扫描 10.5s + 内存建树 2.5s + 落盘 1.5s；D: 0.94M 条约 8s。
  启动加载：C: 1.9s / D: 1.5s（含名字解码），随后只做 USN 增量。
- 退出：托盘菜单"退出程序"；关闭窗口仅最小化托盘

## 已知限制

- **建索引需要管理员权限**（读 `$MFT` / USN 要卷句柄）；已有索引时查询不需要。非管理员且
  没有可用索引时，界面引导「以管理员身份重启」（只读模式下不会跟随外部变更）。
- 仅索引**固定 NTFS 卷**（跳过 U 盘 / 网络盘 / 光驱；FAT32/exFAT 卷没有 `$MFT`，自动跳过）。
  首次在管理员下启动会依次为缺失索引的卷建库（百万级约 10~15s/卷），界面显示进度；
  第一个卷就绪即可开始搜索，其余卷在后台继续建。
- 不支持 Everything 的 `ext:` / `content:` 查询语法：分类筛选请用工具栏下拉框，内容搜索
  不在本地索引范围内（只索引元数据）。
- 关键词只匹配**文件名**（与 Everything 默认行为一致）；按路径过滤请用分类/时间/大小筛选，
  或先用 `"完整名字"` 精确定位。子串查询是扫描式的：命中越多越慢（20 万命中约 60ms），
  想稳定 ≤1ms 请用前缀（`abc*`）或精确（`"abc.txt"`）。
- **硬链接按「一条 `$FILE_NAME` 一条条目」入库**：Windows 组件目录里同一个系统文件常常有 3~4
  个名字（`System32\CodeIntegrity\driversipolicy.p7b` 与 WinSxS 里两份同名文件、外加
  `DriverSiPolicy.old` 就是同一条记录），每个链接路径都能单独搜到、路径各自正确；
  代价是条目数比「一文件一条」多约 3%（真机 1,166,026 条），体积增加不到 1MB。
- 极少数未清理的僵尸记录（MFT 里 in use 但目录已删）可能出现在结果里，重新建索引即消失。
- 删除默认移入回收站（send2trash），可恢复，无需确认。
