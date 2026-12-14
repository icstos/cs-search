"""毫秒级检索库：把 pnqi 的 NTFS 索引镜像成 FTS5 派生库。

为什么需要这一层（改前先读，实测数据基于 278 万条目合成索引）：

``pnqi`` 的源索引只有 ``entries(path_norm)`` 一条路径字段，``LIKE '%kw%'``
全表扫描要 160~430ms，而且它按 ``tree_size`` 排序、没有 offset，无法支撑
「输入即回显 + 表头四列排序 + 滚动分页」。

本模块的做法（下述耗时均为 280 万条目、命中 34.7 万的实测值）：

1. **FTS5 trigram** 负责子串筛选：计数约 40ms（每个条件只算一次，按 generation 缓存）、
   取 200 条约 0.3ms；
2. **docid = 名称序 rank**（间隔 ``RANK_GAP``）：把「按名称排序」变成
   ``ORDER BY rowid``，首屏 200 条 **1.0~1.3ms**；新文件取前后 rank 的中点，
   FTS 的 rowid 与名称序因此始终一致；
3. **按列排序**（大小/时间/路径）先取命中集进连接级临时表（约 90ms，同条件换列/翻页
   复用），再从排序索引顺序扫、命中即停（**1.4~22ms**）；命中稀疏时退回「只排命中集」。
   细节见 ``search`` / ``_sorted_page`` / ``ORDERED_SCAN_SLACK``；
4. 只读连接 + WAL + 自动提交：查询不碰源索引、不需要管理员；源索引的 USN 增量由
   ``sync()`` 写回本库（写时读不阻塞）。**统计一律走 ``_scalar`` / ``_row``**：
   留下未收尾的语句会把只读连接钉在旧快照上，同步进来的变更就永远看不见。

本模块不依赖 UI / service，可直接在进程内构造测试数据验证
（``.workbuddy/probe/store_semantics_test.py``，34 项断言）。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from csearch.models.constants import (
    CATEGORY_EXTS,
    FTS_MIN_TOKEN,
    MAX_LOADED,
    ORDERED_SCAN_SLACK,
    RANK_GAP,
    SEARCH_INDEX_SCHEMA,
)
from csearch.models.entities import QuerySpec, ResultItem, SearchOutcome

#: 进度回调：(阶段, 当前, 总数, 说明)。阶段取值见各调用处。
ProgressFn = Callable[[str, int, int | None, str], None]

_UNKNOWN = 0xFFFFFFFFFFFFFFFF
_EXT_SPLIT = re.compile(r"(?i)(\.[^.\\/]+)$")


@dataclass(frozen=True)
class VolumeSource:
    """一个可读取的 pnqi 源索引。"""

    root: str  # "C:\\"
    index_path: str


@dataclass(frozen=True)
class SourceMeta:
    """源索引的关键元数据（用于判断检索库是否需要重建/增量同步）。"""

    volume_root: str
    journal_id: str
    volume_serial: str
    indexed_usn: int
    entry_count: int
    root_path: str


def _now_ns() -> int:
    return time.time_ns()


def _row(conn: sqlite3.Connection, sql: str, params: Iterable[Any] = ()):
    """执行一条查询并**立刻收尾**（取一行后 close）。

    为什么必须 close：``CONNECT.fetchone()`` 不会把语句跑到 DONE，SQLite 也就不会
    结束这条隐式读事务 —— 只读连接会一直拎着旧快照，增量同步写进去的变更永远看不见
    （实测：库里已有 NewArrival.txt，搜索仍是 0 条）。``close()`` 会 finalize 语句，
    释放快照，下一次查询就能看到最新提交。
    """
    cur = conn.execute(sql, params)
    try:
        return cur.fetchone()
    finally:
        cur.close()


def _scalar(conn: sqlite3.Connection, sql: str, params: Iterable[Any] = ()) -> Any:
    row = _row(conn, sql, params)
    return None if row is None else row[0]


def split_entry_path(path: str, name: str, volume_root: str) -> tuple[str, str]:
    """把 pnqi 的完整路径拆成 (目录, 名称)。根条目特殊处理。

    pnqi 的根条目 ``path == "C:\\"``、``name`` 是卷标（如 "Windows"），此时目录记为
    ``C:``，完整路径再拼回 ``C:\\`` —— 否则会出现 ``C:\\Windows`` 这种假路径。
    """
    path = path.rstrip("\\") if len(path) > 3 else path
    if name:
        suffix = "\\" + name
        if path.casefold().endswith(suffix.casefold()):
            return path[: -len(suffix)] or volume_root[:2], name
    root = volume_root.rstrip("\\")
    if path.casefold() == root.casefold():
        return volume_root[:2], name
    parent = os.path.dirname(path)
    return (parent or volume_root[:2]), name


def _ext_of(name: str) -> str:
    match = _EXT_SPLIT.search(name)
    return match.group(1).casefold() if match else ""


def _to_dt(mtime_ns: int) -> datetime | None:
    if not mtime_ns or mtime_ns == _UNKNOWN:
        return None
    try:
        return datetime.fromtimestamp(mtime_ns / 1_000_000_000.0)
    except (OverflowError, OSError, ValueError):
        return None


def fmt_dt(dt: datetime | None) -> str:
    return dt.strftime("%Y-%m-%d %H:%M") if dt else ""


def human_size(size: int | None) -> str:
    """字节数 → 人类可读体积。"""
    if size is None:
        return ""
    if size < 1024:
        return f"{size} B"
    value = float(size)
    for unit in ("KB", "MB", "GB", "TB"):
        value /= 1024.0
        if value < 1024:
            return f"{value:.1f} {unit}"
    return f"{value:.1f} PB"


class SearchStore:
    """FTS5 检索库：构建 / 增量同步 / 查询。"""

    def __init__(self, path: str) -> None:
        self.path = path
        self._write_lock = threading.Lock()
        self._reader_lock = threading.Lock()
        self._readers: dict[int, sqlite3.Connection] = {}
        self._count_lock = threading.Lock()
        self._count_cache: dict[tuple, int] = {}
        self._last_full_check = 0.0
        self._generation = 0
        #: (generation, 条目数)：全库行数缓存，避免每次排序查询都 COUNT 一次
        self._docs_total_cache: tuple[int, int] | None = None
        #: 连接 → 上一次灌进临时表的「命中集签名」，同条件翻页/换排序列可复用
        self._mat_sig: dict[int, tuple[str, tuple[Any, ...], int]] = {}
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self._ensure_wal()

    def _ensure_wal(self) -> None:
        """把库切到 WAL（幂等）。

        必须在**任何只读连接出现之前**做：Windows 上已有读者时切 journal 模式会
        报 ``database is locked``；而增量同步（写）要能和查询（读）并行，也只能靠
        WAL。构建结束时文件是 DELETE 模式，所以建库后、下次启动时各调一次。
        """
        if not os.path.exists(self.path):
            return
        try:
            conn = sqlite3.connect(self.path, check_same_thread=False)
            try:
                conn.execute("PRAGMA journal_mode = WAL")
            finally:
                conn.close()
        except sqlite3.Error:
            pass  # 只读目录 / 被占用：读路径不受影响，写路径会自行降级

    # ------------------------------------------------------------------ 连接
    def _connect(self, readonly: bool = True) -> sqlite3.Connection:
        if readonly:
            uri = "file:" + self.path.replace("\\", "/") + "?mode=ro"
            conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
            # 自动提交：查询连接上也会跑临时表的 INSERT（_materialize）。默认的隐式
            # BEGIN 会一直开着，只读连接就被钉在旧快照里，同步进来的变更永远看不见。
            conn.isolation_level = None
        else:
            conn = sqlite3.connect(self.path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.execute("PRAGMA cache_size = -262144")  # 256MB
        conn.execute("PRAGMA mmap_size = 1073741824")
        if not readonly:
            try:
                conn.execute("PRAGMA journal_mode = WAL")
            except sqlite3.Error:
                pass  # 已有读者时无法切换模式，继续用当前模式写（可能短暂阻塞读）
            conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    def _reader(self) -> sqlite3.Connection:
        """每线程一个只读连接（查询走线程池，连接不能跨线程共享）。"""
        thread_id = threading.get_ident()
        with self._reader_lock:
            conn = self._readers.get(thread_id)
            if conn is None:
                conn = self._connect(readonly=True)
                self._readers[thread_id] = conn
            return conn

    def close_readers(self) -> None:
        """关闭全部只读连接（Windows 上替换索引文件前必须先释放句柄）。"""
        with self._reader_lock:
            for conn in self._readers.values():
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            self._readers.clear()
            self._mat_sig.clear()

    @property
    def generation(self) -> int:
        return self._generation

    def _bump_generation(self) -> None:
        self._generation += 1
        with self._count_lock:
            self._count_cache.clear()

    def exists(self) -> bool:
        return os.path.exists(self.path)

    # ------------------------------------------------------------------ 元数据
    def meta(self) -> dict[str, str]:
        if not self.exists():
            return {}
        try:
            conn = self._connect(readonly=True)
            try:
                rows = conn.execute("SELECT k, v FROM meta").fetchall()
                return {r["k"]: r["v"] for r in rows}
            finally:
                conn.close()
        except sqlite3.Error:
            return {}

    def is_compatible(self, sources: Iterable[VolumeSource]) -> bool:
        meta = self.meta()
        if meta.get("schema") != str(SEARCH_INDEX_SCHEMA):
            return False
        try:
            known = set(json.loads(meta.get("volumes", "[]")))
        except (ValueError, TypeError):
            return False
        if {s.root.upper() for s in sources} != known:
            return False
        # 没有逐卷水位（旧版/中断构建）时无法安全增量：交给上层全量重建
        return all(
            f"usn:{s.root.upper()}" in meta and f"journal:{s.root.upper()}" in meta
            for s in sources
        )

    def is_current(self, sources: Iterable[VolumeSource]) -> bool:
        """检索库的水位是否与源索引一致（不一致说明需要全量重建）。"""
        meta = self.meta()
        for source in sources:
            smeta = read_source_meta(source.index_path)
            if smeta is None:
                continue
            key = source.root.upper()
            if (
                meta.get(f"journal:{key}") != smeta.journal_id
                or meta.get(f"serial:{key}") != smeta.volume_serial
                or int(meta.get(f"usn:{key}", "-1")) > smeta.indexed_usn
            ):
                return False
        return True

    # ------------------------------------------------------------------ 构建
    def build(
        self,
        sources: list[VolumeSource],
        *,
        progress: ProgressFn | None = None,
        cancel: threading.Event | None = None,
    ) -> None:
        """从源索引全量重建（临时文件写入，完成后原子替换）。"""
        tmp = self.path + ".tmp"
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(tmp + suffix)
            except OSError:
                pass
        conn = sqlite3.connect(tmp, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode = DELETE")
            conn.execute("PRAGMA synchronous = OFF")
            conn.execute("PRAGMA temp_store = MEMORY")
            conn.execute("PRAGMA cache_size = -262144")
            self._create_schema(conn)
            staging = 0
            for source in sources:
                if cancel is not None and cancel.is_set():
                    raise _Cancelled
                staging += self._stage_volume(conn, source, progress, cancel)
            self._report(progress, "rank", 0, staging, "按名称排序并分配 rank")
            conn.execute(
                f"""
                INSERT INTO docs(
                    docid, vol, frn, name, dir, name_fold, dir_fold,
                    is_dir, size, tree_size, mtime_ns, ext
                )
                SELECT rn * {RANK_GAP}, vol, frn, name, dir, name_fold, dir_fold,
                       is_dir, size, tree_size, mtime_ns, ext
                FROM (
                    SELECT ROW_NUMBER() OVER (
                        ORDER BY name_fold ASC, dir_fold ASC, vol ASC, frn ASC
                    ) AS rn, *
                    FROM staging
                )
                """
            )
            conn.execute("DROP TABLE staging")
            total = _scalar(conn, "SELECT COUNT(*) FROM docs")
            self._report(progress, "fts", 0, total, "构建全文索引")
            self._build_fts(conn, total, progress, cancel)
            self._report(progress, "index", 0, total, "建立检索索引")
            self._create_indexes(conn)
            self._write_meta(conn, sources, total)
            conn.commit()
            conn.execute("PRAGMA optimize")
            self._report(progress, "done", total, total, "检索库就绪")
        finally:
            conn.close()
        # 原子替换：先释放只读句柄（Windows 不允许替换被打开的文件），再换上新库
        self.close_readers()
        for suffix in ("-wal", "-shm"):
            try:
                os.remove(self.path + suffix)
            except OSError:
                pass
        os.replace(tmp, self.path)
        self._ensure_wal()
        self._last_full_check = time.monotonic()
        self._bump_generation()

    @staticmethod
    def _create_indexes(conn: sqlite3.Connection) -> None:
        """全量构建末尾再建索引：先灌数据再建，比边插边维护树快一个数量级。

        ``docs_name_fold`` / ``docs_vol_frn`` 服务增量同步的查找；``docs_size_key`` /
        ``docs_mtime`` / ``docs_path_order`` 让按列排序走索引顺序扫描（见
        ``_ordered_scan``）；``docs_ext`` 让分类过滤的 COUNT 不用全表扫描。
        """
        conn.executescript(
            """
            CREATE UNIQUE INDEX docs_vol_frn ON docs(vol, frn);
            CREATE INDEX docs_name_fold ON docs(name_fold);
            CREATE INDEX docs_size_key ON docs(
                (CASE WHEN is_dir = 1 THEN tree_size ELSE size END)
            );
            CREATE INDEX docs_mtime ON docs(mtime_ns);
            CREATE INDEX docs_path_order ON docs(dir_fold, name_fold);
            CREATE INDEX docs_ext ON docs(is_dir, ext);
            """
        )

    @staticmethod
    def _create_schema(conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE meta (
                k TEXT PRIMARY KEY,
                v TEXT NOT NULL
            );
            CREATE TABLE docs (
                docid INTEGER PRIMARY KEY,
                vol TEXT NOT NULL,
                frn TEXT NOT NULL,
                name TEXT NOT NULL,
                dir TEXT NOT NULL,
                name_fold TEXT NOT NULL,
                dir_fold TEXT NOT NULL,
                is_dir INTEGER NOT NULL,
                size INTEGER NOT NULL,
                tree_size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                ext TEXT NOT NULL
            );
            CREATE VIRTUAL TABLE fts USING fts5(
                name_fold, dir_fold,
                content='docs', content_rowid='docid', tokenize='trigram'
            );
            CREATE TABLE staging (
                vol TEXT NOT NULL,
                frn TEXT NOT NULL,
                name TEXT NOT NULL,
                dir TEXT NOT NULL,
                name_fold TEXT NOT NULL,
                dir_fold TEXT NOT NULL,
                is_dir INTEGER NOT NULL,
                size INTEGER NOT NULL,
                tree_size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                ext TEXT NOT NULL
            );
            """
        )

    def _stage_volume(
        self,
        conn: sqlite3.Connection,
        source: VolumeSource,
        progress: ProgressFn | None,
        cancel: threading.Event | None,
    ) -> int:
        src = sqlite3.connect(
            "file:" + source.index_path.replace("\\", "/") + "?mode=ro", uri=True
        )
        src.row_factory = sqlite3.Row
        try:
            total = int(_scalar(src, "SELECT COUNT(*) FROM entries") or 0)
            rows = src.execute(
                "SELECT frn, name, path, is_dir, size, tree_size, mtime_ns FROM entries"
            )
            batch: list[tuple[Any, ...]] = []
            count = 0
            volume_key = source.root.rstrip("\\").casefold()
            for row in rows:
                if cancel is not None and cancel.is_set():
                    raise _Cancelled
                # 卷根条目（name == "C:\\"）不是可打开的文件，跳过
                if row["path"].rstrip("\\").casefold() == volume_key:
                    continue
                name = row["name"]
                dir_path, name = split_entry_path(row["path"], name, source.root)
                batch.append(
                    (
                        source.root,
                        row["frn"],
                        name,
                        dir_path,
                        name.casefold(),
                        dir_path.casefold(),
                        1 if row["is_dir"] else 0,
                        int(row["size"]),
                        int(row["tree_size"]),
                        int(row["mtime_ns"]),
                        _ext_of(name),
                    )
                )
                count += 1
                if len(batch) >= 20000:
                    conn.executemany(
                        "INSERT INTO staging VALUES (?,?,?,?,?,?,?,?,?,?,?)", batch
                    )
                    batch.clear()
                    self._report(progress, "scan", count, total, f"读取 {count:,} 条")
            if batch:
                conn.executemany(
                    "INSERT INTO staging VALUES (?,?,?,?,?,?,?,?,?,?,?)", batch
                )
            conn.commit()
            self._report(progress, "scan", count, total, f"读取 {count:,} 条")
            return count
        finally:
            src.close()

    def _build_fts(
        self,
        conn: sqlite3.Connection,
        total: int,
        progress: ProgressFn | None,
        cancel: threading.Event | None,
        chunk: int = 50000,
    ) -> None:
        last = 0
        done = 0
        while True:
            if cancel is not None and cancel.is_set():
                raise _Cancelled
            rows = conn.execute(
                "SELECT docid, name_fold, dir_fold FROM docs WHERE docid > ? "
                "ORDER BY docid LIMIT ?",
                (last, chunk),
            ).fetchall()
            if not rows:
                break
            conn.executemany(
                "INSERT INTO fts(rowid, name_fold, dir_fold) VALUES (?,?,?)",
                [(r["docid"], r["name_fold"], r["dir_fold"]) for r in rows],
            )
            conn.commit()
            last = rows[-1]["docid"]
            done += len(rows)
            self._report(progress, "fts", done, total, f"构建全文索引 {done:,}/{total:,}")

    def _write_meta(
        self, conn: sqlite3.Connection, sources: list[VolumeSource], total: int
    ) -> None:
        meta = {
            "schema": str(SEARCH_INDEX_SCHEMA),
            "volumes": json.dumps(sorted(s.root.upper() for s in sources)),
            "built_at": str(_now_ns()),
            "doc_count": str(total),
        }
        for source in sources:
            smeta = read_source_meta(source.index_path)
            if smeta is not None:
                meta[f"usn:{source.root.upper()}"] = str(smeta.indexed_usn)
                meta[f"journal:{source.root.upper()}"] = smeta.journal_id
                meta[f"serial:{source.root.upper()}"] = smeta.volume_serial
                meta[f"count:{source.root.upper()}"] = str(smeta.entry_count)
        conn.executemany(
            "INSERT OR REPLACE INTO meta(k, v) VALUES (?, ?)", list(meta.items())
        )

    # ------------------------------------------------------------------ 增量同步
    def sync(
        self,
        sources: list[VolumeSource],
        *,
        progress: ProgressFn | None = None,
        allow_write: bool = True,
    ) -> bool:
        """把源索引的新变更合并进检索库；返回是否有内容变化。

        结构化不一致（新增卷 / journal 重建 / 序列号变化）交给上层全量重建。
        """
        if not self.exists() or not self.is_compatible(sources):
            return False
        if not allow_write:
            return False
        changed = False
        with self._write_lock:
            conn = self._connect(readonly=False)
            try:
                meta = {
                    r["k"]: r["v"] for r in conn.execute("SELECT k, v FROM meta")
                }
                for source in sources:
                    key = source.root.upper()
                    smeta = read_source_meta(source.index_path)
                    if smeta is None:
                        continue
                    if (
                        meta.get(f"journal:{key}") != smeta.journal_id
                        or meta.get(f"serial:{key}") != smeta.volume_serial
                        or int(meta.get(f"usn:{key}", "-1")) > smeta.indexed_usn
                    ):
                        return False  # 需要全量重建
                    usn = int(meta.get(f"usn:{key}", "0"))
                    if usn >= smeta.indexed_usn:
                        if int(meta.get(f"count:{key}", "0")) != smeta.entry_count:
                            changed |= self._drop_missing(conn, source, progress)
                            self._set_meta(conn, f"count:{key}", smeta.entry_count)
                        continue
                    changed |= self._apply_changes(conn, source, key, usn, smeta, progress)
                # 删除+新建同计数（rename 之外）不会触发计数差，USN 里也看不到已删行；
                # 每 10 分钟做一次全量 frn 反连接兜底，清理这类幽灵行。
                if changed and time.monotonic() - self._last_full_check > 600:
                    self._last_full_check = time.monotonic()
                    for source in sources:
                        changed |= self._drop_missing(conn, source, progress)
                if changed:
                    total = int(_scalar(conn, "SELECT COUNT(*) FROM docs") or 0)
                    self._set_meta(conn, "doc_count", total)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        if changed:
            self._bump_generation()
        return changed

    def _apply_changes(
        self,
        conn: sqlite3.Connection,
        source: VolumeSource,
        key: str,
        last_usn: int,
        smeta: SourceMeta,
        progress: ProgressFn | None,
    ) -> bool:
        src = sqlite3.connect(
            "file:" + source.index_path.replace("\\", "/") + "?mode=ro", uri=True
        )
        src.row_factory = sqlite3.Row
        applied = 0
        try:
            rows = src.execute(
                "SELECT frn, name, path, is_dir, size, tree_size, mtime_ns "
                "FROM entries WHERE usn > ? ORDER BY usn",
                (last_usn,),
            ).fetchall()
            volume_key = source.root.rstrip("\\").casefold()
            for row in rows:
                if row["path"].rstrip("\\").casefold() == volume_key:
                    continue
                name = row["name"]
                dir_path, name = split_entry_path(row["path"], name, source.root)
                self._upsert(
                    conn,
                    key,
                    str(row["frn"]),
                    name,
                    dir_path,
                    1 if row["is_dir"] else 0,
                    int(row["size"]),
                    int(row["tree_size"]),
                    int(row["mtime_ns"]),
                )
                applied += 1
                if applied % 200 == 0:
                    self._report(progress, "sync", applied, len(rows), "同步变更")
            removed = False
            # 删除：改名/新建只改 usn，不会减少条目数；计数不符才做 frn 反连接。
            if self._count_docs(conn, key) != smeta.entry_count:
                removed = self._drop_missing(conn, source, progress)
            self._set_meta(conn, f"usn:{key}", smeta.indexed_usn)
            self._set_meta(conn, f"count:{key}", smeta.entry_count)
        finally:
            src.close()
        return applied > 0 or removed

    def _drop_missing(
        self,
        conn: sqlite3.Connection,
        source: VolumeSource,
        progress: ProgressFn | None,
    ) -> bool:
        """删除源索引里已经不存在的条目（frn 反连接，只在计数不符时跑）。

        用临时表装 frn 集合，让 SQLite 做反连接：2.8M 个 frn 若全部读进 Python set
        要额外占约 200MB，而这条路径每个变更批次都可能走到。
        """
        key = source.root.upper()
        src = sqlite3.connect(
            "file:" + source.index_path.replace("\\", "/") + "?mode=ro", uri=True
        )
        conn.execute("DROP TABLE IF EXISTS temp.alive_frn")
        conn.execute("CREATE TEMP TABLE alive_frn(frn TEXT PRIMARY KEY)")
        try:
            batch: list[tuple[str]] = []
            for row in src.execute("SELECT frn FROM entries"):
                batch.append((str(row[0]),))
                if len(batch) >= 20000:
                    conn.executemany("INSERT OR IGNORE INTO alive_frn VALUES (?)", batch)
                    batch.clear()
            if batch:
                conn.executemany("INSERT OR IGNORE INTO alive_frn VALUES (?)", batch)
            stale = conn.execute(
                "SELECT docid, name_fold, dir_fold FROM docs "
                "WHERE vol = ? AND frn NOT IN (SELECT frn FROM alive_frn)",
                (key,),
            ).fetchall()
        finally:
            src.close()
            conn.execute("DROP TABLE IF EXISTS temp.alive_frn")
        for row in stale:
            self._fts_delete(conn, int(row["docid"]), row["name_fold"], row["dir_fold"])
            conn.execute("DELETE FROM docs WHERE docid = ?", (int(row["docid"]),))
        if stale:
            self._report(progress, "sync", len(stale), len(stale), "移除已删除条目")
        return bool(stale)

    def _upsert(
        self,
        conn: sqlite3.Connection,
        vol: str,
        frn: str,
        name: str,
        dir_path: str,
        is_dir: int,
        size: int,
        tree_size: int,
        mtime_ns: int,
    ) -> None:
        name_fold = name.casefold()
        dir_fold = dir_path.casefold()
        ext = _ext_of(name)
        row = _row(
            conn,
            "SELECT docid, name_fold, dir_fold FROM docs WHERE vol = ? AND frn = ?",
            (vol, frn),
        )
        if row is None:
            docid = self._alloc_docid(conn, name_fold, dir_fold)
            conn.execute(
                "INSERT INTO docs(docid, vol, frn, name, dir, name_fold, dir_fold, "
                "is_dir, size, tree_size, mtime_ns, ext) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    docid, vol, frn, name, dir_path, name_fold, dir_fold,
                    is_dir, size, tree_size, mtime_ns, ext,
                ),
            )
            self._fts_insert(conn, docid, name_fold, dir_fold)
            return
        docid = int(row["docid"])
        old_name, old_dir = row["name_fold"], row["dir_fold"]
        if old_name != name_fold or old_dir != dir_fold:
            # 改名/移动：先摘掉旧索引，再按新名称取 rank 重插
            self._fts_delete(conn, docid, old_name, old_dir)
            conn.execute("DELETE FROM docs WHERE docid = ?", (docid,))
            new_id = self._alloc_docid(conn, name_fold, dir_fold)
            conn.execute(
                "INSERT INTO docs(docid, vol, frn, name, dir, name_fold, dir_fold, "
                "is_dir, size, tree_size, mtime_ns, ext) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    new_id, vol, frn, name, dir_path, name_fold, dir_fold,
                    is_dir, size, tree_size, mtime_ns, ext,
                ),
            )
            self._fts_insert(conn, new_id, name_fold, dir_fold)
        else:
            conn.execute(
                "UPDATE docs SET name = ?, dir = ?, is_dir = ?, size = ?, "
                "tree_size = ?, mtime_ns = ?, ext = ? WHERE docid = ?",
                (name, dir_path, is_dir, size, tree_size, mtime_ns, ext, docid),
            )

    def _alloc_docid(
        self, conn: sqlite3.Connection, name_fold: str, dir_fold: str
    ) -> int:
        """在名称序里为新条目分配一个 rank（取前后中点）。

        65536 的间隙意味着「在同两个相邻名称之间连续插入 6 万次」才会用尽，日常
        使用不可能触发；真用尽时退化为末位追加（保证可用，极端情况下新文件在按名称
        排序时落到末尾，而不是让整库重排）。全量重建会重新分配全部 rank。
        """
        pred = _row(
            conn,
            "SELECT docid FROM docs WHERE name_fold <= ? "
            "ORDER BY name_fold DESC, docid DESC LIMIT 1",
            (name_fold,),
        )
        succ = _row(
            conn,
            "SELECT docid FROM docs WHERE name_fold > ? "
            "ORDER BY name_fold ASC, docid ASC LIMIT 1",
            (name_fold,),
        )
        lo = int(pred["docid"]) + 1 if pred else 1
        if succ:
            hi = int(succ["docid"]) - 1
        else:
            max_id = int(_scalar(conn, "SELECT MAX(docid) FROM docs") or 0)
            return max_id + RANK_GAP
        if hi - lo >= 1:
            return lo + (hi - lo) // 2
        max_id = int(_scalar(conn, "SELECT MAX(docid) FROM docs") or 0)
        return max_id + RANK_GAP

    @staticmethod
    def _fts_insert(
        conn: sqlite3.Connection, docid: int, name_fold: str, dir_fold: str
    ) -> None:
        conn.execute(
            "INSERT INTO fts(rowid, name_fold, dir_fold) VALUES (?,?,?)",
            (docid, name_fold, dir_fold),
        )

    @staticmethod
    def _fts_delete(
        conn: sqlite3.Connection, docid: int, name_fold: str, dir_fold: str
    ) -> None:
        conn.execute(
            "INSERT INTO fts(fts, rowid, name_fold, dir_fold) VALUES ('delete',?,?,?)",
            (docid, name_fold, dir_fold),
        )

    @staticmethod
    def _set_meta(conn: sqlite3.Connection, key: str, value: object) -> None:
        conn.execute("INSERT OR REPLACE INTO meta(k, v) VALUES (?, ?)", (key, str(value)))

    @staticmethod
    def _count_docs(conn: sqlite3.Connection, vol: str) -> int:
        return int(_scalar(conn, "SELECT COUNT(*) FROM docs WHERE vol = ?", (vol,)) or 0)

    # ------------------------------------------------------------------ 查询
    def search(
        self, spec: QuerySpec, sort_col: str, desc: bool, offset: int, count: int
    ) -> SearchOutcome:
        conn = self._reader()
        tokens = [t for t in spec.keyword.split() if t]
        if spec.regex:
            return self._regex_search(conn, spec, sort_col, desc, offset, count)
        long_tokens = [t for t in tokens if len(t) >= FTS_MIN_TOKEN]
        short_tokens = [t for t in tokens if len(t) < FTS_MIN_TOKEN]
        where: list[str] = []
        params: list[Any] = []
        if long_tokens:
            where.append("fts MATCH ?")
            params.append(
                " AND ".join('"' + t.replace('"', '""') + '"' for t in long_tokens)
            )
        for token in short_tokens:
            where.append(
                "(d.name_fold LIKE ? ESCAPE '\\' OR "
                "d.dir_fold LIKE ? ESCAPE '\\')"
            )
            like = "%" + _like_literal(token.casefold()) + "%"
            params.extend([like, like])
            if not long_tokens:
                where[-1] = "(d.name_fold LIKE ? ESCAPE '\\')"
                params = params[:-1]
        filters = self._filter_sql(spec, [])
        where.extend(self._filter_sql(spec, params))
        where_sql = (" WHERE " + " AND ".join(where)) if where else ""
        table = "fts JOIN docs d ON d.docid = fts.rowid" if long_tokens else "docs d"
        key = (spec.keyword, spec.category, spec.time_range, spec.size_range, spec.regex)
        fts_only = bool(long_tokens and not short_tokens and not filters)

        # 名称排序直接沿用 FTS 的 rowid 迭代序（docid == 名称序 rank）：SQLite 可以
        # 流式取前 N 条、命中即停，2.8M 条目下首屏 0.2ms；换成 ``ORDER BY d.docid``
        # 会退化成「物化全部匹配 + 临时 B 树排序」，实测 43ms。
        if sort_col == "name":
            total = self._count(
                conn,
                key=key,
                table=table,
                where_sql=where_sql,
                params=params,
                simple=bool(long_tokens and not filters),
            )
            order = (
                f"fts.rowid {'DESC' if desc else 'ASC'}"
                if long_tokens
                else self._order_sql(sort_col, desc)
            )
            rows = conn.execute(
                f"SELECT d.* FROM {table}{where_sql} ORDER BY {order} LIMIT ? OFFSET ?",
                [*params, count, offset],
            ).fetchall()
            return SearchOutcome(rows=[self._to_item(r) for r in rows], total=total)

        # 其它列排序：走 _sorted_page（命中集稠密时索引顺序扫描，稀疏时排序命中集）。
        total, rows = self._sorted_page(
            conn,
            key=key,
            table=table,
            where_sql=where_sql,
            params=params,
            fts_only=fts_only,
            sort_col=sort_col,
            desc=desc,
            offset=offset,
            count=count,
        )
        return SearchOutcome(rows=[self._to_item(r) for r in rows], total=total)

    def _sorted_page(
        self,
        conn: sqlite3.Connection,
        *,
        key: tuple,
        table: str,
        where_sql: str,
        params: list[Any],
        fts_only: bool,
        sort_col: str,
        desc: bool,
        offset: int,
        count: int,
    ) -> tuple[int, list[sqlite3.Row]]:
        """按列排序取一页。

        两条路径（实测 280 万条目、命中 34.7 万、首屏 200 条）：

        - **索引顺序扫描**：把命中集 docid 灌进临时表（约 70ms），再从排序索引顺序
          读、命中即停（大小/时间 1ms，路径 20ms）。比「物化全部命中再排序」（175ms）
          快，且命中越密越划算。
        - **排命中集**：命中稀疏（预计要扫过全库 1/4 以上）时改用 ``ORDER BY``，
          只对少量命中排序。

        空条件（无关键词、无过滤）不建临时表：直接借排序索引 ``LIMIT``，0.1ms。
        """
        if not where_sql:
            rows = conn.execute(
                f"SELECT d.* FROM docs d ORDER BY {self._order_sql(sort_col, desc)} "
                "LIMIT ? OFFSET ?",
                [count, offset],
            ).fetchall()
            return self._docs_total(conn), rows

        total = self._materialize(conn, table, where_sql, params, fts_only)
        if not total:
            self._remember_count(key, 0)
            return 0, []
        docs_total = self._docs_total(conn)
        want = max(1, offset + count)
        # 期望扫描的索引条目数 ≈ 需要的条数 × (全库 / 命中数)。判据与**命中数**比而
        # 不是与全库比：稀疏命中时「扫全库」会慢几个数量级 —— 2.8M 库里只命中 800 条
        # 时，顺序扫要过 70 万行（约 400ms），而排序这 800 条只要 0.5ms。
        scan_estimate = want * docs_total / total
        if scan_estimate <= total * ORDERED_SCAN_SLACK:
            # 排序索引顺序扫描：由排序索引驱动，逐条探临时表，凑满一页即停。
            rows = conn.execute(
                "SELECT d.* FROM docs d JOIN match_ids m ON m.docid = d.docid "
                f"ORDER BY {self._order_sql(sort_col, desc, tie_break=False)} "
                "LIMIT ? OFFSET ?",
                [count, offset],
            ).fetchall()
        else:
            # 命中稀疏：只排命中集。``CROSS JOIN`` 锁死驱动表（match_ids），否则规划器
            # 可能为了 ORDER BY 去扫整个排序索引 —— 命中 800 条时那要多花约 400ms。
            # 同值时按 docid 同向排序，与索引顺序扫描的分页顺序一致（否则翻页重复）。
            rows = conn.execute(
                "SELECT d.* FROM match_ids m CROSS JOIN docs d ON d.docid = m.docid "
                f"ORDER BY {self._order_sql(sort_col, desc)} LIMIT ? OFFSET ?",
                [count, offset],
            ).fetchall()
        self._remember_count(key, total)
        return total, rows

    def _materialize(
        self,
        conn: sqlite3.Connection,
        table: str,
        where_sql: str,
        params: list[Any],
        fts_only: bool,
    ) -> int:
        """把本次命中的 docid 灌进连接级临时表 ``match_ids``，返回命中数。

        临时表带主键：排序索引顺序扫描时每读一行就探一次 ``match_ids``（O(log n)）。
        只读连接也能建临时表（temp 库是独立文件/内存）。``fts_only`` 时直接从 FTS
        取 rowid，省掉 join docs 的一整趟（280 万实测 70ms vs 88ms）。
        """
        sig = (where_sql, tuple(params), self._generation)
        if self._mat_sig.get(id(conn)) == sig:
            # 同一批条件（翻页 / 换排序列）复用上一次的临时表：省掉 70~90ms 重建
            return int(_scalar(conn, "SELECT COUNT(*) FROM match_ids") or 0)
        conn.execute("DROP TABLE IF EXISTS temp.match_ids")
        conn.execute("CREATE TEMP TABLE match_ids(docid INTEGER PRIMARY KEY)")
        if fts_only:
            conn.execute(
                "INSERT INTO match_ids(docid) SELECT rowid FROM fts WHERE fts MATCH ?",
                params,
            )
        else:
            conn.execute(
                f"INSERT INTO match_ids(docid) SELECT d.docid FROM {table}{where_sql}",
                params,
            )
        count = int(_scalar(conn, "SELECT COUNT(*) FROM match_ids") or 0)
        self._mat_sig[id(conn)] = sig
        return count

    def _docs_total(self, conn: sqlite3.Connection) -> int:
        """全库条目数（与 generation 绑定缓存，避免每次查询都 COUNT 一次）。"""
        cached = self._docs_total_cache
        if cached is not None and cached[0] == self._generation:
            return cached[1]
        total = int(_scalar(conn, "SELECT COUNT(*) FROM docs") or 0)
        self._docs_total_cache = (self._generation, total)
        return total

    def _count(
        self,
        conn: sqlite3.Connection,
        *,
        key: tuple,
        table: str,
        where_sql: str,
        params: list[Any],
        simple: bool,
    ) -> int:
        """匹配总数（带缓存）。

        ``simple``（只有 FTS 条件、没有任何分类/时间/大小过滤）时直接从 FTS 表计数，
        不用 join docs —— 278 万条目实测 14ms vs 38ms；翻页/重查同一条件直接命中缓存。
        """
        cache_key = (*key, self._generation)
        with self._count_lock:
            cached = self._count_cache.get(cache_key)
        if cached is not None:
            return cached
        if simple:
            sql = "SELECT COUNT(*) FROM fts WHERE fts MATCH ?"
            count = int(_scalar(conn, sql, [params[0]]) or 0)
        else:
            count = int(
                _scalar(conn, f"SELECT COUNT(*) FROM {table}{where_sql}", params) or 0
            )
        self._remember_count(key, count)
        return count

    def _remember_count(self, key: tuple, count: int) -> None:
        """登记已知的匹配总数（排序路径用临时表算出时顺带写入，名称排序可直接复用）。"""
        with self._count_lock:
            if len(self._count_cache) > 64:
                self._count_cache.clear()
            self._count_cache[(*key, self._generation)] = count

    def _regex_search(
        self, conn: sqlite3.Connection, spec: QuerySpec, sort_col: str, desc: bool,
        offset: int, count: int,
    ) -> SearchOutcome:
        """正则：用最长字面前缀先缩小候选，再逐条 Python 正则过滤（上限 MAX_LOADED）。"""
        try:
            pattern = re.compile(spec.keyword, re.IGNORECASE)
        except re.error:
            return SearchOutcome(rows=[], total=0)
        prefix = _literal_prefix(spec.keyword)
        where: list[str] = []
        params: list[Any] = []
        if len(prefix) >= FTS_MIN_TOKEN:
            where.append("fts MATCH ?")
            params.append('"' + prefix.replace('"', '""') + '"')
        elif prefix:
            where.append("d.name_fold LIKE ? ESCAPE '\\'")
            params.append("%" + _like_literal(prefix.casefold()) + "%")
        where.extend(self._filter_sql(spec, params))
        table = "fts JOIN docs d ON d.docid = fts.rowid" if len(prefix) >= FTS_MIN_TOKEN else "docs d"
        where_sql = (" WHERE " + " AND ".join(where)) if where else ""
        rows: list[sqlite3.Row] = []
        cur = conn.execute(f"SELECT d.* FROM {table}{where_sql} ORDER BY d.docid", params)
        try:
            for row in cur:
                if pattern.search(row["name"]) or pattern.search(row["dir"]):
                    rows.append(row)
                    if len(rows) >= MAX_LOADED:
                        break
        finally:
            cur.close()
        rows = self._sort_rows(rows, sort_col, desc)
        return SearchOutcome(
            rows=[self._to_item(r) for r in rows[offset : offset + count]],
            total=len(rows),
        )

    def _filter_sql(self, spec: QuerySpec, params: list[Any]) -> list[str]:
        where: list[str] = []
        if spec.category == "folder":
            where.append("d.is_dir = 1")
        elif spec.category in CATEGORY_EXTS:
            exts = sorted(CATEGORY_EXTS[spec.category])
            where.append("d.is_dir = 0 AND d.ext IN (" + ",".join("?" * len(exts)) + ")")
            params.extend(exts)
        start = _time_start_ns(spec.time_range)
        if start:
            where.append("d.mtime_ns >= ?")
            params.append(start)
        size_lo, size_hi = _size_bounds(spec.size_range)
        size_expr = "(CASE WHEN d.is_dir = 1 THEN d.tree_size ELSE d.size END)"
        if size_lo is not None:
            where.append(f"{size_expr} >= ?")
            params.append(size_lo)
        if size_hi is not None:
            where.append(f"{size_expr} <= ?")
            params.append(size_hi)
        return where

    @staticmethod
    def _order_sql(sort_col: str, desc: bool, *, tie_break: bool = True) -> str:
        """排序列的 ORDER BY 表达式。

        ``tie_break`` 末尾追加 ``d.docid`` 保证同值时顺序稳定；但**索引顺序扫描**
        （见 ``_sorted_page``）必须关掉它 —— 多一个排序键之后 SQLite 就不肯「按索引
        顺序流式取」，退化成「物化全部命中 + 临时 B 树排序」，280 万条目实测 155ms
        vs 0.9ms。
        """
        direction = "DESC" if desc else "ASC"
        # 同值按 docid「同向」排序：排序索引的 DESC 扫描本身就是 rowid 逆序，同向才能
        # 让「索引顺序扫」与「排命中集」两条路径给出同一个分页序列。
        tail = f", d.docid {direction}" if tie_break else ""
        match sort_col:
            case "path":
                return f"d.dir_fold {direction}, d.name_fold {direction}{tail}"
            case "size":
                return (
                    f"(CASE WHEN d.is_dir = 1 THEN d.tree_size ELSE d.size END) "
                    f"{direction}{tail}"
                )
            case "mtime":
                return f"d.mtime_ns {direction}{tail}"
            case _:
                return f"d.docid {direction}"

    @staticmethod
    def _sort_rows(
        rows: list[sqlite3.Row], sort_col: str, desc: bool
    ) -> list[sqlite3.Row]:
        # 同值必须带 docid 决定先后，且方向与排序方向一致：索引顺序扫描给出的是
        # 「键 desc → rowid desc」，这里保持一致，否则同一批命中在两种路径下顺序不同，
        # 翻页会重复/漏行（实测 2223 条命中、分 3 页时吵出 9 条重复）。
        if sort_col == "path":
            key = lambda r: (r["dir_fold"], r["name_fold"], r["docid"])
        elif sort_col == "size":
            key = lambda r: (
                r["tree_size"] if r["is_dir"] else r["size"],
                r["docid"],
            )
        elif sort_col == "mtime":
            key = lambda r: (r["mtime_ns"], r["docid"])
        else:
            key = lambda r: (r["name_fold"], r["docid"])
        return sorted(rows, key=key, reverse=desc)

    @staticmethod
    def _to_item(row: sqlite3.Row) -> ResultItem:
        name = row["name"]
        dir_path = row["dir"]
        full_path = dir_path.rstrip("\\") + "\\" + name if dir_path else name
        size = None if row["is_dir"] else int(row["size"])
        mtime = _to_dt(int(row["mtime_ns"]))
        return ResultItem(
            name=name,
            path=dir_path,
            full_path=full_path,
            size=size,
            mtime=mtime,
            is_folder=bool(row["is_dir"]),
            ext=row["ext"],
            size_str=human_size(size),
            date_str=fmt_dt(mtime),
        )

    # ------------------------------------------------------------------ 内部
    @staticmethod
    def _report(
        progress: ProgressFn | None,
        stage: str,
        current: int,
        total: int | None,
        message: str,
    ) -> None:
        if progress is not None:
            progress(stage, current, total, message)


