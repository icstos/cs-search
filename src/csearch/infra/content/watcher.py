"""变更汇流（目录监听的消费端）：把 FRN 索引 USN 增量线程推来的变更合并成批。

为什么不用 watchdog 之类的目录监听库（改前先读）：FRN 索引本身就订阅了 NTFS 的
USN Change Journal —— 那是**内核级的目录监听**：跨进程有效（别的程序改文件也看得到）、
不漏事件、不需要为每个内容文件夹再开文件句柄、不依赖第三方库。再叠一层用户态监听
只会重复且更弱。所以本模块**零第三方依赖**，只做两件事：

* 线程安全地汇集变更（同一卷的同一 FRN 去重；目录事件升级为「整卷复核」）；
* 提供带**安静期**的等待（防抖）：一次保存 / 复制 / 解压会连着来几十条 USN 记录，
  等安静 ``debounce`` 秒再一起处理，避免每条变更都去读一次盘。磁盘一直忙时
  最多等 ``MAX_DEBOUNCE_WAIT`` 秒就必须开工，不能无限期被饿死。

生产端跑在 USN 增量线程上（必须极快：只入队 + 唤醒，不做 IO）；消费端是内容引擎
的唯一后台工作线程。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field

#: 防抖的最长等待（秒）：事件不断时也不能无限期拖延
MAX_DEBOUNCE_WAIT = 3.0


@dataclass
class Work:
    """一次取走的待处理工作。"""

    #: 卷根 → 发生变化的文件 FRN 集合
    frns: dict[str, set[int]] = field(default_factory=dict)
    #: 需要整卷对齐（与 FRN 索引重新比对）的卷根
    rescans: set[str] = field(default_factory=set)
    #: 引擎级请求："scope"（范围 / 上限变了）/ "rebuild"（丢弃重建）/ "flush"（落盘间隔变了）
    flags: set[str] = field(default_factory=set)
    #: 监听已关闭（引擎退出）
    closed: bool = False

    def empty(self) -> bool:
        return not (self.frns or self.rescans or self.flags or self.closed)


class ChangeWatcher:
    """线程安全的变更汇流 + 防抖等待（生产者 / 单一消费者）。"""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._frns: dict[str, set[int]] = {}
        self._rescans: set[str] = set()
        self._flags: set[str] = set()
        self._closed = False
        self._touched = 0.0  # 最近一次收到变更的时刻（monotonic）

    # ------------------------------------------------------------------ 生产端
    def push(self, root: str, frns: Iterable[int] = (), rescan: bool = False) -> None:
        """推入一批变更（USN 线程调用；必须很快）。"""
        with self._cond:
            if rescan:
                self._rescans.add(root)
            if frns:
                self._frns.setdefault(root, set()).update(frns)
            self._touched = time.monotonic()
            self._cond.notify_all()

    def request(self, flag: str) -> None:
        """引擎级请求（配置变更 / 重建）。"""
        with self._cond:
            self._flags.add(flag)
            self._touched = time.monotonic()
            self._cond.notify_all()

    def close(self) -> None:
        """关闭监听（退出）：唤醒等待中的消费者并让它结束。"""
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    # ------------------------------------------------------------------ 消费端
    def _has_work(self) -> bool:
        return bool(self._frns or self._rescans or self._flags)

    def take(self, timeout: float | None, debounce: float = 0.0) -> Work:
        """等有工作 → 再等安静期（防抖）→ 一次取走全部工作并清空。

        Args:
            timeout: 无工作时的最长等待（秒）；``None`` 表示一直等。超时返回空
                :class:`Work`（消费端据此做定时落盘之类的周期任务）。
            debounce: 安静期（秒）：收到最后一条变更后再等这么久才开工；期间再来变更
                会顺延（总等待不超过 ``MAX_DEBOUNCE_WAIT``）。

        Returns:
            本次取走的工作；监听已关闭时 ``closed=True``。
        """
        with self._cond:
            if not self._has_work() and not self._closed:
                self._cond.wait(timeout)
            if not self._has_work():
                return Work(closed=self._closed)
            if debounce > 0 and not self._closed:
                limit = time.monotonic() + MAX_DEBOUNCE_WAIT
                while not self._closed:
                    remaining = min(self._touched + debounce, limit) - time.monotonic()
                    if remaining <= 0:
                        break
                    self._cond.wait(remaining)
            work = Work(
                frns=self._frns,
                rescans=self._rescans,
                flags=self._flags,
                closed=self._closed,
            )
            self._frns = {}
            self._rescans = set()
            self._flags = set()
            return work