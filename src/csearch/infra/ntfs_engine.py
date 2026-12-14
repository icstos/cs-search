"""索引引擎：pnqi 源索引 → 本应用检索库的门面（SearchEngine 端口的实现）。

启动时序（单守护线程，改前先读）：

1. 发现本地固定 NTFS 卷里已有的 ``pnqi.index.sqlite``；
2. 一个都没有时：管理员 → 用 pnqi 建系统盘索引（再建其它 NTFS 卷）；
   非管理员 → 状态标成「需要管理员权限」，不阻塞 UI，由界面引导重启提权；
3. 构建/更新检索库（FTS5，见 search_store.py）；这步不需要管理员；
4. 就绪后每 ``INDEX_REFRESH_TICK_MS`` 回放一次 USN 增量，把变更同步进检索库；
   每次真正应用变更，``SearchStore.generation`` +1，viewmodel 据此静默刷新。

查询走 ``SearchStore.search``（只读连接、WAL），不碰源索引，也不受刷新线程影响。
"""

from __future__ import annotations

import os
import threading

from csearch.infra import ntfs_source
from csearch.infra.search_store import SearchStore, VolumeSource
from csearch.models.constants import (
    INDEX_REFRESH_TICK_MS,
    SEARCH_INDEX_NAME,
    default_search_index_dir,
)
from csearch.models.entities import EngineStatus, QuerySpec, SearchOutcome
from csearch.models.errors import EngineUnavailableError


def _pnqi_version() -> str:
    try:
        from pnqi import __version__

        return __version__
    except Exception:  # noqa: BLE001
        return ""


class IndexManager:
    """源索引 / 检索库的生命周期（构建、增量、状态）。"""

    def __init__(
        self,
        store: SearchStore,
        *,
        source_override: list[str] | None = None,
    ) -> None:
        self._store = store
        self._override = source_override
        self._lock = threading.Lock()
        self._status = EngineStatus(
            available=True, message="正在初始化索引…", ready=False, progress=-1.0
        )
        self._sources: list[VolumeSource] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._admin = ntfs_source.is_admin()

    # ------------------------------------------------------------------ 状态
    def status(self) -> EngineStatus:
        with self._lock:
            return self._status

    def _set(
        self,
        *,
        available: bool | None = None,
        message: str | None = None,
        ready: bool | None = None,
        progress: float | None = None,
        action: str | None = None,
        count: int | None = None,
    ) -> None:
        with self._lock:
            old = self._status
            self._status = EngineStatus(
                available=old.available if available is None else available,
                message=old.message if message is None else message,
                ready=old.ready if ready is None else ready,
                progress=old.progress if progress is None else progress,
                action=old.action if action is None else action,
                count=old.count if count is None else count,
            )

    def _report(self, stage: str, current: int, total: int | None, message: str) -> None:
        if stage == "source":
            fraction = -1.0
            detail = message
        elif stage == "scan":
            fraction = 0.30 * min(1.0, current / total) if total else 0.05
            detail = message
        elif stage == "rank":
            fraction = 0.33
            detail = message
        elif stage == "fts":
            fraction = 0.35 + 0.63 * (current / total if total else 0)
            detail = message
        elif stage == "done":
            fraction = 1.0
            detail = message
        else:
            fraction = -1.0
            detail = message
        self._set(progress=fraction, message=detail, ready=False)

    # ------------------------------------------------------------------ 启动
    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run, name="csearch-index", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def retry(self) -> None:
        """重新跑一遍初始化（上次可能因权限/占用失败）。"""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = None
        self._set(
            available=True,
            ready=False,
            message="正在重新初始化索引…",
            progress=-1.0,
            action="",
        )
        self.start()

    def _run(self) -> None:
        try:
            if not self._bootstrap():
                return
            self._refresh_loop()
        except Exception as e:  # noqa: BLE001
            self._set(
                available=False,
                ready=False,
                message=f"索引初始化失败：{e}",
                progress=-1.0,
                action="retry",
            )

    def _bootstrap(self) -> bool:
        sources = ntfs_source.discover_sources(self._override)
        if not self._override:
            if not self._admin:
                if not sources:
                    self._set(
                        ready=False,
                        message="需要管理员权限建立 NTFS 索引（MFT / USN）",
                        action="elevate",
                        progress=-1.0,
                        count=0,
                    )
                    return False
            else:
                # 管理员：补齐缺失的卷索引（系统盘优先），已存在的直接复用
                system = ntfs_source.system_volume()
                ordered = [system] + [
                    v for v in ntfs_source.ntfs_volumes() if v.upper() != system.upper()
                ]
                built = 0
                for root in ordered:
                    if self._stop.is_set():
                        return False
                    if ntfs_source.source_index_exists(root):
                        continue
                    self._set(
                        message=f"正在建立 {root} 的 NTFS 索引（MFT 枚举）…",
                        progress=-1.0,
                        action="",
                    )
                    try:
                        ntfs_source.build_source(root, progress=self._report)
                        built += 1
                    except Exception as e:
                        if built == 0 and not ntfs_source.source_index_exists(system):
                            raise
                        # 单个非系统盘失败不致命：其余卷的索引仍然可用
                        self._set(message=f"{root} 索引建立失败：{e}", progress=-1.0)
                sources = ntfs_source.discover_sources(self._override)

        if not sources:
            self._set(
                ready=False,
                message="未找到可用的 NTFS 索引",
                action="retry",
                progress=-1.0,
            )
            return False

        self._sources = sources
        if not self._prepare_store(sources):
            return False
        count = int(self._store.meta().get("doc_count", "0") or 0)
        volumes = "、".join(s.root for s in sources)
        self._set(
            ready=True,
            message=f"{volumes} · {count:,} 项",
            progress=1.0,
            action="",
            count=count,
        )
        return True

    def _prepare_store(self, sources: list[VolumeSource]) -> bool:
        if self._store.is_compatible(sources):
            # 已有检索库：先把源索引这段时间的变更追平（不需要管理员）。
            # sync 返回 False 可能是「journal 重建 / 序列号变化」→ 必须全量重建。
            try:
                self._store.sync(sources, progress=self._report)
            except Exception:  # noqa: BLE001
                pass
            if self._store.is_current(sources):
                return True
        self._set(
            message="正在构建检索库（FTS5）…",
            ready=False,
            progress=0.0,
            action="",
        )
        try:
            self._store.build(sources, progress=self._report)
        except Exception as e:  # noqa: BLE001
            # 检索库损坏：删掉重试一次（源索引不受影响）
            try:
                os.remove(self._store.path)
            except OSError:
                pass
            self._set(
                available=False,
                ready=False,
                message=f"检索库构建失败：{e}",
                action="retry",
                progress=-1.0,
            )
            return False
        return True

    # ------------------------------------------------------------------ 增量
    def _refresh_loop(self) -> None:
        # 非管理员：源索引不可能由我们刷新，但仍跟随外部（pnqi GUI / 计划任务）
        # 写入的源索引做增量同步 —— 只读模式也保持实时。
        while not self._stop.wait(INDEX_REFRESH_TICK_MS / 1000):
            if not self._sources:
                continue
            changed = False
            if self._admin and not self._override:
                for source in self._sources:
                    try:
                        changed |= ntfs_source.refresh_source(source.root)
                    except Exception:  # noqa: BLE001
                        continue  # 单卷失败（U 盘拔出/权限变化）不打断其它卷
            try:
                if self._store.is_compatible(
                    self._sources
                ) and self._store.is_current(self._sources):
                    changed |= self._store.sync(self._sources, progress=None)
                else:
                    self._rebuild()
                    continue
            except Exception:  # noqa: BLE001
                continue
            if changed:
                count = int(self._store.meta().get("doc_count", "0") or 0)
                self._set(count=count, message=f"{len(self._sources)} 个卷 · {count:,} 项")

    def _rebuild(self) -> None:
        """源索引结构变化（journal 重建 / 新卷）→ 全量重建检索库。"""
        try:
            self._store.build(self._sources, progress=self._report)
            count = int(self._store.meta().get("doc_count", "0") or 0)
            self._set(ready=True, message=f"{len(self._sources)} 个卷 · {count:,} 项", count=count)
        except Exception as e:  # noqa: BLE001
            self._set(message=f"检索库重建失败：{e}", progress=-1.0)