class _Cancelled(Exception):
    """构建被取消（索引线程退出时）。"""


def read_source_meta(index_path: str) -> SourceMeta | None:
    """读取 pnqi 源索引的元数据；文件缺失/损坏/不是 NTFS 索引时返回 None。"""
    if not os.path.exists(index_path):
        return None
    try:
        import sqlite3

        conn = sqlite3.connect(
            "file:" + index_path.replace("\\", "/") + "?mode=ro", uri=True
        )
        conn.row_factory = sqlite3.Row
        try:
            meta = {
                r["key"]: r["value"]
                for r in conn.execute("SELECT key, value FROM metadata")
            }
            if meta.get("app_name") != "py-ntfs-quick-index":
                return None
            # 只认识 schema 1（pnqi 0.1.x）；未来 schema 变更时安全退化为“没有可用索引”
            if meta.get("schema_version") != "1":
                return None
            root = meta["volume_root"].upper().rstrip("\\")
            return SourceMeta(
                volume_root=root + "\\",
                journal_id=str(meta["journal_id"]),
                volume_serial=str(meta["volume_serial"]),
                indexed_usn=int(meta["indexed_usn"]),
                entry_count=int(meta.get("entry_count", "0")),
                root_path=meta.get("root_path", ""),
            )
        finally:
            conn.close()
    except (sqlite3.Error, KeyError, ValueError):
        return None


