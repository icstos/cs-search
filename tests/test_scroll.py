"""滚动稳定性回归测试 —— 覆盖滚轮桥增量累计与滚动泵的边界 / 节拍 / 竞态。

对应修复：轮播滚动不能持续稳定响应且不流畅。根因与不变量：

1. flet 客户端 ``scroll_to(offset)`` 直接 jumpTo、**不做边界夹紧**：越界会先跳到越界
   像素再被弹性物理缓慢弹回（持续发 on_scroll），滚轮连发与回弹互相打架；
2. 客户端的 ``on_scroll`` 延迟到达，旧位置会覆盖本地累计值，导致周期性丢步；
3. 每次滚轮都逐次 ``await scroll_to`` 并阻塞事件桥，连发滚轮排队、卡顿；
4. 结果追加后客户端上报的最大范围仍是旧值 / Sliver 估算值，按它夹紧会在页边界卡死；
5. 高分辨率滚轮的小数档（<120）四舍五入成 0 又被吞掉 → 滚轮时灵时不灵。
"""

from __future__ import annotations

import asyncio
import os
import sys
import unittest
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path and (_SRC / "csearch").exists():
    sys.path.insert(0, str(_SRC))

import csearch.viewmodel.search as search_mod  # noqa: E402
from csearch.infra.wheel import wheel_pixel_delta  # noqa: E402
from csearch.models.constants import (  # noqa: E402
    RESULT_LIST_PAD_Y,
    ROW_HEIGHT,
    SCROLL_PROBE_OFFSET,
    content_item_height,
)
from csearch.models.entities import MatchCard, QuerySpec, ResultItem  # noqa: E402
from csearch.viewmodel.search import SearchViewModel  # noqa: E402
from csearch.viewmodel.state import AppState  # noqa: E402


def _item(i: int, matches: int = 0) -> ResultItem:
    path = f"C:\\results\\r{i}.txt"
    return ResultItem(
        name=os.path.basename(path),
        path=os.path.dirname(path),
        full_path=path,
        size=1,
        mtime=None,
        is_folder=False,
        ext=".txt",
        size_str="1 B",
        date_str="",
        matches=tuple(MatchCard(1, "a ", "hit", " b") for _ in range(matches)),
    )


class FakeScroll:
    """ScrollTarget 测试替身：记录每次 scroll_to 的绝对偏移。"""

    def __init__(self, on_offset: Callable[[float], None] | None = None) -> None:
        self.offsets: list[float] = []
        self._on_offset = on_offset

    async def scroll_to(self, offset: float) -> None:
        self.offsets.append(offset)
        if self._on_offset is not None:
            self._on_offset(offset)
        await asyncio.sleep(0)


def _make_vm(
    count: int = 100,
    *,
    viewport: float = 300.0,
    page_height: float = 800.0,
    matches: int = 0,
    on_offset: Callable[[float], None] | None = None,
) -> tuple[SearchViewModel, AppState, SimpleNamespace, FakeScroll]:
    state = AppState()
    state.results = [_item(i, matches) for i in range(count)]
    state.total = count
    state.last_query = QuerySpec(keyword="x")
    scroll = FakeScroll(on_offset)
    services = SimpleNamespace(
        wheel_acc=0.0,
        max_extent=0.0,
        viewport=viewport,
        scroll=scroll,
        window=SimpleNamespace(viewport_size=lambda: (1000.0, page_height)),
        search=SimpleNamespace(generation=0),
        content=SimpleNamespace(generation=0),
    )
    ctx = SimpleNamespace(state=state, services=services)
    return SearchViewModel(ctx), state, services, scroll  # type: ignore[arg-type]


