"""运行历史：SQLModel + SQLite 记录每个文件被打开/运行的次数与最后时间。

数据表 FileRun（path 主键），SQLite 文件位于 %APPDATA%/CSearch/runs.db。
所有写读均容错：数据库异常时静默降级，不影响搜索主流程。

**惰性导入**：``sqlmodel`` + ``sqlalchemy`` 的导入代价约 1.2s，而它属于「打开文件才有
价值」的能力，因此模型与引擎都推迟到首次真正访问数据库时才构建（见 preload.py）。
"""

from __future__ import annotations

import threading
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from csearch.models.constants import roaming_appdata_dir

#: 数据库目录（%APPDATA%/CSearch）：环境变量缺失时用 Windows 真实目录兜底，详见
#: ``constants.roaming_appdata_dir``（否则会落到主目录、读到另一份空库）
_DIR = Path(roaming_appdata_dir()) / "CSearch"
_DB_PATH = _DIR / "runs.db"

_lock = threading.Lock()
_engine: Any = None
_model_cls: Any = None


def _model() -> Any:
    """惰性构建 FileRun 模型（SQLModel 元数据只允许注册一次，故加锁缓存）。"""
    global _model_cls
    if _model_cls is None:
        with _lock:
            if _model_cls is None:
                from sqlmodel import Field, SQLModel

                class FileRun(SQLModel, table=True):
                    """文件运行记录：path 唯一，run_count 累计次数，last_run 最后运行时间。"""

                    path: str = Field(primary_key=True)
                    run_count: int = 0
                    last_run: datetime | None = None

                _model_cls = FileRun
    return _model_cls


def _db() -> Any:
    """惰性构建 SQLite 引擎（首次访问时才建目录与引擎）。"""
    global _engine
    if _engine is None:
        with _lock:
            if _engine is None:
                from sqlmodel import create_engine

                _DIR.mkdir(parents=True, exist_ok=True)
                _engine = create_engine(
                    f"sqlite:///{_DB_PATH.as_posix()}",  # Windows 绝对路径需正斜杠
                    connect_args={"check_same_thread": False},  # 供线程池多线程访问
                )
    return _engine


class SqliteRunHistory:
    """RunHistory 端口的 SQLite 实现（带进程内计数缓存）。

    为什么缓存整张表的计数（改前先读）：搜索结果每加载一页 / 每次同步重查都
    要把当前已加载的 200~5000 条路径回填运行次数。逐次开 SQLAlchemy Session +
    拼 ``IN`` 查询实测 5000 条 10ms（占一次同步重查的三分之一）；运行次数表很小
    （只记被打开过的文件），整表读入内存后每次回填只是一轮字典查询，写操作
    同步维护缓存，不会读到陈旧值。
    """

    def __init__(self) -> None:
        self._counts: dict[str, int] | None = None
        self._counts_lock = threading.Lock()

    def _load_counts(self) -> dict[str, int]:
        """整表读入计数缓存（惰性；读取失败返回空表但不缓存失败，下次重试）。"""
        cache = self._counts
        if cache is not None:
            return cache
        with self._counts_lock:
            if self._counts is not None:
                return self._counts
            try:
                from sqlalchemy import select
                from sqlmodel import Session

                model = _model()
                stmt = select(model.path, model.run_count)
                with Session(_db()) as session:
                    rows = session.exec(stmt).all()
                cache = {path: count for path, count in rows}
            except Exception:  # noqa: BLE001
                return {}
            self._counts = cache
            return cache

    def init_db(self) -> None:
        """建表（幂等）。"""
        try:
            from sqlmodel import SQLModel

            model = _model()
            SQLModel.metadata.create_all(_db(), tables=[model.__table__])  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass

    def get_counts(self, paths: Iterable[str]) -> dict[str, int]:
        """批量查询运行次数：{path: run_count}（命中缓存时零数据库往返）。"""
        cache = self._load_counts()
        if not cache:
            return {}
        return {path: cache[path] for path in paths if path and path in cache}

    def increment(self, paths: Iterable[str]) -> None:
        """打开文件后递增运行次数（upsert，last_run 更新为当前时间）。"""
        paths = [p for p in paths if p]
        if not paths:
            return
        # 时区感知的 UTC 时间：sqlmodel 0.0.51 的 datetime 类型拒绝无时区值（绑定时
        # 抛 ValueError，被本方法的静默容错吞掉 → 次数永远不落的隐病）
        now = datetime.now(UTC)
        try:
            from sqlmodel import Session

            model = _model()
            with Session(_db()) as session:
                for path in paths:
                    row = session.get(model, path)
                    if row is None:
                        session.add(model(path=path, run_count=1, last_run=now))
                    else:
                        row.run_count += 1
                        row.last_run = now
                session.commit()
            if self._counts is not None:
                with self._counts_lock:
                    for path in paths:
                        self._counts[path] = self._counts.get(path, 0) + 1
        except Exception:  # noqa: BLE001
            pass

    def set_count(self, path: str, count: int) -> None:
        """右键设置运行次数（upsert）。"""
        if not path or count < 0:
            return
        now = datetime.now(UTC)
        try:
            from sqlmodel import Session

            model = _model()
            with Session(_db()) as session:
                row = session.get(model, path)
                if row is None:
                    session.add(model(path=path, run_count=count, last_run=now))
                else:
                    row.run_count = count
                    row.last_run = now
                session.commit()
            if self._counts is not None:
                with self._counts_lock:
                    self._counts[path] = count
        except Exception:  # noqa: BLE001
            pass

    def rename_path(self, old_path: str, new_path: str) -> None:
        """重命名后把运行次数迁到新路径（旧路径无记录则不动；新路径旧记录被覆盖）。

        用 Core 语句而不是 ORM 的 get/add/delete：``last_run`` 原样搬过去，不经过
        datetime 绑定（sqlmodel 0.0.51 对无时区 datetime 会拒绝写入；ORM 路径就
        静默失败）。表名 / 主键由模型定义，统一走 ``model.__table__``。
        """
        if not old_path or not new_path or old_path == new_path:
            return
        try:
            from sqlalchemy import delete, select, update

            table = _model().__table__
            with _db().begin() as conn:
                exists = conn.execute(
                    select(table.c.path).where(table.c.path == old_path)
                ).first()
                if exists is None:
                    return
                conn.execute(delete(table).where(table.c.path == new_path))
                conn.execute(
                    update(table).where(table.c.path == old_path).values(path=new_path)
                )
            if self._counts is not None:
                with self._counts_lock:
                    if old_path in self._counts:
                        self._counts[new_path] = self._counts.pop(old_path)
        except Exception:  # noqa: BLE001
            pass