def _like_literal(text: str) -> str:
    """把用户输入转成 LIKE 字面量（转义通配符，配合 ESCAPE '\\'）。"""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _literal_prefix(pattern: str) -> str:
    """正则表达式里第一个元字符之前的最长字面量（用于把 FTS 当预筛选）。

    必须**保守**：遇到反斜杠转义 / 字符类 / 分组 / 量词就停。把 ``\\d`` 当成字面
    "d" 会生成错误的预筛选，直接漏掉真实命中（宁可前缀短一点、多过滤一些）。
    前导 ``^`` 是锚点不是字面量，跳过它才能把 ``^report_\\d+`` 前缀取成 "report_"。
    """
    out: list[str] = []
    for char in pattern:
        if char == "^" and not out:
            continue
        if char in "\\" + ".^$*+?()[]{}|":
            break
        out.append(char)
    return "".join(out)


def _time_start_ns(range_key: str) -> int:
    now = datetime.now()
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    match range_key:
        case "today":
            start = today
        case "week":
            start = today - timedelta(days=today.weekday())
        case "month":
            start = today.replace(day=1)
        case "year":
            start = today.replace(month=1, day=1)
        case _:
            return 0
    return int(start.timestamp() * 1_000_000_000)


def _size_bounds(size_range: str) -> tuple[int | None, int | None]:
    match size_range:
        case "any" | "":
            return None, None
        case "lt1mb":
            return None, 1_048_576
        case "1mb-100mb":
            return 1_048_576, 104_857_600
        case "100mb-1gb":
            return 104_857_600, 1_073_741_824
        case "gt1gb":
            return 1_073_741_824, None
        case custom if custom.startswith("custom:"):
            lo, _, hi = custom.split(":", 1)[1].partition(",")
            try:
                return (
                    int(lo) if lo.strip() else None,
                    int(hi) if hi.strip() else None,
                )
            except ValueError:
                return None, None
        case _:
            return None, None