# ===================================================================== 滚轮桥像素累计
class WheelPixelDeltaTests(unittest.TestCase):
    def test_full_notch_matches_legacy_step(self) -> None:
        px, rest = wheel_pixel_delta(0.0, 120)
        self.assertEqual(px, -53)  # WM_MOUSEWHEEL 正向 = 内容向上 → 像素为负
        self.assertAlmostEqual(rest, 0.0)
        px, rest = wheel_pixel_delta(0.0, -120)
        self.assertEqual(px, 53)
        self.assertAlmostEqual(rest, 0.0)

    def test_fractional_notches_accumulate_without_loss(self) -> None:
        rest = 0.0
        emitted: list[int] = []
        for _ in range(12):
            px, rest = wheel_pixel_delta(rest, 10)
            emitted.append(px)
        # 12 档 × 10 = 1 个标准档 = -53px：小数不丢、凑整才上报
        self.assertEqual(sum(emitted), -53)
        self.assertTrue(set(emitted) <= {-4, -5})
        self.assertAlmostEqual(rest, 0.0, places=6)
        # 半档（60）两连发合起来正好 -53，不会各自四舍五入丢 0.5px
        first, rest = wheel_pixel_delta(0.0, 60)
        second, rest = wheel_pixel_delta(rest, 60)
        self.assertEqual(first + second, -53)
        self.assertAlmostEqual(rest, 0.0, places=6)

    def test_tiny_deltas_never_vanish_when_accumulated(self) -> None:
        rest = 0.0
        emitted = 0
        for _ in range(1000):
            px, rest = wheel_pixel_delta(rest, 1)
            emitted += px
        # 1000 档 × 1 = 1000/120 档 ≈ -441.67px：整像素 + 余量恰好守住总量
        self.assertEqual(emitted, -441)
        self.assertAlmostEqual(
            emitted + rest, -(1000 * 53 / 120), places=6
        )


# ===================================================================== 精确滚动上限
class MaxScrollTests(unittest.TestCase):
    def test_name_mode_uses_layout_height_padding_and_viewport(self) -> None:
        vm, state, services, _scroll = _make_vm(10, viewport=200.0)
        expected = 10 * ROW_HEIGHT + 2 * RESULT_LIST_PAD_Y - 200.0
        self.assertAlmostEqual(vm._max_scroll(), expected)  # noqa: SLF001
        self.assertEqual(vm._clamp_offset(-50.0), 0.0)  # noqa: SLF001
        self.assertEqual(vm._clamp_offset(99999.0), expected)  # noqa: SLF001

    def test_content_mode_uses_same_card_grid_formula(self) -> None:
        vm, state, services, _scroll = _make_vm(3, viewport=100.0)
        state.scope = "content"
        state.card_columns = 3
        state.results = [_item(0, 0), _item(1, 7), _item(2, 10)]
        state.expanded_matches = {state.results[2].full_path}
        height = sum(
            content_item_height(
                len(item.matches), item.full_path in state.expanded_matches, 3
            )
            for item in state.results
        )
        expected = height + 2 * RESULT_LIST_PAD_Y - 100.0
        self.assertAlmostEqual(vm._max_scroll(), expected)  # noqa: SLF001

    def test_resize_recomputes_viewport_from_chrome(self) -> None:
        vm, state, services, _scroll = _make_vm(50, viewport=300.0, page_height=800.0)
        vm.on_scroll(0.0, 1000.0, 300.0)  # 记录版面占高 = 800 - 300 = 500
        self.assertAlmostEqual(
            vm._max_scroll(), 50 * ROW_HEIGHT + 8 - 300.0  # noqa: SLF001
        )
        services.window = SimpleNamespace(viewport_size=lambda: (1000.0, 900.0))
        # 窗口长高 100 → 视口变成 400，可滚动上限随之减 100（无需等下一次 on_scroll）
        self.assertAlmostEqual(
            vm._max_scroll(), 50 * ROW_HEIGHT + 8 - 400.0  # noqa: SLF001
        )


