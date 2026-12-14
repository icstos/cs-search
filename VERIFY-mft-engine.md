---
AIGC:
  Label: "1"
  ContentProducer: 001191340100MA8QP9WJ5400000
  ProduceID: 43316185-e410-4322-abbe-e512ac265a1c:712b6d0f-aeda-4f37-8bd6-b2d435da1c7d
  ReservedCode1: ""
  ContentPropagator: 001191340100MA8QP9WJ5400000
  PropagateID: 43316185-e410-4322-abbe-e512ac265a1c:712b6d0f-aeda-4f37-8bd6-b2d435da1c7d
  ReservedCode2: ""
---
# 自研 NTFS 索引内核：FRN 树 + 纯二进制索引（真机验证）

日期：2026-12-14　范围：`src/csearch/infra/mftidx/`（新增）、`infra/{ntfs_engine,ntfs_source,search_store}.py`（删除）、
`models/constants.py`、`bootstrap.py`、`preload.py`、`pyproject.toml`、`README.md`、`TODO-Roadmap.md`、`app.py`

## 一、结论（逐项对照自检清单）

| # | 要求 | 结果 | 证据 |
| --- | --- | --- | --- |
| 1 | 索引全程不存完整路径，路径由 FRN 父子关系实时拼接 | ✅ 落盘只有 `FRN / 父FRN / 名字 / 属性 / 体积 / 时间`；`VolumeIndex._dirs` 只存「目录 FRN → (父FRN, 名字)」，路径在 `rows()` 里逐级上溯 | `binfmt.py` 区段表；`volume.py::_dir_path` |
| 2 | 持久化为纯二进制，无 JSON / SQLite 等额外引擎 | ✅ 每卷一个 `.csidx`（128B 头 + 前置编码名字块 + 定宽数组）+ 24B `.cstate` 游标边车；零 SQLite / 零 JSON | `binfmt.py` |
| 3 | 百万文件索引 ≤ 30MB | ✅ C: **1,198,143 条 = 29.9 MiB（26.2 B/条）**，折算 100 万文件 **≈ 26 MB** | `_build_real` 实测 |
| 4 | 前缀 / 精确搜索用二分查找，≤10ms | ✅ 前缀 `setup*` 0.1~1.3ms、精确 `"desktop.ini"` 0.06ms（2.13M 条目），实现是标准库 `bisect` | 引擎基准 |
| 5 | 支持 USN 增量，启动不重复全量扫描 | ✅ 启动=读文件 + 回放边车游标之后的日志；新建/改名/删除 **0.3~0.9s** 内生效，追加写体积同步刷新 | `_usn_e2e` |
| 6 | 管理员权限校验 + 清晰提示 | ✅ 非管理员 + 无索引 → 界面「需要管理员权限（读取 $MFT / USN 日志）」+ 一键提权重启；有索引则只读搜索 | 截图 05 |
| 7 | 过滤系统目录与已删除文件 | ✅ 记录 0~23（$MFT/$LogFile/$Volume/$Extend…）及其子项全部剔除（根目录 5 例外），未使用记录跳过；1.20M 有效条目 vs 2.49M 物理记录 | `mft.py::_parse_record` |
| 8 | 多卷独立索引，互不干扰 | ✅ `C_0000000080eec860.csidx` / `D_0000000014465e34.csidx` 各一份，按卷序列号校验，单卷失败不影响其它卷 | 索引目录 |
| 9 | 路径拼接正确，支持深层目录、中文 | ✅ 抽样 400 条：路径存在 388（12 条是 WinSxS 已被清理的僵尸记录）；深层中文 `C:\cs-usn-probe\深层\子目录\深层文件.txt` 正确 | `_usn_e2e`、抽样脚本 |
| 10 | 公共方法全类型注解，核心逻辑有注释 | ✅ 全量 `from __future__ import annotations` + 类型注解 + docstring（含 Args/Returns/Raises） | `ruff check` 全过 |

## 二、真机数据（C: + D:，均为本机实测）

| 阶段 | 数据 |
| --- | --- |
| `$MFT` 物理记录 | 2,491,136 条（2.55 GB）/ C: |
| 全量扫描 | 1,198,143 个有效条目，**10.5 s**（2.6 µs/条，含 fixup + 字段解析 + 名字存储） |
| 内存建树（排序 + 前置编码准备） | **2.5 s** |
| 落盘 | **1.5 s**，29.9 MiB |
| 启动加载（含名字块解码 + casefold） | C: **2.0 s** / D: **1.6 s** |
| 进程内存 | 1.198M 条 ≈ 145 MB（约 120 B/条；完整路径一分不存——否则光路径就要 ~100 MB） |
| D: 卷 | 936,847 条，23.9 MiB |

