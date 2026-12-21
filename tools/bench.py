"""可复算的性能基准（仅标准库 + 项目代码，无需管理员权限、不碰真实索引）。

用途：把「索引构建 / 落盘 / 加载 / 各类查询 / 分页 / 内容倒排 / 命中卡片」的
耗时放进同一张表，改动热路径后重跑一遍即可对比（数据是固定随机种子生成的
合成索引，与机器上的真实文件无关，只用于相对比较）。

运行::

    python tools/bench.py            # 默认 20 万条合成条目 / 每项取 5 次中位数
    python tools/bench.py 600000     # 指定条目数

输出示例（字段：场景 / 中位耗时 / 命中或条数）::

    场景                                    中位 ms        命中
    from_scan（构建 + 建目录表）            ...
    save（压 payload + 名字前缀编码 + 写盘） ...
    load（binfmt.load + from_payload）      ...
    ...
"""

from __future__ import annotations

import os
import random
import shutil
import statistics
import sys
import tempfile
import time
import unicodedata
from collections.abc import Callable
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1] / "src"
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from csearch.infra.content import store, tokenizer  # noqa: E402
from csearch.infra.content.index import ContentIndex, make_stamp  # noqa: E402
from csearch.infra.content.snippets import find_matches  # noqa: E402
from csearch.infra.mftidx import binfmt  # noqa: E402
from csearch.infra.mftidx.mft import FLAG_DIR, ROOT_FRN, MftScan  # noqa: E402
from csearch.infra.mftidx.volume import VolumeIndex  # noqa: E402
from csearch.models.entities import QuerySpec  # noqa: E402

VOLUME_ROOT = "C:\\"


def _scan(total_files: int, *, seed: int = 42) -> MftScan:
    """合成一份 NTFS 风格扫描结果（目录树 + 词表化文件名 + 体积 / 日期码）。"""
    rng = random.Random(seed)
    scan = MftScan()

    def add(frn: int, parent: int, name: str, *, is_dir: bool, size: int, mtime: int) -> None:
        scan.names.append(name)
        scan.frn.append(frn)
        scan.parent.append(parent)
        scan.size.append(size)
        scan.mtime.append(mtime)
        scan.flags.append(FLAG_DIR if is_dir else 0)

    # 200 个目录（二级）：C:\dirNNN\subNNN
    dirs: list[int] = []
    for i in range(100):
        add(1000 + i, ROOT_FRN, f"common-folder-{i:03d}", is_dir=True, size=0, mtime=1)
        dirs.append(1000 + i)
    for i in range(100):
        add(2000 + i, dirs[i % 100], f"annual-budget-{i:03d}", is_dir=True, size=0, mtime=1)
        dirs.append(2000 + i)

    words = ("report", "annual", "budget", "system", "driver", "module", "readme", "中文文档")
    exts = (".txt", ".md", ".log", ".xlsx", ".dll", ".bin")
    for i in range(total_files):
        frn = 1_000_000 + i
        parent = dirs[rng.randrange(len(dirs))] if dirs else ROOT_FRN
        word = words[i % len(words)]
        ext = exts[i % len(exts)]
        name = f"{word}-{i:06d}{ext}"
        add(frn, parent, name, is_dir=False, size=rng.randrange(1 << 30), mtime=rng.randrange(1, 1 << 24))
    return scan


def _spec(keyword: str) -> QuerySpec:
    return QuerySpec(keyword=keyword, scope="name")


def _timed(label: str, fn: Callable[[], object], *, repeats: int = 5) -> tuple[str, float, str]:
    """跑 ``repeats`` 次取中位数（每次调用 ``fn`` 自己负责让缓存失效）。"""
    durations: list[float] = []
    hits = ""
    for _ in range(repeats):
        started = time.perf_counter()
        result = fn()
        durations.append((time.perf_counter() - started) * 1000.0)
        hits = "" if result is None else str(result)
    return label, statistics.median(durations), hits