# ===================================================================== 滚动泵
class ScrollPumpTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._patches = [
            mock.patch.object(search_mod, "WHEEL_FRAME_SEC", 0.02),
            mock.patch.object(search_mod, "WHEEL_SETTLE_SEC", 0.01),
        ]
        for patch in self._patches:
            patch.start()
            self.addCleanup(patch.stop)

    async def test_burst_before_first_frame_is_coalesced_into_one_scroll(self) -> None:
        vm, state, services, scroll = _make_vm(100, viewport=300.0)
        for _ in range(6):
            await vm.scroll_results(53)
        task = vm._scroll_task
        self.assertIsNotNone(task)
        assert task is not None
        await task
        # 同步连发 6 次都在泵第一次运行前累计成一个 318px 目标：一次 IPC 完成
        self.assertEqual(scroll.offsets, [318.0])
        self.assertAlmostEqual(services.wheel_acc, 318.0)

    async def test_continuous_notches_pace_by_frame_and_reach_total(self) -> None:
        vm, state, services, scroll = _make_vm(100, viewport=300.0)
        await vm.scroll_results(53)
        await asyncio.sleep(0.005)  # 第一拍已发出，泵正在帧节拍等待
        for _ in range(4):
            await vm.scroll_results(53)
        task = vm._scroll_task
        assert task is not None
        await task
        self.assertEqual(scroll.offsets[-1], 265.0)  # 5 × 53 一点不丢
        self.assertEqual(scroll.offsets, sorted(scroll.offsets))
        self.assertLess(len(scroll.offsets), 5)  # 帧内合并：调用少于事件数
        self.assertTrue(all(0.0 <= o <= vm._max_scroll() for o in scroll.offsets))  # noqa: SLF001

    async def test_late_stale_on_scroll_cannot_rewind_target(self) -> None:
        vm, state, services, scroll = _make_vm(100, viewport=300.0)
        await vm.scroll_results(53)
        await asyncio.sleep(0.005)  # 已发出 53
        vm.on_scroll(0.0, 0.0, 300.0)  # 客户端晚到的旧位置（0）不得拽回目标
        await vm.scroll_results(53)
        task = vm._scroll_task
        assert task is not None
        await task
        self.assertEqual(scroll.offsets[-1], 106.0)
        self.assertAlmostEqual(services.wheel_acc, 106.0)

    async def test_bottom_clamped_and_next_page_continues_without_stall(self) -> None:
        vm, state, services, scroll = _make_vm(20, viewport=300.0)
        max_old = 20 * ROW_HEIGHT + 8 - 300.0  # 308
        for _ in range(10):  # 530px 远超底部
            await vm.scroll_results(53)
        task = vm._scroll_task
        assert task is not None
        await task
        self.assertEqual(max(scroll.offsets), max_old)  # 严格夹在精确上限，绝不越界回弹
        self.assertAlmostEqual(services.wheel_acc, max_old)

        # 触底加载追加一页：精确上限立刻增长，下一次滚轮直接继续（不被旧上限卡死）
        state.results = state.results + [_item(100 + i) for i in range(20)]
        state.total = 40
        max_new = 40 * ROW_HEIGHT + 8 - 300.0
        await vm.scroll_results(53)
        task = vm._scroll_task
        assert task is not None
        await task
        self.assertAlmostEqual(scroll.offsets[-1], max_old + 53.0)
        self.assertLessEqual(scroll.offsets[-1], max_new)

    async def test_scroll_up_from_top_clamps_to_zero(self) -> None:
        vm, state, services, scroll = _make_vm(50, viewport=300.0)
        for _ in range(3):
            await vm.scroll_results(-53)
        task = vm._scroll_task
        assert task is not None
        await task
        self.assertEqual(scroll.offsets[-1], 0.0)
        self.assertAlmostEqual(services.wheel_acc, 0.0)

    async def test_keyboard_row_jump_cancels_pending_wheel_and_clamps(self) -> None:
        vm, state, services, scroll = _make_vm(100, viewport=300.0)
        await vm.scroll_results(500)  # 待应用滚轮
        await vm.scroll_results(row=10)  # 键盘跳到第 10 行：10*30-90 = 210
        task = vm._scroll_task
        assert task is not None
        await task
        self.assertEqual(scroll.offsets, [210.0])  # 滚轮被取消，跳转立即生效
        self.assertAlmostEqual(services.wheel_acc, 210.0)
        # 末尾行跳转夹紧到精确上限
        await vm.scroll_results(row=99)
        task = vm._scroll_task
        assert task is not None
        await task
        self.assertEqual(scroll.offsets[-1], vm._max_scroll())  # noqa: SLF001

    async def test_unknown_viewport_probes_then_scrolls(self) -> None:
        def on_probe(offset: float) -> None:
            # 模拟客户端收到探测滚动后立即回传 on_scroll（viewport = 300）
            vm.on_scroll(offset, 1000.0, 300.0)

        vm, state, services, scroll = _make_vm(
            100, viewport=0.0, on_offset=on_probe
        )
        await vm.scroll_results(53)
        task = vm._scroll_task
        assert task is not None
        await task
        # 第一次是视口探测（0.01），随后才是真正的滚轮目标（从探测位置继续）
        self.assertAlmostEqual(scroll.offsets[0], SCROLL_PROBE_OFFSET)
        self.assertAlmostEqual(scroll.offsets[-1], SCROLL_PROBE_OFFSET + 53.0, places=3)
        self.assertEqual(services.viewport, 300.0)

    async def test_new_results_probe_resets_top_and_epoch_stops_old_pump(self) -> None:
        vm, state, services, scroll = _make_vm(100, viewport=300.0)
        await vm.scroll_results(53)
        await asyncio.sleep(0.005)
        sent = len(scroll.offsets)
        vm._reset_scroll()  # 新结果集：作废旧泵
        self.assertEqual(services.wheel_acc, 0.0)
        await asyncio.sleep(0.05)
        self.assertEqual(len(scroll.offsets), sent)  # 旧泵静默退出，不再下发
        await vm._reset_scroll_top()  # 新结果集置顶 + 视口探测
        self.assertAlmostEqual(scroll.offsets[-1], SCROLL_PROBE_OFFSET)


