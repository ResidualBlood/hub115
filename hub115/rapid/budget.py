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
    统一按网络连接数约束实体上传并发：
      - max_files     : 同时处于实体上传阶段的文件数（1..5，默认 3）
      - lanes_per_file: 单文件 OSS 并发分片上传通道（1..2，默认 2；GD 固定 1 条持续流）
      - max_threads   : 全局 GD 流 + OSS 上传通道总数硬上限（<= 10）
    """

    def __init__(self, *, max_files: int = 3, lanes_per_file: int = 2, max_threads: int = 10):
        self.max_files = max(1, min(5, int(max_files or 3)))
        self.lanes_per_file = max(1, min(2, int(lanes_per_file or 2)))
        self.max_threads = max(2, min(10, int(max_threads or 10)))

        self._file_sem = threading.Semaphore(self.max_files)
        self._conn_lock = threading.Condition(threading.Lock())
        self._conn_used = 0

    def acquire_file_base(self, stop_event: Optional[threading.Event] = None) -> bool:
        """获取 1 个文件槽位 + 2 条基础连接令牌（1 条 GD 下载流 + 1 条 OSS 上传通道）。"""
        while True:
            if stop_event is not None and stop_event.is_set():
                return False
            if self._file_sem.acquire(timeout=0.5):
                break
        with self._conn_lock:
            while (self._conn_used + 2) > self.max_threads:
                if stop_event is not None and stop_event.is_set():
                    self._file_sem.release()
                    return False
                self._conn_lock.wait(timeout=0.5)
            self._conn_used += 2
        return True

    def release_file_base(self) -> None:
        with self._conn_lock:
            self._conn_used = max(0, self._conn_used - 2)
            self._conn_lock.notify_all()
        self._file_sem.release()

    def try_acquire_extra_lane(self) -> bool:
        """若全局总连接数未达上限（<=10）且单文件允许 2 通道，非阻塞申请第 2 条 OSS 上传通道。"""
        if self.lanes_per_file < 2:
            return False
        with self._conn_lock:
            if (self._conn_used + 1) <= self.max_threads:
                self._conn_used += 1
                return True
        return False

    def release_extra_lane(self) -> None:
        with self._conn_lock:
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


class ByteRateLimiter:
    """全局字节令牌桶限速器（mbps <= 0 时为无开销直通）。"""

    def __init__(self, mbps: float = 0.0):
        self._bps = max(0.0, float(mbps or 0.0)) * 1_000_000.0
        self._burst = max(256 * 1024.0, self._bps * 0.5) if self._bps > 0 else 0.0
        self._tokens = self._burst
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def wait(self, nbytes: int, stop_event: Optional[threading.Event] = None) -> None:
        if self._bps <= 0 or nbytes <= 0:
            return
        rem = float(nbytes)
        while rem > 0:
            if stop_event is not None and stop_event.is_set():
                return
            with self._lock:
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