def run(total_files: int) -> list[tuple[str, float, str]]:
    """构建合成索引并测量全部基准项，返回 ``[(场景, 中位毫秒, 命中/条数)]``。"""
    rows: list[tuple[str, float, str]] = []
    scan = _scan(total_files)

    holder: dict[str, VolumeIndex] = {}
    rows.append(
        _timed(
            "from_scan（构建 + 建目录表）",
            lambda: _build(scan, holder),
            repeats=3,
        )
    )
    index = holder["index"]
    tmp = tempfile.mkdtemp(prefix="csearch-bench-")
    try:
        index_path = os.path.join(tmp, "bench.csidx")
        rows.append(
            _timed("save（压列 + 名字前缀编码 + 写盘）", lambda: index.save(index_path), repeats=3)
        )
        payload_box: dict[str, binfmt.IndexPayload] = {}

        def _load() -> int:
            payload = binfmt.load(index_path)
            assert payload is not None
            payload_box["payload"] = payload
            loaded = VolumeIndex.from_payload(VOLUME_ROOT, payload)
            return loaded.count

        rows.append(_timed("load（binfmt.load + from_payload）", _load, repeats=3))

        now = time.time()

        def _query(keyword: str) -> Callable[[], int]:
            spec = _spec(keyword)

            def run_once() -> int:
                index._version += 1  # noqa: SLF001 —— 强制无效命中缓存，测冷查询
                hits = index.match(spec, now)
                return 0 if hits is None else len(hits)

            return run_once

        rows.append(_timed("查询 · 前缀 report*", _query("report*")))
        rows.append(_timed("查询 · 精确 \"report-000000.txt\"", _query('"report-000000.txt"')))
        rows.append(_timed("查询 · 子串 annual（密集命中）", _query("annual")))
        rows.append(_timed("查询 · 多词 annual budget", _query("annual budget")))

        # 命中集缓存后翻页（按名称序：直接切片）
        hits = index.match(_spec("annual"), now)
        assert hits is not None
        rows.append(
            _timed(
                "翻页 · 名称升序 offset=0 count=200",
                lambda: len(index.page(hits, "name", False, 0, 200)["slots"]),
                repeats=20,
            )
        )
        rows.append(
            _timed(
                "翻页 · 名称降序 offset=0 count=200",
                lambda: len(index.page(hits, "name", True, 0, 200)["slots"]),
                repeats=20,
            )
        )
        index._perm.clear()  # noqa: SLF001
        index._page_cache.clear()  # noqa: SLF001

        def _size_page() -> int:
            index._page_cache.clear()  # noqa: SLF001 —— 测每次重排的冷成本
            return len(index.page(hits, "size", True, 0, 200)["slots"])

        rows.append(_timed("翻页 · 按大小降序（含重排）", _size_page, repeats=3))

        # ---- 内容倒排 + 命中卡片
        rng = random.Random(7)
        tokens = [f"term{i:04d}" for i in range(2000)]
        docs = [
            {t: rng.randrange(1, 16) for t in rng.sample(tokens, 80)}
            for _ in range(2000)
        ]
        content = ContentIndex(VOLUME_ROOT, 1)

        def _fill_content() -> int:
            content.clear()
            for i, doc in enumerate(docs):
                content.add(1_000_000 + i, make_stamp(1000, i), doc)
            return content.doc_count

        rows.append(_timed("内容 · 写入 2000 篇倒排", _fill_content, repeats=3))
        groups = tokenizer.parse_query("term0001 term0002")
        rows.append(
            _timed("内容 · 倒排求交（两词 AND）", lambda: len(content.match(groups)), repeats=10)
        )
        content_path = os.path.join(tmp, "bench.csctx")
        rows.append(_timed("内容 · .csctx 落盘", lambda: store.save(content_path, content), repeats=3))

        def _load_content() -> int:
            loaded = store.load(content_path, VOLUME_ROOT)
            return 0 if loaded is None else loaded.doc_count

        rows.append(_timed("内容 · .csctx 加载", _load_content, repeats=3))
        text = "\n".join(f"line {i}: annual budget report needle term0001" for i in range(4000))
        rows.append(
            _timed(
                "内容 · 命中卡片（4000 行 / 200 张封顶）",
                lambda: len(find_matches(text, ["needle"])),
                repeats=5,
            )
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return rows


def _build(scan: MftScan, holder: dict[str, VolumeIndex]) -> int:
    """构建一次索引并放进 ``holder``（供后续基准项复用）；返回条目数。"""
    index = VolumeIndex.from_scan(
        VOLUME_ROOT, scan, serial=1, journal_id=1, next_usn=0, progress=None
    )
    holder["index"] = index
    return index.count


def _pad(text: str, width: int, *, right: bool = False) -> str:
    """按终端显示宽度补空格（中文等全角字符占 2 列，保证各列对齐）。"""
    used = sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)
    fill = " " * max(0, width - used)
    return fill + text if right else text + fill


def _print_table(rows: list[tuple[str, float, str]]) -> None:
    print(_pad("场景", 40) + _pad("中位 ms", 12, right=True) + _pad("结果 / 计数", 16, right=True))
    print("-" * 68)
    for label, ms, hits in rows:
        print(
            _pad(label, 40)
            + _pad(f"{ms:.2f}", 12, right=True)
            + _pad(hits, 16, right=True)
        )


def main(argv: list[str]) -> int:
    total = int(argv[1]) if len(argv) > 1 else 200_000
    print(f"合成索引 {total:,} 条（随机种子固定，仅用于相对比较；中位数）")
    _print_table(run(total))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))