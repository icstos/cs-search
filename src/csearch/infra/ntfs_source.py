"""NTFS 源索引：py-ntfs-quick-index 的卷发现 / 构建 / USN 增量。

职责边界（改前先读）：

- **只和 pnqi 打交道**：MFT 枚举、USN 回放、卷元数据都交给 pnqi；本文件不复制
  它的索引逻辑，只在外面加「进度 → UI」「管理员检测」「USN 索引」三件事。
- pnqi 的卷索引固定在 ``<盘>:\\pnqi.index.sqlite``，构建/刷新都需要管理员权限
  （打开卷句柄读 MFT/USN）。没有管理员时源索引只能读，UI 会引导「以管理员身份重启」。
- ``ensure_usn_index`` 给 pnqi 的 ``entries(usn)`` 补一个索引：检索库增量同步按
  ``usn > last`` 取变更，没有索引时每次都要全表扫 278 万行。索引只建一次，pnqi
  自身的建表语句不会删除它。
"""

from __future__ import annotations

import ctypes
import os
import sqlite3
from collections.abc import Callable

from csearch.infra.search_store import VolumeSource, read_source_meta
from csearch.models.constants import PNQI_INDEX_NAME

#: 进度回调：(阶段, 当前, 总数, 说明)
ProgressFn = Callable[[str, int, int | None, str], None]

_DRIVE_FIXED = 3


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def fixed_volumes() -> list[str]:
    """本地固定磁盘的卷根（跳过 U 盘 / 网络盘 / 光驱）。"""
    try:
        from pnqi.winapi import logical_drive_roots
    except Exception:  # noqa: BLE001
        return []
    volumes: list[str] = []
    kernel32 = ctypes.windll.kernel32
    for root in logical_drive_roots():
        try:
            if int(kernel32.GetDriveTypeW(root)) != _DRIVE_FIXED:
                continue
        except Exception:  # noqa: BLE001
            continue
        volumes.append(root)
    return volumes


def ntfs_volumes() -> list[str]:
    """固定磁盘里真正是 NTFS 的卷（``get_volume_info`` 对非 NTFS 会抛错）。"""
    try:
        from pnqi.errors import NotNtfsError
        from pnqi.winapi import get_volume_info
    except Exception:  # noqa: BLE001
        return []
    result: list[str] = []
    for root in fixed_volumes():
        try:
            result.append(get_volume_info(root).root)
        except NotNtfsError:
            continue
        except Exception:  # noqa: BLE001
            continue
    return result


def index_path_for(root: str) -> str:
    return os.path.join(root, PNQI_INDEX_NAME)


def system_volume() -> str:
    drive = os.environ.get("SystemDrive", "C:")
    return drive.rstrip("\\") + "\\"


def discover_sources(override: list[str] | None = None) -> list[VolumeSource]:
    """可用源索引：环境变量覆盖（测试）或各 NTFS 卷根下已存在的 pnqi 索引。"""
    if override:
        sources: list[VolumeSource] = []
        for path in override:
            if os.path.exists(path):
                root = _volume_root_of(path)
                if root:
                    sources.append(VolumeSource(root, path))
        return sources
    sources = []
    for root in ntfs_volumes():
        path = index_path_for(root)
        if os.path.exists(path):
            sources.append(VolumeSource(root, path))
    return sources


def _volume_root_of(index_path: str) -> str | None:
    """从 pnqi 索引里读卷根（用于测试/自定义索引位置）。"""
    from csearch.infra.search_store import read_source_meta

    meta = read_source_meta(index_path)
    return meta.volume_root if meta else None


def build_source(
    root: str,
    *,
    progress: ProgressFn | None = None,
    cancel=None,
) -> str:
    """用 pnqi 构建卷索引（MFT 枚举）。需要管理员权限。"""
    from pnqi.indexer import build_index
    from pnqi.progress import CancellationToken, ProgressUpdate

    token = cancel if isinstance(cancel, CancellationToken) else CancellationToken()

    def _cb(update: ProgressUpdate) -> None:
        if progress is None:
            return
        total = update.total
        current = update.current or 0
        message = {
            "start": "准备建立源索引…",
            "mft": f"读取 MFT 记录 {current:,} 条",
            "stat": f"整理文件信息 {current:,} 条",
            "write": f"写入索引 {current:,} 条",
            "done": "源索引建立完成",
        }.get(update.stage, update.message or update.stage)
        if update.stage in {"start", "mft", "stat", "write", "done"}:
            progress("source", current, total, message)

    path = build_index(root, progress=_cb, token=token)
    ensure_usn_index(path)
    return path


def refresh_source(root: str) -> bool:
    """回放 USN 变更（pnqi 的增量路径）。返回是否有实际写入。

    没有变更时 pnqi 只做一次 journal 查询就返回；有变更则在一个事务里应用。
    """
    from pnqi.indexer import update_index

    before = read_source_meta(index_path_for(root))
    path = update_index(root)
    after = read_source_meta(path)
    if before is None or after is None:
        return True
    return after.indexed_usn != before.indexed_usn


def ensure_usn_index(index_path: str) -> None:
    """给源索引补 ``entries(usn)`` 索引（幂等，失败静默）。

    只会在有写权限（管理员）时成功；只读模式下检索库也不会做增量同步。
    """
    if not os.path.exists(index_path):
        return
    try:
        conn = sqlite3.connect(index_path)
        try:
            has = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' "
                "AND name='idx_csearch_entries_usn'"
            ).fetchone()
            if not has:
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_csearch_entries_usn ON entries(usn)"
                )
                conn.commit()
        finally:
            conn.close()
    except sqlite3.Error:
        pass


def source_index_exists(root: str) -> bool:
    return os.path.exists(index_path_for(root))