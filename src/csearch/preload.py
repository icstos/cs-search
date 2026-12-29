"""后台预加载：把重依赖的导入从启动关键路径上摘下来。

为什么要这么做（时序依据，改前先读）：

``main.py`` → ``ui.run(boot)`` 内部的顺序是
``asyncio.run`` → ``FletSocketServer.start()``（**这一步才去拉起桌面客户端 flet.exe**）
→ 客户端连上后才回调 ``boot``。也就是说，**模块导入全部发生在客户端进程启动之前**，
两者是纯串行关系。而本项目的导入里，真正的大头都不在 flet 上：

- ``dissect.ntfs``（MFT 结构解析，连带 ``dissect.cstruct`` / ``dissect.util``） ~0.2s

在导入期就把它们丢给守护线程去做，主线程立刻返回并进入 ``ui.run``，于是
「拉起并初始化桌面客户端」这段时间被拿来做导入，二者并行。实测可省下约 0.6~0.9s
的开窗时间（取决于客户端自身启动快慢）。

其余重依赖（``sqlmodel`` / ``pystray`` / ``Pillow`` / ``pynput``）本身在各自模块里就是「用到才导入」，它们的第一使用点都在启动后的
后台线程中（运行历史建表、托盘与热键拉起），因此不占用启动关键路径。

使用方式：
- ``start()`` 在 ``csearch.bootstrap`` 模块导入时调用（即 ``ui.run`` 之前）；
- ``wait()`` 在首帧占位组件里等待完成（放到线程池里等，别阻塞事件循环）；
- 导入异常在守护线程里直接打印回溯（便于开发排查），但不阻断主线程与预热闸门。
"""

from __future__ import annotations

import importlib
import threading

# 需要预热的重模块：按「导入图顺序」排列，避免重复触发同一棵子树。
# 注意 csearch.infra 是懒加载门面（包导入本身不拉子模块），所以这里显式列出
# 启动期真正会用到的实现模块 —— 否则预热线程只导入了空壳，重依赖会挪到 boot 主线程。
_MODULES: tuple[str, ...] = (
    "dissect.ntfs",                # MFT / NTFS 结构解析（索引内核的底层）
    "csearch.infra.background_factory",
    "csearch.infra.content",       # 内容索引（含 mftidx 引擎）
    "csearch.infra.event_bus",
    "csearch.infra.file_ops",
    "csearch.infra.json_store",
    "csearch.infra.mftidx.engine",
    "csearch.infra.notifier",
    "csearch.infra.run_history",
    "csearch.infra.tray",
    "csearch.infra.ui_events",
    "csearch.infra.ui_theme",
    "csearch.infra.ui_window",
    "csearch.infra.wheel",
    "csearch.infra.win32",
    "csearch.service",             # 服务层门面
    "csearch.viewmodel",           # 视图模型层门面
    "csearch.view.app",            # 界面根组件
)

_done = threading.Event()
_thread: threading.Thread | None = None


def _run() -> None:
    try:
        for name in _MODULES:
            importlib.import_module(name)
    finally:
        # 异常照常回溯到 stderr（开发期可见），但闸门必须放行，否则首帧永久卡在占位页
        _done.set()


def start() -> None:
    """启动预加载线程（幂等）。"""
    global _thread
    if _thread is not None:
        return
    _thread = threading.Thread(target=_run, name="csearch-preload", daemon=True)
    _thread.start()


def done() -> bool:
    """预加载是否已结束（无论成功失败）。"""
    return _done.is_set()


def wait(timeout: float | None = None) -> bool:
    """等待预加载结束（阻塞）。调用方应放在 ``asyncio.to_thread`` 里。"""
    return _done.wait(timeout)
