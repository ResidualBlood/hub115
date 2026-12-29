# -*- coding: utf-8 -*-
"""
GD -> 115 实体上传并发护栏、固定内存缓冲池与全局字节限速器（budget.py）：
  - TransferBudget  : 硬限制同时实体上传文件数 <=5、单文件 OSS 上传通道 <=2、全局活跃传输总连接 <=10；
  - BufferPool      : 固定大小可复用 bytearray 池（默认 16 MiB/槽，零重复分配与自然背压，内存峰值可控）；
  - ByteRateLimiter : 全局平滑带宽限速（MB/s，0=不限），在 GD 读取端限流即可同步约束上传速率。
"""

from __future__ import annotations

import queue
import threading
import time
from typing import Optional


class TransferBudget:
    """
    统一按 115 OSS 上传连接数约束实体上传并发（Google Drive 下载流独立不占 115 配额）：
      - max_files     : 同时处于实体上传阶段的文件数（1..10，默认 5；sequential 模式下通过多文件并行拉满带宽）
      - lanes_per_file: 单文件 OSS 上传通道（sequential + x-oss-enable-sha1 模式下强制单通道顺序上传）
      - max_threads   : 全局 115 OSS 并发上传通道总数上限（1..16，默认 10）
    """

    def __init__(self, *, max_files: int = 5, lanes_per_file: int = 1, max_threads: int = 10):
        self.max_files = max(1, min(10, int(max_files or 5)))
        self.lanes_per_file = max(1, min(2, int(lanes_per_file or 1)))
        self.max_threads = max(1, min(16, int(max_threads or 10)))

        self._conn_lock = threading.Condition(threading.Lock())
        self._files_active = 0
        self._pending_files = 0
        self._conn_used = 0  # 仅统计 115 OSS 上传通道数
        self._extra_lanes = 0

    def update_limits(
        self,
        *,
        max_files: Optional[int] = None,
        lanes_per_file: Optional[int] = None,
        max_threads: Optional[int] = None,
    ) -> dict[str, int]:
        """运行时热更新并发限制，立刻唤醒等待中的上传槽位并触发多余额外通道在分片边界优雅让渡。"""
        with self._conn_lock:
            if max_files is not None:
                self.max_files = max(1, min(10, int(max_files or 5)))
            if lanes_per_file is not None:
                self.lanes_per_file = max(1, min(2, int(lanes_per_file or 1)))
            if max_threads is not None:
                self.max_threads = max(1, min(16, int(max_threads or 10)))
            self._conn_lock.notify_all()
            return {
                "max_files": self.max_files,
                "lanes_per_file": self.lanes_per_file,
                "max_threads": self.max_threads,
            }

    def acquire_file_base(self, stop_event: Optional[threading.Event] = None) -> bool:
        """获取 1 个文件槽位 + 1 条基础 OSS 上传通道令牌（支持运行中热扩缩容）。"""
        with self._conn_lock:
            self._pending_files += 1
            try:
                while True:
                    if stop_event is not None and stop_event.is_set():
                        return False
                    if self._files_active < self.max_files and (self._conn_used + 1) <= self.max_threads:
                        self._files_active += 1
                        self._conn_used += 1
                        return True
                    self._conn_lock.wait(timeout=0.5)
            finally:
                self._pending_files = max(0, self._pending_files - 1)

    def release_file_base(self) -> None:
        with self._conn_lock:
            self._files_active = max(0, self._files_active - 1)
            self._conn_used = max(0, self._conn_used - 1)
            self._conn_lock.notify_all()

    def try_acquire_extra_lane(self) -> bool:
        """若全局 OSS 上传通道数未达上限（<=10）、单文件允许 2 通道且不影响排队文件基础槽位，申请第 2 条 OSS 上传通道。"""
        with self._conn_lock:
            if self.lanes_per_file < 2:
                return False
            # 若已有更多文件排队且尚未达到 max_files，至少为下一个待起飞文件保留 1 条基础 OSS 通道
            if self._pending_files > 0 and self._files_active < self.max_files:
                if (self._conn_used + 1 + 1) > self.max_threads:
                    return False
            if (self._conn_used + 1) <= self.max_threads:
                self._conn_used += 1
                self._extra_lanes += 1
                return True
        return False

    def should_yield_extra_lane(self) -> bool:
        """分片边界检查：若已调高 max_files 或调低 lanes_per_file/max_threads，让出多余的第 2 通道以便拉起排队文件。"""
        with self._conn_lock:
            if self._extra_lanes <= 0:
                return False
            if self.lanes_per_file < 2 or self._conn_used > self.max_threads:
                return True
            if self._pending_files > 0 and self._files_active < self.max_files and (self._conn_used + 1) > self.max_threads:
                return True
            return False

    def release_extra_lane(self) -> None:
        with self._conn_lock:
            self._extra_lanes = max(0, self._extra_lanes - 1)
            self._conn_used = max(0, self._conn_used - 1)
            self._conn_lock.notify_all()