class NtfsIndexEngine:
    """SearchEngine 端口实现：pnqi NTFS 索引 + FTS5 检索库。"""

    def __init__(self) -> None:
        self.version = _pnqi_version()
        index_dir = os.environ.get("CSEARCH_SEARCH_INDEX") or os.path.join(
            default_search_index_dir(), SEARCH_INDEX_NAME
        )
        override = [
            p for p in os.environ.get("CSEARCH_PNQI_SOURCES", "").split(";") if p
        ]
        self._store = SearchStore(index_dir)
        self._manager = IndexManager(self._store, source_override=override or None)
        self._manager.start()

    # ------------------------------------------------------------------ 状态
    @property
    def available(self) -> bool:
        return self._manager.status().available

    @property
    def error_message(self) -> str:
        return self._manager.status().message

    @property
    def generation(self) -> int:
        return self._store.generation

    def check_status(self) -> EngineStatus:
        return self._manager.status()

    def retry(self) -> None:
        self._manager.retry()

    def stop(self) -> None:
        self._manager.stop()

    # ------------------------------------------------------------------ 查询
    @staticmethod
    def build_query(
        keyword: str,
        category: str,
        time_range: str,
        size_range: str,
        regex: bool = False,
    ) -> QuerySpec:
        return QuerySpec(
            keyword=keyword.strip(),
            category=category,
            time_range=time_range,
            size_range=size_range,
            regex=regex,
        )

    def search(
        self, spec: QuerySpec, sort_col: str, desc: bool, offset: int = 0, count: int = 200
    ) -> SearchOutcome:
        status = self._manager.status()
        if not status.ready:
            raise EngineUnavailableError(status.message or "索引尚未就绪")
        try:
            return self._store.search(spec, sort_col, desc, offset, count)
        except Exception as e:
            raise EngineUnavailableError(f"索引查询失败：{e}") from e