# AGENTS.md

面向 AI 智能体与新人开发者的开工说明。完整功能与性能数据在 `README.md`，历史根因记录在
`TODO-Roadmap.md`；这里只放动手前必须知道的。

## 项目速览

CSearch —— Windows 10/11 本地 NTFS 文件名/内容搜索桌面应用。

- **技术栈**：Python 3.12+、cs-ui 1.2.0（`import ui`，唯一 UI 依赖，自带同系列 flet 1.2.x）、
  自研 MFT + FRN 树索引（仅解析 MFT 用 `dissect.ntfs`，其余标准库）。
- **架构**：MVVM + 五层单向依赖 `models → infra → service → viewmodel → view`，
  组装根 `src/csearch/bootstrap.py`，入口 `main.py` / `csearch`。
- **索引**：`src/csearch/infra/mftidx/`（`.csidx` 文件名索引）+ `src/csearch/infra/content/`
  （`.csctx` 文档内容倒排，文档 ID 复用 FRN）。

## 常用命令

| 目的 | 命令 |
| --- | --- |
| 全量测试（纯标准库 `unittest`，离线） | `python -m unittest discover -s tests` |
| 单文件 | `python -m unittest tests.test_ui_baseline -v` |
| 语法编译检查 | `python -m compileall -q src/csearch tests` |
| 可复算基准 | `python tools/bench.py [条目数]` |
| 启动（离线已有索引） | `CSEARCH_OFFLINE=1 python main.py` |

## 硬约束（测试会守）

1. **依赖/UI 基线**：`pyproject.toml` 只声明 `cs-ui>=1.2.0,<1.3`；不要直接声明或 import flet。
   视图层只 `import ui`；同名但语义不同的控件走 `ui.ft.X`（当前仅 `dialogs.py` 的
   `Switch`，白名单在 `tests/test_ui_baseline.py`）。flet 1.2 输入框边框只用 `border=`
   （`TextField` / `Dropdown` 不得用已弃用的 `border_radius` / `border_color` /
   `focused_border_*` 与旧 `InputBorder.OUTLINE` 等）。
2. **分层单向**：`models` 无 IO、只放值与纯函数；`infra` 只依赖 `models`；`service` 只依赖
   `models` 抽象端口；`viewmodel` 不碰控件；`view` 零业务。禁止跨层与反向依赖。
3. **类型注解 100%**：`src/csearch` 下每个函数（含方法 / 嵌套函数）参数与返回值都有注解，
   `tests/test_performance.py` 用 AST 卡住回退。
4. **异步铁律**：SDK / 系统同步调用经 `asyncio.to_thread` 入线程池，不得阻塞 UI 事件循环；
   索引读写加锁，后台更新与前台搜索并发安全。
5. **声明式 UI**：`UI = f(state)`；组件只用 `use_state / use_effect / use_memo / use_ref /
   use_dialog`；颜色与尺寸走 `view/theme.py` 令牌，不写裸色值 / 裸数字
   （`view/icons.py` 的文件类型色是既有例外）。改动前先读对应模块顶部「改前先读」。
6. **索引不变量**：`.csidx` 只存 FRN / 父 FRN / 名字 / 属性 / 体积 / 时间，完整路径仅对要
   显示的一页由 FRN 父子链拼出；一条 `$FILE_NAME` 一条条目；USN 游标存在 `.csidx` 头里
   （没有 `.cstate` 边车）。`.csctx` 只存前置编码词表 + varint 倒排 + 文档基线；命中后拿
   FRN 回 `VolumeIndex` 取路径等元数据。
7. **应用数据目录**：配置 / 书签 / `runs.db` 走
   `models.constants.roaming_appdata_dir()`（`%APPDATA%\CSearch`）；索引走
   `local_appdata_dir()`（`%LOCALAPPDATA%\CSearch\index`）。不要用
   `os.environ.get("APPDATA", Path.home())` 兜底（Git Bash 会落到另一份空配置）。
8. **USN / 提权**：`UsnError`（游标落后被覆盖 / 日志被删）走 `IndexManager._recover_usn`
   重建后再恢复增量，不要直接置只读；`IndexManager.stop()` 只回写非只读卷；启动自动提权在
   `watch_index` 首次看到「就绪 + 只读」时评估一次（`ELEVATED_ENV` 防 UAC 循环）。

## 改哪里

| 要改什么 | 去哪 |
| --- | --- |
| 搜索 / 过滤 / 分页 / 滚动泵 | `viewmodel/search.py` + `service/search.py` + `infra/mftidx/engine.py` |
| 文件名索引内核 | `infra/mftidx/{mft,volume,usn,binfmt,engine}.py` |
| 内容索引 | `infra/content/*` + `service/content.py` |
| 界面 / 结果行 / 对话框 | `view/*`（主题令牌 `view/theme.py`；行缓存与滚动见 `view/results.py` 顶部） |
| 配置 / 书签 / 运行历史 | `infra/json_store.py`、`infra/run_history.py`、`service/{config,bookmarks,history}.py` |
| 设置面板 | `viewmodel/settings.py` + `view/dialogs.py` |

## 改完同步

- 每次改动：更新 `README.md` 相关说明 + 在 `TODO-Roadmap.md` 的 `# TODO` 顶部加一条
  （根因 / 改法 / 验证）+ 同时递增 `src/csearch/__init__.py` 与 `pyproject.toml` 版本号。
- 交付前跑全量 `python -m unittest discover -s tests` 与
  `python -m compileall -q src/csearch tests`；UI 改动同时受 `tests/test_ui_baseline.py` 护栏约束。
- 修 bug 先用真实条件复现，修复后用同样条件实测；验证结束清理临时探针与残留进程。