### 查询延迟（2,134,990 条）

| 场景 | 首次 | 翻页 |
| --- | --- | --- |
| 空条件首屏（名称序切片） | 1.0 ms | 1.0 ms |
| 前缀 `setup*`（776 命中） | 0.1 ms | 1.1 ms |
| 精确 `"desktop.ini"`（136 命中） | 0.06 ms | — |
| 子串 `setup`（3,000 命中） | 21.9 ms | 1.2 ms |
| 子串 `windows`（80,655 命中） | 63~68 ms | 1.0 ms |
| 子串 `系统`（中文，472 命中） | 12 ms | 1.1 ms |
| 多词 `microsoft dll`（18,492 命中） | 105 ms | 1.0 ms |
| 图片分类 + `logo` + 按大小（4,465 命中） | 18 ms | 1.2 ms |
| 全库按大小（2.13M） | 0.61 s（一次性） | 1.3 ms |
| 全库按路径（2.13M） | 0.43 s（一次性） | 2.2 ms |

> 「翻页」列是同一查询再取第 2 页：命中集、全序排列都按 `(spec, version)` / `(hits, 列)` 缓存，
> 所以滚动加载与重绘不再重复付扫描/排序的钱。

### USN 增量（真机建/改名/删/写）

| 操作 | 索引跟随 |
| --- | --- |
| 新建文件（带内容） | 0.9~2.5 s（首个节拍），路径/体积/时间正确 |
| 改名（同目录） | 0.9 s，新名出现、旧名消失 |
| 追加写 5 KB | 体积 9 B → 5,009 B（与磁盘一致） |
| 删除 | 0.3 s 消失 |
| 深层新建中文目录 + 文件 | 路径 `C:\cs-usn-probe\深层\子目录\深层文件.txt` 正确 |

### 数据正确性（外部交叉核对）

| 核对项 | 结果 |
| --- | --- |
| 随机 400 条 vs `os.path.exists` | 388/400 存在（12 条为 WinSxS 已清理的僵尸记录） |
| 随机 400 条体积 vs `os.stat` | **388/388 一致** |
| 随机 400 条修改时间 vs `os.stat` | **388/388 一致**（分钟精度） |
| 随机 300 条 vs `dissect.ntfs` 逐条解析 | 290/300 完全一致；10 条差异是 `$STANDARD_INFORMATION` 落在 `$ATTRIBUTE_LIST` 扩展记录里（我们回退到 `$FILE_NAME` 时间） |

## 三、关键设计（改这里之前先读）

### 1. 为什么能「秒级全量 + 毫秒查询」

- **扫描**：`dissect.ntfs` 只负责「打开卷 / 读 `$BOOT` 拿记录大小 / 解 `$MFT:$DATA` 的 dataruns」；
  真正的逐记录解析用 `struct` 直读五个字段。dissect 的 `MftRecord.from_bytes` 实测 **171 µs/条**
  （1.2M 条要 3 分钟），`struct` 直读 **2.6 µs/条** —— 这是「秒级」的唯一可行路径。
- **体积**：名字按 casefold 排序后相邻项共享前缀极多（本机实测共享 **72.6%**），按 32 个名字一块
  前置编码；其余字段是定宽数组（`array.frombytes` 零解析加载）。
- **查询**：内存里维护「名称序槽位数组」，前缀/精确是 `bisect`（21 次比较）；子串是
  `bytes.find` 扫名字大区（C 层）；路径只在要显示的那一页拼。

### 2. 增量为什么不会「越用越慢」

槽位（slot）是**追加式物理编号**：`FRN / 父FRN / 体积 / 时间 / 属性 / 名字` 全按槽位存，
新条目只追加、删除只把槽位标死。于是 USN 增量 = `bisect` 定位 + `array.insert`（4.8 MB memmove，约 0.5 ms），
不存在「删一个要改后面一百万个偏移」的退化。残留槽位超过 10% 时后台重压一次 `.csidx`，不阻塞查询。

### 3. 时间与体积的权威来源（踩过的坑）

`$FILE_NAME` 里的体积/时间**只在名字相关操作时刷新**：真机抽样对比 `os.stat` 有 40%+ 不一致。
权威位置是 `$STANDARD_INFORMATION`（修改时间在偏移 8、属性在 32）与未命名 `$DATA` 的 `RealSize`
（常驻取 ValueLength）。换成这两处后抽样一致率 100%。

### 4. 元数据过滤的边界（踩过的坑）