# ===================================================================== 翻页追加
def _page_item(i: int) -> ResultItem:
    return _item(10000 + i)


class LoadMoreAppendTests(unittest.IsolatedAsyncioTestCase):
    async def test_load_more_appends_exactly_one_page_without_duplicates(self) -> None:
        vm, state, services, _scroll = _make_vm(200, viewport=300.0)
        state.total = 600
        state.searching = False
        state.loading_more = False

        async def fake_search_page(
            spec: QuerySpec, col: str, desc: bool, offset: int, count: int
        ) -> object:
            _ = (spec, col, desc, count)
            return search_mod.SearchOutcome(
                rows=[_page_item(offset + i) for i in range(200)], total=600
            )

        services.search.search_page = fake_search_page
        with mock.patch.object(search_mod, "CHUNK_RENDER_GAP", 0.0):
            await vm.load_more()
        self.assertEqual(len(state.results), 400)
        self.assertEqual(len({r.full_path for r in state.results}), 400)  # 无重复行
        self.assertEqual([r.full_path for r in state.results[:200]], [
            f"C:\\results\\r{i}.txt" for i in range(200)
        ])
        self.assertEqual(state.results[200].full_path, "C:\\results\\r10200.txt")
        self.assertEqual(state.results[399].full_path, "C:\\results\\r10399.txt")
        self.assertFalse(state.loading_more)
class ScrollAnnotationTests(unittest.TestCase):
    def test_public_scroll_helpers_have_annotations(self) -> None:
        self.assertIsNotNone(SearchViewModel.scroll_results.__annotations__)
        self.assertIn("return", SearchViewModel.scroll_results.__annotations__)
        self.assertIn("return", SearchViewModel.on_scroll.__annotations__)
        self.assertIn("return", wheel_pixel_delta.__annotations__)


if __name__ == "__main__":
    unittest.main()