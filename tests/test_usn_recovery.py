"""USN 游标失效的恢复路径测试（``IndexManager._recover_usn``）—— 纯标准库 ``unittest``。

背景（提权刷新失效的根因）：非管理员运行时索引是只读的（游标不动）；过一阵以管理员
重启（提权重启），游标可能已落后到 USN 日志被覆盖 —— ``read_journal`` 抛
``UsnError``。旧实现把它当成「日志失效 → readonly」，于是提权后的新进程**仍然只读**，
怎么点「只读 · 提权刷新」都回不去。正确做法是按 ``read_journal`` 的契约**全量重建**。

这里不碰真卷（无需管理员）：``open_volume_handle`` / ``query_journal`` /
``create_journal`` 用桩替换，``_build_volume`` 换成记录调用的桩。
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path and (_SRC / "csearch").exists():
    sys.path.insert(0, str(_SRC))

from csearch.infra.mftidx import engine as engine_mod  # noqa: E402
from csearch.infra.mftidx.engine import IndexManager, VolumeRuntime  # noqa: E402
from csearch.infra.mftidx.mft import FLAG_DIR, ROOT_FRN, MftScan  # noqa: E402
from csearch.infra.mftidx.usn import JournalInfo, UsnError  # noqa: E402
from csearch.infra.mftidx.volume import VolumeIndex  # noqa: E402

_JOURNAL = JournalInfo(
    journal_id=77, first_usn=1, next_usn=500, lowest_valid_usn=300, max_usn=10_000
)


def _volume() -> VolumeIndex:
    scan = MftScan()

    def add(frn: int, parent: int, name: str, is_dir: bool) -> None:
        scan.names.append(name)
        scan.frn.append(frn)
        scan.parent.append(parent)
        scan.size.append(0)
        scan.mtime.append(1)
        scan.flags.append(FLAG_DIR if is_dir else 0)

    add(50, ROOT_FRN, "docs", True)
    add(60, 50, "a.txt", False)
    return VolumeIndex.from_scan("C:\\", scan, serial=1, journal_id=77, next_usn=100)


class UsnRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="cs-usn-recover-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        # offline 构造：不启动后台线程（本测试只调 _recover_usn 这一条路径）
        self.manager = IndexManager(self.tmp, volumes=["C:\\"], offline=True)
        self.runtime = VolumeRuntime(
            root="C:\\",
            path=os.path.join(self.tmp, "C_0000000000000001.csidx"),
            serial=1,
            index=_volume(),
        )
        self.runtime.readonly = False
        self.manager._volumes = [self.runtime]  # noqa: SLF001
        self.rebuilt: list[JournalInfo] = []

        def fake_build(runtime: VolumeRuntime, journal: JournalInfo, base: float, span: float) -> bool:
            self.rebuilt.append(journal)
            runtime.journal = journal
            runtime.journal_id = journal.journal_id
            runtime.readonly = False
            return True

        self.manager._build_volume = fake_build  # type: ignore[method-assign]

    # ---- 桩工具
    def _stub_handles(self, *, handle_raises: bool = False) -> None:
        @contextmanager
        def fake_open(root: str):
            if handle_raises:
                raise UsnError(5, "拒绝访问")
            yield 1234

        self._monkey(engine_mod, "open_volume_handle", fake_open)

    def _monkey(self, module, name: str, value) -> None:
        original = getattr(module, name)
        setattr(module, name, value)
        self.addCleanup(setattr, module, name, original)

    # ---- 用例
    def test_stale_cursor_rebuilds_instead_of_flipping_readonly(self) -> None:
        """游标落后被日志覆盖：``UsnError`` → 全量重建（而不是退回只读）。"""
        self._stub_handles()
        self._monkey(engine_mod, "query_journal", lambda handle: _JOURNAL)
        changed = self.manager._recover_usn(self.runtime)  # noqa: SLF001
        self.assertTrue(changed)
        self.assertFalse(self.runtime.readonly)  # 关键：提权后不再停在「只读」
        self.assertEqual(len(self.rebuilt), 1)
        self.assertEqual(self.rebuilt[0].journal_id, 77)

    def test_deleted_journal_is_recreated_then_rebuilt(self) -> None:
        """日志被删：先建空日志（create_journal），再全量重建。"""
        self._stub_handles()
        calls = {"create": 0, "query": 0}

        def fake_query(handle: int) -> JournalInfo:
            calls["query"] += 1
            if calls["create"] == 0 and calls["query"] == 1:
                raise UsnError(1179, "日志未激活")
            return _JOURNAL

        def fake_create(handle: int, **kwargs) -> None:
            calls["create"] += 1

        self._monkey(engine_mod, "query_journal", fake_query)
        self._monkey(engine_mod, "create_journal", fake_create)
        self.assertTrue(self.manager._recover_usn(self.runtime))  # noqa: SLF001
        self.assertEqual(calls["create"], 1)
        self.assertFalse(self.runtime.readonly)
        self.assertEqual(len(self.rebuilt), 1)

    def test_volume_unreadable_falls_back_to_readonly(self) -> None:
        """连卷句柄都拿不到：才是真的只读。"""
        self._stub_handles(handle_raises=True)
        self.assertTrue(self.manager._recover_usn(self.runtime))  # noqa: SLF001
        self.assertTrue(self.runtime.readonly)
        self.assertEqual(self.rebuilt, [])

    def test_refresh_loop_recovers_on_usn_error(self) -> None:
        """增量循环里的 ``UsnError`` 走恢复（重建），而不是把卷标成只读。"""
        recovered: list[VolumeRuntime] = []
        self.manager._apply_usn = lambda runtime: (_ for _ in ()).throw(  # type: ignore[method-assign]
            UsnError(1181, "日志记录已被删除")
        )

        def fake_recover(runtime: VolumeRuntime) -> bool:
            recovered.append(runtime)
            return True

        self.manager._recover_usn = fake_recover  # type: ignore[method-assign]
        self.manager._stop.set()  # 一拍之后退出循环（_stop.wait 立即返回 True）
        self.manager._refresh_loop()  # noqa: SLF001
        self.assertEqual(recovered, [self.runtime])
        self.assertFalse(self.runtime.readonly)


if __name__ == "__main__":
    unittest.main()