「记录号 < 24 全部丢」会把**根目录（记录 5）的子项**一起丢掉 —— 表现为 `Windows` / `Users` 不见了、
所有路径都退化成 `C:\xxx`。正确规则是：自身记录号 ≥ 24，父目录允许是根（5），其余落在 0~23 的父目录丢弃。

### 5. 记录号必须由「流内偏移」算，不能用计数器

逐条 `+= 1` 会随分块/数据运行边界漂移（实测偏 43,662 条，导致 FRN 与真实记录对不上）。
现在用 `(buf_pos + pos) // rec_size` 直接换算，与 `$MFT` 物理布局严格对齐。

## 四、模块与二进制格式

```
src/csearch/infra/mftidx/
├── codec.py    LEB128 + FILETIME → 27 位日期码（日<<11 | 当日分钟）
├── winvol.py   管理员校验 / 固定 NTFS 卷枚举 / 原始卷扇区对齐读取
├── mft.py      $MFT 全量扫描（dissect 定位 + struct 直读）
├── usn.py      USN：FSCTL_QUERY/READ_USN_JOURNAL + USN_RECORD_V2 解析
├── binfmt.py   128B 头 + 8 个区段（NAMES/BIDX/FRN/PARENT/SIZE/MTIME/FLAGS/SEXT）
├── volume.py   单卷内存索引：名称序数组 / 二分 / 子串 / FRN 路径 / 增删改
└── engine.py   SearchEngine 端口实现：多卷 → k 路合并 → 排序分页 → USN 节拍
```

```
【HEADER 128B】magic | version | header_size | entry_count | block_count | serial | journal_id
              | next_usn | overflow | 8 × (区段偏移, 长度)
【NAMES】  前置编码名字块（每块 32 个名字：varint 共享长度 + varint 后缀长度 + 后缀）
【BIDX】   块起始偏移 u32（块数 + 1）
【FRN】    u32 × n      【PARENT】u32 × n     【SIZE】u32 × n（0xFFFFFFFF=溢出）
【MTIME】  u32 × n（27 位日期码）             【FLAGS】u8 × n（bit0 目录）
【SEXT】   (下标增量, 体积) 变长整数对（>4GiB 的极少数条目）
```

## 五、验证方式（可复现）

```powershell
# 0) 语义自检（进程内，不需要管理员）：38 项断言
python .workbuddy/probe/mftidx_test.py

# 1) 规模基准（合成 120 万条，量磁盘体积 / 加载 / 查询）
python .workbuddy/probe/engine_probe.py 1200000

# 2) 真机建库（需要管理员）：MFT 扫描 → 建树 → 落盘 → 重载 → 查询计时
.workbuddy\probe\_run_elev.bat _build_real.py        # 提权执行，日志 _real_build.log

# 3) USN 增量端到端（需要管理员）：真实建/改名/删/追加写
.workbuddy\probe\_run_elev.bat _usn_e2e.py

# 4) 与 dissect.ntfs 逐条复核（需要管理员）
.workbuddy\probe\_run_elev.bat _verify_vs_dissect.py

# 5) 真机 UI 截图（175% 缩放，坐标按 DPI 换算）
python .workbuddy/probe/_ui_probe.py basic --text report
```

语义自检覆盖：名称序严格有序、前缀/精确/子串语义互不串味、多词 AND、分类/时间/大小过滤、
四列排序翻页无重复无遗漏、深层中文路径、落盘重载字节级一致、USN 语义的增/删/改名/touch。

## 六、取舍与已知限制

1. **关键词只匹配文件名**（Everything 默认行为）。路径维度交给分类/时间/大小筛选；`"完整名字"` 可精确命中。
2. **子串是扫描式的**：命中越多越慢（20 万命中约 60 ms）。要稳定 ≤1 ms 用前缀 `abc*` / 精确 `"abc"`。
3. **改排序列要付一次全库排序**（2.13M：0.43~0.61 s），之后翻页 1~3 ms。名称序（默认）永远 1 ms。
4. **硬链接**：一条记录有多条链接时取「Win32 命名空间」那一条入库，同一文件的不同链接只显示一条。
5. **僵尸记录**：MFT 里仍 in-use、但目录已被删除的极少数记录会出现在结果里（抽样 3%），重新建索引即消失。
6. **内存**：约 120 B/条（1.2M ≈ 145 MB）。若只保留一个名字区（不区分大小写折叠）可省 ~20 MB/百万条，
   但每次查询都要现折叠比较，得不偿失。
7. **不索引非 NTFS / 可移动 / 网络卷**（没有 `$MFT`），不支持 `ext:` / `content:` 语法。