class BufferPool:
    """固定分片大小的预分配内存池，利用有界阻塞队列自动形成下载->上传背压，避免大文件 OOM。"""

    def __init__(self, slot_size: int, max_slots: int):
        self.slot_size = max(1024 * 1024, int(slot_size))
        self.max_slots = max(2, int(max_slots))
        self._q: queue.Queue[bytearray] = queue.Queue(maxsize=self.max_slots)
        self._lock = threading.Lock()
        self._allocated = 0

    def acquire(self, stop_event: Optional[threading.Event] = None) -> Optional[bytearray]:
        try:
            return self._q.get_nowait()
        except queue.Empty:
            pass
        with self._lock:
            if self._allocated < self.max_slots:
                self._allocated += 1
                return bytearray(self.slot_size)
        while True:
            if stop_event is not None and stop_event.is_set():
                return None
            try:
                return self._q.get(timeout=0.5)
            except queue.Empty:
                continue

    def release(self, buf: bytearray) -> None:
        if len(buf) != self.slot_size:
            return
        try:
            self._q.put_nowait(buf)
        except queue.Full:
            pass

    def usage(self) -> tuple[int, int]:
        """返回 (当前占用槽位数, 最大槽位数)，供实时遥测展示缓冲水位。"""
        with self._lock:
            alloc = self._allocated
        idle = self._q.qsize()
        return max(0, alloc - idle), self.max_slots


class ByteRateLimiter:
    """全局字节令牌桶限速器（mbps <= 0 时为无开销直通）。"""

    def __init__(self, mbps: float = 0.0):
        self._bps = max(0.0, float(mbps or 0.0)) * 1_000_000.0
        self._burst = max(256 * 1024.0, self._bps * 0.5) if self._bps > 0 else 0.0
        self._tokens = self._burst
        self._last = time.monotonic()
        self._lock = threading.Lock()

    @property
    def bps(self) -> float:
        with self._lock:
            return float(self._bps)

    def set_mbps(self, mbps: float) -> None:
        """运行时热更新带宽限速（<=0 表示不限速）。"""
        with self._lock:
            self._bps = max(0.0, float(mbps or 0.0)) * 1_000_000.0
            self._burst = max(256 * 1024.0, self._bps * 0.5) if self._bps > 0 else 0.0
            self._tokens = min(self._tokens, self._burst)
            self._last = time.monotonic()

    def wait(self, nbytes: int, stop_event: Optional[threading.Event] = None) -> None:
        if nbytes <= 0:
            return
        with self._lock:
            if self._bps <= 0:
                return
        rem = float(nbytes)
        while rem > 0:
            if stop_event is not None and stop_event.is_set():
                return
            with self._lock:
                if self._bps <= 0:
                    return
                now = time.monotonic()
                elapsed = max(0.0, now - self._last)
                self._last = now
                self._tokens = min(self._burst, self._tokens + elapsed * self._bps)
                take = min(rem, self._tokens)
                self._tokens -= take
                rem -= take
                if rem <= 0:
                    return
                sleep_s = min(0.25, rem / self._bps)
            time.sleep(max(0.005, sleep_s))


__all__ = ["TransferBudget", "BufferPool", "ByteRateLimiter"]
