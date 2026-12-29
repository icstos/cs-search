"""搜索视图模型：防抖输入、分页查询、增量加载、索引变更同步、排序/过滤/正则、滚动。

与 UI 解耦：view 只调用本层方法。所有索引 / 系统同步调用经 service 层的线程池执行，
Flet 事件循环零阻塞。

竞态模型：每次新查询 ``state.seq + 1``，在途查询落地前逐段比对 seq，过期结果静默丢弃，
绝不落地 UI；结果分片落地并在批间让出事件循环，保证打字/滚轮优先。

索引变更同步（``sync_loop``）：内核（$MFT 全量 + USN 增量）每应用一批外部文件变更就把
``generation`` +1；这里只在代次变化时重查已加载区间并原地补丁（``_apply_changes``），
空闲时零查询开销，也不需要上一版的两级探测。
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

from csearch.models.constants import (
    CHUNK_RENDER_GAP,
    CONTENT_SORTABLE,
    DEBOUNCE_MS,
    MAX_LOADED,
    PAGE_SIZE,
    RESULT_CHUNK,
    RESULT_LIST_PAD_Y,
    ROW_HEIGHT,
    SCROLL_PROBE_OFFSET,
    SYNC_TICK_MS,
    WHEEL_FRAME_SEC,
    WHEEL_SETTLE_SEC,
    content_item_height,
)
from csearch.models.entities import QuerySpec, ResultItem, SearchOutcome
from csearch.models.enums import DialogKind, Focus
from csearch.models.errors import EngineUnavailableError
from csearch.models.querypath import split_path_prefix

if TYPE_CHECKING:
    from csearch.viewmodel.context import AppContext


def _row_key(row: ResultItem) -> tuple:
    """行的「可见身份」：覆盖全部参与渲染的输入（名称/图标由 full_path、is_folder 派生，
    体积/时间文案由 size、mtime 派生，次数列由 run_count 派生；内容搜索时还包括
    命中卡片与相关度分量）。"""
    return (
        row.full_path,
        row.mtime,
        row.size,
        row.is_folder,
        row.run_count,
        row.matched,
        row.tf,
        row.matches,
    )


def _selection_paths(
    rows: list[ResultItem], selected: set[int], anchor: int
) -> tuple[set[str], str | None]:
    """索引式选中 → 路径式：结果集重排后仍能认出原来选中的是哪些文件。"""
    paths = {rows[i].full_path for i in selected if i < len(rows)}
    target = rows[anchor].full_path if 0 <= anchor < len(rows) else None
    return paths, target


def _restore_selection(
    rows: list[ResultItem], paths: set[str], anchor_path: str | None
) -> tuple[set[int], int]:
    """按完整路径把选中/锚点落回新序列（行号会因插入/删除整体偏移）。"""
    located = {i for i, row in enumerate(rows) if row.full_path in paths}
    anchor = next((i for i, row in enumerate(rows) if row.full_path == anchor_path), -1)
    return located, anchor


class SearchViewModel:
    """搜索流程编排（防抖 → 分页 → 分片落地 → 增量加载 → 索引变更同步）。"""

    def __init__(self, ctx: AppContext) -> None:
        self._ctx = ctx
        self._s = ctx.services
        self.state = ctx.state
        self._debounce_task: asyncio.Task[None] | None = None
        #: 底部自动加载下一页的唯一在途任务（滚动事件连发时不重复建任务）
        self._load_task: asyncio.Task[None] | None = None
        #: 滚轮滚动泵的唯一在途任务（帧合并 + 单飞，不阻塞事件桥）
        self._scroll_task: asyncio.Task[None] | None = None
        #: 待应用的滚轮像素增量（同一帧内的多次滚轮累加后一次下发）
        self._wheel_pending: float = 0.0
        #: 当前滚轮目标的绝对偏移（None = 空闲，以 wheel_acc 的真实位置为基准）
        self._wheel_target: float | None = None
        #: 键盘/程序化绝对跳转（下一拍由滚动泵优先执行）
        self._scroll_jump: float | None = None
        #: 结果集重置代数：变化后在途滚动泵立即静默退出（旧指令不得落到新结果上）
        self._scroll_epoch: int = 0
        #: 滚动泵唤醒信号（跳转 / 重置 / 静止期新滚轮立即处理）
        self._scroll_wake = asyncio.Event()
        #: 窗口版面占高 = 页面高度 - 列表视口高（窗口缩放时据此推算新视口）
        self._chrome_height: float | None = None
        #: 内容模式每项顶部像素偏移的前缀和缓存（按引用身份校验）
        self._offset_rows: list[ResultItem] | None = None
        self._offset_expanded: set[str] | None = None
        self._offset_columns: int = 0
        self._offsets: list[float] = [0.0]

    # ------------------------------------------------------------------ 防抖
    def cancel_pending_debounce(self) -> None:
        """取消仍在防抖窗口内的搜索任务（回车 / 切换正则时调用，避免竞争）。"""
        if self._debounce_task is not None:
            self._debounce_task.cancel()
            self._debounce_task = None

    def on_query_changed(self, value: str) -> None:
        """用户输入（打字）路径：绝不向客户端下发控件属性，只更新状态与调度查询。"""
        if value == self.state.query:
            return  # IME 组合等重复事件：跳过，避免无效搜索与多余重建
        self.state.query = value
        self._sync_path_filter(value)
        # 结果列表激活时吞掉原生滚轮（由滚轮桥统一驱动）；书签面板等场景恢复透传
        self._s.session.set_wheel_swallow(bool(value.strip()))
        # 输入即作废所有在途搜索：过期结果静默丢弃，打字不被结果更新打断
        self.state.seq += 1
        self.cancel_pending_debounce()
        if not value.strip():
            self._clear_results()  # 搜索框无内容：清空结果（结果区展示书签）
            return
        if not self.state.realtime_search:
            # 实时搜索关：只记下输入，等 Enter / F5 / 刷新按钮再搜。
            # 不清空已有结果（用户可能只是在看当前这页）；屏幕上方留旧结果，
            # 直到手动搜索为止 —— 与「输入即搜」的区别只在何时触发重查。
            return
        self._debounce_task = asyncio.create_task(self._debounced())

    async def _debounced(self) -> None:
        try:
            await asyncio.sleep(DEBOUNCE_MS / 1000)
        except asyncio.CancelledError:
            return  # 防抖窗口内又有新输入：放弃本次
        try:
            # shield：进入搜索后即使任务被取消也让其在后台跑完，由内部 seq 守卫决定
            # 是否落地，避免取消导致 searching 卡死
            await asyncio.shield(self.run_search())
        except asyncio.CancelledError:
            pass

    def set_query(self, text: str, *, run: bool = True) -> None:
        """程序化写入搜索框文本（清空 / 应用书签 / 启动回填的唯一入口）。

        必须走 ``query_set_seq``：搜索框控件被 SearchBar 用 use_memo 长期持有
        （为的是让打字期间零属性下发、不打断 IME 组合），因此只有依赖变化才会重建
        并把新文本下发到客户端。用户输入不走这里，走 ``on_query_changed``。
        """
        self.state.query = text
        self.state.query_set = text
        self.state.query_set_seq += 1
        self._sync_path_filter(text)
        self._s.session.set_wheel_swallow(bool(text.strip()))
        self.state.seq += 1  # 作废在途搜索
        self.cancel_pending_debounce()
        if not text.strip():
            self._clear_results()  # 搜索框无内容：清空结果（结果区展示书签）
            return
        if run:
            asyncio.create_task(self.run_search())

    def _sync_path_filter(self, text: str) -> None:
        """同步「前置路径限定」的界面反馈（真正的过滤在 QuerySpec.path）。

        只在不相等时赋值：避免每次敲键都无意义地通知订阅者重绘。
        """
        path, _keyword = split_path_prefix(text)
        if self.state.path_filter != path:
            self.state.path_filter = path

    def _clear_results(self) -> None:
        self.state.searching = False
        self.state.results = []
        self.state.total = 0
        self.state.selected = set()
        self.state.expanded_matches = set()
        self.state.last_query = None
        self.state.path_filter = ""
        self.state.applied_gen = self._s.search.generation
        self.state.applied_cgen = self.state.content.generation
        self._reset_scroll()

    # ------------------------------------------------------------------ 搜索主流程
    def current_spec(self) -> QuerySpec:
        """当前条件对应的 QuerySpec（排除列表、搜索范围也进 spec，参与 ``last_query`` 比较）。

        排除列表变化后要能靠 ``state.last_query != current_spec()`` 认出「条件变了」
        （回车重查 / 同步重查都靠这个判别），所以它必须跟着穿进来，不能只看关键词。
        """
        return self._s.search.build_query(
            self.state.query,
            self.state.category,
            self.state.time_range,
            self.state.size_range,
            self.state.use_regex,
            tuple(self.state.exclude_folders),
            self.state.scope,
        )

    def content_searchable(self) -> bool:
        """当前能否执行内容搜索：配了内容文件夹，且内容索引已完成对齐（ready）。"""
        return bool(self.state.content_folders) and self.state.content.ready

    def set_scope(self, scope: str) -> None:
        """切换搜索范围：``name``（文件名）/ ``content``（文档内容）。

        排序随范围变：内容模式默认「相关度降序」；切回文件名时相关度列不存在，
        回退为名称升序。切范围 = 查询条件变了 → 有输入就立即重查。
        """
        if scope not in {"name", "content"} or scope == self.state.scope:
            return
        self.state.scope = scope
        if scope == "content":
            self.state.sort_col, self.state.sort_desc = "rel", True
        elif self.state.sort_col == "rel":
            self.state.sort_col, self.state.sort_desc = "name", False
        self._ctx.columns.adapt()  # 列集变了（内容模式多摘要 / 相关度）：按当前列集重分弹性宽度
        self.cancel_pending_debounce()
        if self.state.query.strip():
            asyncio.create_task(self.run_search())
        else:
            self._clear_results()

    async def run_search(self, *, keep_selection: bool = False) -> None:
        if not self.state.engine_ok or not self.state.engine_ready:
            status = await self._s.search.check_status()
            self._ctx.session.apply_engine_status(status)
            if not status.available or not status.ready:
                self.state.searching = False
                return
        spec = self.current_spec()
        if not spec.keyword and not spec.path:
            self.state.searching = False
            self.state.results = []
            self.state.total = 0
            self.state.last_query = None
            return
        if spec.scope == "content" and not self.content_searchable():
            # 内容未就绪（正在对齐 / 还没配内容文件夹）：不查，界面展示对应引导卡片；
            # 就绪后由会话轮询（watch_index）替用户补上这一次搜索。
            self.state.searching = False
            self.state.results = []
            self.state.total = 0
            self.state.last_query = None
            return

        seq = self.state.seq + 1
        self.state.seq, self.state.searching = seq, True
        gen = self._s.search.generation
        sort_col, sort_desc = self.state.sort_col, self.state.sort_desc
        t0 = time.perf_counter()
        try:
            outcome = await self._s.search.search_page(
                spec, sort_col, sort_desc, 0, PAGE_SIZE
            )
        except EngineUnavailableError as e:
            if self.state.seq == seq:  # 只处理最新一次搜索的错误
                self.state.engine_ok, self.state.engine_msg = False, str(e)
                self.state.searching = False
                self.state.results = []
                self.state.total = 0
                self._s.toast(str(e))
            return
        except Exception as e:  # noqa: BLE001
            if self.state.seq == seq:
                self.state.searching = False
                self._s.toast(f"搜索出错：{e}")
            return
        if self.state.seq != seq:
            return  # 输入已变化：过期结果静默丢弃

        # 重查期间结果集可能因外部增删整体位移，选中必须先转成路径再迁移
        prev, prev_anchor = _selection_paths(
            self.state.results, self.state.selected, self.state.anchor
        )
        rows = outcome.rows
        self.state.total = outcome.total
        self.state.elapsed_ms = (time.perf_counter() - t0) * 1000
        if spec.regex and outcome.total >= MAX_LOADED:
            self._s.toast(f"正则命中超过 {MAX_LOADED} 条，仅保留前 {MAX_LOADED} 条")
        self.state.searching = False
        self.state.last_query = spec
        self.state.last_sort_col, self.state.last_sort_desc = sort_col, sort_desc
        # 查询开始时的代次：查询期间若又有变更落库，下一拍 sync 会再补一次
        self.state.applied_gen = gen
        self.state.applied_cgen = self.state.content.generation
        self._reset_scroll()  # 新结果集回到顶部（列表位置由下面的 _reset_scroll_top 显式置顶）

        # 空结果集必须显式清空：下面的分片循环在 len(rows) == 0 时一次都不执行，
        # 若不清空 state.results 会保留上一次的结果，界面残留旧行且看不到「无匹配结果」。
        if not rows:
            self.state.results = []

        last_chunk = len(rows) - 1
        for i in range(0, len(rows), RESULT_CHUNK):
            if self.state.seq != seq:
                return  # 输入已变化：停止填充，由新搜索接手
            self.state.results = rows[: i + RESULT_CHUNK]
            if i + RESULT_CHUNK <= last_chunk:
                # 给 flet 调度器实际运行窗口完成本片渲染（sleep(0) 不够）；
                # 末片之后不再白等一个间隔（首屏 200 条少 10ms 感知延迟）
                await asyncio.sleep(CHUNK_RENDER_GAP)
        if self.state.seq != seq:
            return
        if keep_selection:
            self.state.selected, self.state.anchor = _restore_selection(
                rows, prev, prev_anchor
            )
        else:
            self.state.selected, self.state.anchor = set(), -1
            self.state.expanded_matches = set()  # 新结果集：命中卡片的展开状态归零
        await self._reset_scroll_top()

    # ------------------------------------------------------------------ 增量加载
    def no_more_to_load(self) -> bool:
        """底部是否已无更多可加载（硬边界，用于抑制越界弹动）。"""
        if self.state.searching or self.state.loading_more or not self.state.last_query:
            return False
        loaded = len(self.state.results)
        return loaded >= self.state.total or loaded >= MAX_LOADED

    async def load_more(self) -> None:
        if self.state.searching or not self.state.last_query or self.state.loading_more:
            return
        loaded = len(self.state.results)
        if loaded >= self.state.total or loaded >= MAX_LOADED:
            return
        self.state.loading_more = True
        seq = self.state.seq
        try:
            outcome = await self._s.search.search_page(
                self.state.last_query,
                self.state.last_sort_col,
                self.state.last_sort_desc,
                loaded,
                PAGE_SIZE,
            )
            if self.state.seq != seq:
                return  # 期间查询已变化：丢弃过期分页
            # 分片追加，批间让出事件循环。先拼好整页再按前缀切片——逐片
            # `results + outcome.rows[:i + chunk]` 会把前面已追加的片再加一遍，
            # 导致重复行且一次更新多渲染百余行（实测拖慢翻页期间滚轮响应）。
            base_len = len(self.state.results)
            combined = self.state.results + outcome.rows
            last_chunk = len(outcome.rows) - 1
            for i in range(0, len(outcome.rows), RESULT_CHUNK):
                if self.state.seq != seq:
                    return
                self.state.results = combined[: base_len + i + RESULT_CHUNK]
                if i + RESULT_CHUNK <= last_chunk:
                    await asyncio.sleep(CHUNK_RENDER_GAP)
        except Exception:  # noqa: BLE001
            pass
        finally:
            self.state.loading_more = False

    # ------------------------------------------------------------------ 索引变更同步
    # 外部程序（资源管理器、其它工具）增删改文件后，USN 增量就地更新内存索引并把
    # generation +1。这里只在代次变化时重查，不轮询查询：
    #
    #   未变化 → 一拍只读一个整数（零查询）
    #   有变化 → 重查已加载区间（≥一页）并原地打补丁：
    #            复用同内容行对象、按完整路径迁移选中、不塌回一页、不跳回顶部
    async def sync_loop(self) -> None:
        while True:
            await asyncio.sleep(SYNC_TICK_MS / 1000)
            if self.state.quitting:
                return
            if not self._s.window.is_visible():
                continue  # 窗口不可见：用户看不到结果，重查没有意义
            if not self._sync_ready():
                continue
            gen = self._s.search.generation
            cgen = (
                self.state.content.generation if self.state.scope == "content" else 0
            )
            if gen == self.state.applied_gen and cgen == self.state.applied_cgen:
                continue
            await self._sync_from_index(gen)

    def _sync_ready(self) -> bool:
        """本拍能否同步：引擎就绪、无在途查询、确实有结果集在展示。"""
        if not self.state.engine_ok or not self.state.engine_ready:
            return False
        if self.state.searching or self.state.loading_more:
            return False
        return bool(self.state.query.strip() and self.state.last_query)

    async def _sync_from_index(self, gen: int) -> None:
        seq = self.state.seq
        count = min(max(len(self.state.results), PAGE_SIZE), MAX_LOADED)
        try:
            outcome = await self._s.search.search_page(
                self.state.last_query,
                self.state.last_sort_col,
                self.state.last_sort_desc,
                0,
                count,
            )
        except Exception:  # noqa: BLE001
            return  # 索引同步失败不打扰用户，等下一拍
        if self.state.seq != seq:
            return
        self._apply_changes(self.state.results, outcome)
        self.state.applied_gen = gen
        self.state.applied_cgen = self.state.content.generation

    def _apply_changes(
        self, old: list[ResultItem], outcome: SearchOutcome
    ) -> None:
        """把外部变更**原地**落到状态上（这是「实时且不打扰」的关键，改前先读）。

        为什么不能直接调 ``run_search``：那会把已加载的多页结果塌回一页、把列表滚回
        顶部（``max_extent = 0``）、并重建全部行控件（实测约 0.9ms/行，200 行 ≈ 180ms）。
        外部变化是「随时发生、用户没有主动动作」，必须是补丁而不是重来：

        - 内容一致的行**复用同一个 ResultItem 对象**——行控件缓存的键含 ``id(item)``
          与行号，复用对象才能让「只有少数行变了」的更新近乎零重绘；
        - 只有 ``total`` 变了（增删发生在已加载区间之外）时**完全不碰 results**，
          状态栏自己会更新，列表零开销；
        - 选中与锚点按**完整路径**迁移：插入/删除会让行号整体偏移，按行号迁移会把
          选中落到别的文件上（外部删掉的选中项则自然从集合里消失）；
        - 不触碰 ``max_extent`` / ``wheel_acc``：列表滚动位置保持不动。
        """
        merged: list[ResultItem] = []
        rows_changed = len(outcome.rows) != len(old)
        for i, row in enumerate(outcome.rows):
            prev = old[i] if i < len(old) else None
            if prev is not None and _row_key(prev) == _row_key(row):
                merged.append(prev)  # 同位置同内容：复用对象，该行控件零重建
            else:
                merged.append(row)
                rows_changed = True

        total_changed = outcome.total != self.state.total

        if rows_changed:
            selected, anchor = _selection_paths(
                old, self.state.selected, self.state.anchor
            )
            # 先算好再整体赋值：中间态不对外可见，避免渲染到「新结果 + 旧选中」
            new_selected, new_anchor = _restore_selection(merged, selected, anchor)
            self.state.results = merged
            self.state.selected = new_selected
            self.state.anchor = new_anchor
        if total_changed:
            self.state.total = outcome.total

    # ------------------------------------------------------------------ 命中卡片展开
    def toggle_matches(self, index: int) -> None:
        """展开 / 收起某条结果的命中卡片（折叠时只显示前 CONTENT_CARD_PREVIEW 张）。

        状态记在「完整路径」上（与选中同一思路）：结果集重排、增量同步原地补丁
        之后，展开的那篇仍然认得出自己。
        """
        if not (0 <= index < len(self.state.results)):
            return
        path = self.state.results[index].full_path
        expanded = set(self.state.expanded_matches)
        if path in expanded:
            expanded.discard(path)
        else:
            expanded.add(path)
        self.state.expanded_matches = expanded

    # ------------------------------------------------------------------ 排序 / 过滤 / 正则
    def on_sort(self, column: str) -> None:
        if column == "run_count":
            return  # 运行次数为本地数据，不参与索引排序
        if self.state.scope == "content" and column not in CONTENT_SORTABLE:
            return
        if self.state.sort_col == column:
            self.state.sort_desc = not self.state.sort_desc
        elif self.state.scope == "content":
            # 内容模式：首次点列按自然序（相关度列首次点 = 最相关在前）
            self.state.sort_col, self.state.sort_desc = column, column == "rel"
        else:
            self.state.sort_col, self.state.sort_desc = column, False
        asyncio.create_task(self.run_search())

    def on_filter(self, field_name: str, value: str) -> None:
        match field_name:
            case "category":
                self.state.category = value
            case "time":
                self.state.time_range = value
            case "size":
                if value == "custom":
                    self.state.size_min, self.state.size_max = "", ""
                    self.state.dialog = DialogKind.SIZE
                    return
                self.state.size_range = value
            case _:
                return
        if self.state.query.strip():
            asyncio.create_task(self.run_search())

    def toggle_regex(self) -> None:
        """切换正则搜索并立即按新模式重查（先取消防抖旧任务，避免刷新竞争/闪烁）。"""
        if self.state.scope == "content":
            self._s.toast("内容搜索按词匹配，不支持正则；请切回「文件名」范围")
            return
        self.state.use_regex = not self.state.use_regex
        self.cancel_pending_debounce()
        if self.state.query.strip():
            asyncio.create_task(self.run_search())

    # ------------------------------------------------------------------ 程序化滚动
    async def scroll_results(
        self, delta: int | None = None, *, row: int | None = None
    ) -> None:
        """结果列表滚动入口：delta = 相对像素（滚轮 / PageUp/Down）；row = 跳到指定行。

        滚轮增量只累计并交给后台滚动泵（本调用立刻返回、不阻塞事件桥）：泵按帧
        节拍把一帧内的多次滚轮合并成一次 ``scroll_to(offset)``，同一时刻只保留
        一个在途调用；``row`` 走绝对跳转，优先于待应用滚轮，键盘导航即时响应。
        """
        if not self.state.results or self._s.scroll is None:
            return
        if row is not None:
            # 把选中行滚到视口中部附近（夹紧到精确滚动上限，由泵执行）
            self._wheel_pending = 0.0
            self._scroll_jump = max(0.0, self.row_offset(row) - 90)
            self._scroll_wake.set()
            self._ensure_scroll_pump()
            return
        if delta:
            self._wheel_pending += float(delta)
            self._scroll_wake.set()
            self._ensure_scroll_pump()

    def _ensure_scroll_pump(self) -> None:
        """确保滚动泵已启动（同一时刻只有一个在途泵）。"""
        task = self._scroll_task
        if task is None or task.done():
            self._scroll_task = asyncio.create_task(self._scroll_pump())

    async def _scroll_pump(self) -> None:
        """串行执行滚动指令：帧合并滚轮、严格夹紧边界、静止后交回真实位置基准。

        为什么必须本地掌握上限（改前先读）：flet 客户端的 ``scroll_to(offset)``
        直接 ``jumpTo``，**不做边界夹紧** —— 越界会先跳到越界像素，再由弹性物理
        缓慢弹回（数百毫秒里持续发 on_scroll），滚轮连发就会与回弹互相打架。
        因此上限不能用客户端上报值（列表追加/首屏时它还是旧值或 Sliver 估算值），
        而用与视图同一套布局常量精确算出（``_max_scroll``），目标严格落在此区间内。
        """
        epoch = self._scroll_epoch
        try:
            while epoch == self._scroll_epoch:
                if self._scroll_jump is not None:
                    offset = self._scroll_jump
                    self._scroll_jump = None
                    if await self._ensure_viewport():
                        target = self._clamp_offset(offset)
                        self._wheel_target = target
                        await self._send_and_pace(target)
                    continue
                if self._wheel_pending:
                    delta = self._wheel_pending
                    self._wheel_pending = 0.0
                    if not await self._ensure_viewport():
                        continue  # 视口未知：放弃这一批，宁可不动也不越界弹动
                    base = (
                        self._wheel_target
                        if self._wheel_target is not None
                        else self._s.wheel_acc
                    )
                    target = self._clamp_offset(base + delta)
                    self._wheel_target = target
                    await self._send_and_pace(target)
                    continue
                # 指令排空：短暂静止等待；新指令可立即唤醒（键盘跳转零等待）
                self._scroll_wake.clear()
                if self._wheel_pending or self._scroll_jump is not None:
                    continue
                try:
                    await asyncio.wait_for(
                        self._scroll_wake.wait(), timeout=WHEEL_SETTLE_SEC
                    )
                except asyncio.TimeoutError:
                    pass
                if epoch != self._scroll_epoch:
                    return
                if self._wheel_pending or self._scroll_jump is not None:
                    continue
                # 真正静止：以最后下达的目标作为下一次滚轮的真实位置基准
                if self._wheel_target is not None:
                    self._s.wheel_acc = self._wheel_target
                self._wheel_target = None
                return
        finally:
            if self._scroll_task is asyncio.current_task():
                self._scroll_task = None

    async def _send_and_pace(self, offset: float) -> None:
        """发一次绝对偏移滚动，并让出一帧，把后续连续滚轮合并进下一拍。"""
        started = time.monotonic()
        target = self._s.scroll
        if target is not None:
            try:
                await target.scroll_to(offset)
            except Exception:  # noqa: BLE001
                pass
        remaining = WHEEL_FRAME_SEC - (time.monotonic() - started)
        if remaining > 0:
            await asyncio.sleep(remaining)

    async def _ensure_viewport(self) -> bool:
        """确保列表视口高度已知；未知时先用一次几乎不可见的偏移探测触发 on_scroll。"""
        if self._max_scroll() >= 0:
            return True
        target = self._s.scroll
        if target is None:
            return False
        base = (
            self._wheel_target
            if self._wheel_target is not None
            else max(0.0, self._s.wheel_acc)
        )
        try:
            await target.scroll_to(base + SCROLL_PROBE_OFFSET)
        except Exception:  # noqa: BLE001
            return False
        if self._max_scroll() >= 0:
            return True
        for _ in range(5):
            await asyncio.sleep(0.01)
            if self._max_scroll() >= 0:
                return True
        return self._max_scroll() >= 0

    async def _reset_scroll_top(self) -> None:
        """新结果集：显式回到顶部，并借极小偏移探测换回视口尺寸。

        flet 的 ListView 替换 controls 不会自动回顶、也不会上报视口；而
        ``scroll_to`` 不做边界夹紧。0.01px 的偏移视觉上不可察觉，却足以触发
        一次 on_scroll 回传 viewport / max_scroll_extent（内容不足一屏时会被客户端
        立刻弹回 0，位移同样可忽略）。
        """
        target = self._s.scroll
        if target is None or not self.state.results:
            return
        try:
            await target.scroll_to(SCROLL_PROBE_OFFSET)
        except Exception:  # noqa: BLE001
            pass

    def _reset_scroll(self) -> None:
        """结果集重置：作废在途滚动指令并把本地滚动基准归零。"""
        self._scroll_epoch += 1
        self._scroll_task = None  # 旧泵在下一拍自行退出（不干扰新泵）
        self._wheel_pending = 0.0
        self._scroll_jump = None
        self._wheel_target = None
        self._s.wheel_acc = 0.0
        self._s.max_extent = 0.0
        self._scroll_wake.set()

    def _content_height(self) -> float:
        """结果列表内容总高（逻辑像素，不含上下内边距；与视图同一套布局常量）。"""
        count = len(self.state.results)
        if count <= 0:
            return 0.0
        if self.state.scope == "content":
            return self._content_offsets()[count]
        return float(count * ROW_HEIGHT)

    def _effective_viewport(self) -> float:
        """列表视口高度：优先用 on_scroll 回报值；窗口缩放后用「页高 - 版面占高」推算。"""
        viewport = self._s.viewport
        chrome = self._chrome_height
        if chrome is not None:
            try:
                _width, page_height = self._s.window.viewport_size()
            except Exception:  # noqa: BLE001
                page_height = 0.0
            if page_height > 0:
                derived = page_height - chrome
                if viewport <= 0 or abs(derived - viewport) > 0.5:
                    return max(0.0, derived)
        return viewport

    def _max_scroll(self) -> float:
        """可滚动到的最大偏移（精确布局值；视口未知回退上报值，仍未知返回 -1）。"""
        viewport = self._effective_viewport()
        if viewport <= 0:
            return self._s.max_extent if self._s.max_extent > 0 else -1.0
        height = self._content_height() + 2.0 * RESULT_LIST_PAD_Y
        return max(0.0, height - viewport)

    def _clamp_offset(self, offset: float) -> float:
        """把绝对偏移夹进 [0, 最大滚动范围]（上限未知时只夹下界）。"""
        value = max(0.0, offset)
        limit = self._max_scroll()
        if limit >= 0:
            value = min(value, limit)
        return value

    def _remember_chrome_metrics(self, viewport: float) -> None:
        """记录页面高度与列表视口之差（窗口缩放后无需等下一条 on_scroll 即可折算视口）。"""
        try:
            _width, page_height = self._s.window.viewport_size()
        except Exception:  # noqa: BLE001
            return
        if page_height > 0 and viewport > 0:
            self._chrome_height = max(0.0, page_height - viewport)

    def row_offset(self, row: int) -> float:
        """第 ``row`` 项顶部的像素偏移（键盘跟随滚动用）。

        文件名模式每行定高（``row * ROW_HEIGHT``）；内容模式每项下方还有命中卡片
        网格，高度随卡片数与展开状态变 —— 用与视图同一套纯函数
        （``content_item_height``）累加，两边永远对得上；结果按输入身份缓存，
        键盘上下移动时是 O(1) 查表。
        """
        if self.state.scope != "content":
            return float(row * ROW_HEIGHT)
        offsets = self._content_offsets()
        if row < 0:
            return 0.0
        return offsets[row] if row < len(offsets) else offsets[-1]

    def _content_offsets(self) -> list[float]:
        """内容模式每项顶部偏移的前缀和（结果集 / 展开集合 / 卡片列数变了才重算）。"""
        rows = self.state.results
        expanded = self.state.expanded_matches
        columns = self.state.card_columns
        if (
            rows is self._offset_rows
            and expanded is self._offset_expanded
            and columns == self._offset_columns
        ):
            return self._offsets
        offsets: list[float] = [0.0]
        total = 0.0
        for item in rows:
            total += content_item_height(
                len(item.matches), item.full_path in expanded, columns
            )
            offsets.append(total)
        self._offset_rows = rows
        self._offset_expanded = expanded
        self._offset_columns = columns
        self._offsets = offsets
        return offsets

    def on_scroll(self, pixels: float, max_extent: float, viewport: float) -> None:
        """列表滚动回调（view 提取滚轮参数后调用）。

        空闲时把真实位置写回 ``wheel_acc``（滚轮泵的基准）；滚轮泵滚动期间以目标
        为准，晚到的旧 on_scroll 不得把累计目标拽回旧位置（否则会周期性丢步）。
        """
        if viewport <= 0:
            viewport = self._s.viewport
        if viewport > 0:
            self._s.viewport = viewport
            self._remember_chrome_metrics(viewport)
        self._s.max_extent = max_extent
        pos = max(0.0, pixels)
        limit = self._max_scroll()
        if limit >= 0:
            pos = min(pos, limit)
        if self._wheel_target is None:
            self._s.wheel_acc = pos
        # 接近底部自动加载下一页（用精确布局上限，避免 Sliver 估算值偏小/偏大）；
        # 在途任务只允许一个，滚动连发时不会堆出一串重复的加载协程。
        load_limit = limit if limit >= 0 else max_extent
        if (
            load_limit > 0
            and not self.no_more_to_load()
            and pos + viewport >= load_limit - 120
        ):
            task = self._load_task
            if task is None or task.done():
                self._load_task = asyncio.create_task(self.load_more())

    # ------------------------------------------------------------------ 回车两步走
    async def submit(self) -> None:
        """搜索框回车：第一次选中「运行次数最大」的结果（无记录则第一个），
        再次回车打开；若已有选中（鼠标点击等）则直接打开。"""
        if not self.state.query.strip():
            return
        # 取消防抖中的旧任务，避免其与回车搜索竞争导致结果被 seq 守卫丢弃
        self.cancel_pending_debounce()
        current = self.current_spec()
        if self.state.searching or not self.state.results or self.state.last_query != current:
            await self.run_search()
        if not self.state.results:
            return
        if self.state.focus == Focus.LIST:
            return  # 列表焦点下回车由页面级键盘事件处理，避免重复打开
        if not self.state.selected:
            best = self._ctx.selection.best_result_index()
            self.state.selected, self.state.anchor = {best}, best
            self._ctx.selection.focus_list()
            asyncio.create_task(self.scroll_results(row=best))
            return
        await self._ctx.actions.open_selected()
