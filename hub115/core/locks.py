# -*- coding: utf-8 -*-
"""
hub115 三把跨进程协同锁（全局有序 A -> W，绝不死锁）：
  - A（账号锁）      : P115AccountLock(uid) —— 保护 115 账号写/拉树/生活事件网络阶段；
  - W（本地写锁）    : hub_write_lock(cfg) —— 保护 tree_cache / master_* / 本地 STRM 落盘阶段；
  - L（life 单实例锁）: life_singleton_lock(cfg) —— 防止面板线程与 CLI 守护进程同时跑 life。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

from api115 import P115AccountLock

from .config import HubConfig

LogFn = Callable[[str], None]

_WRITE_THREAD_LOCKS_GUARD = threading.Lock()
_WRITE_THREAD_LOCKS: dict[str, threading.Lock] = {}


class AccountLockBusyError(RuntimeError):
    """同账号进程锁 (A) 被其他实例占用且等待超时（CLI 映射为退出码 75）。"""


class WriteLockBusyError(RuntimeError):
    """本地写锁 (W) 被其他实例占用且等待超时（CLI 映射为退出码 75）。"""


class LifeSingletonBusyError(RuntimeError):
    """生活事件单实例锁 (L) 已被占用（CLI 映射为退出码 75）。"""


def _get_thread_lock(key: str) -> threading.Lock:
    with _WRITE_THREAD_LOCKS_GUARD:
        lk = _WRITE_THREAD_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _WRITE_THREAD_LOCKS[key] = lk
        return lk


def acquire_lock_with_wait(
    lock_id: str,
    *,
    lock_dir: Optional[Path] = None,
    wait_seconds: float = 0.0,
    busy_exc_cls: type[RuntimeError] = AccountLockBusyError,
    label: str = "115 账号锁",
    logger: Optional[LogFn] = None,
) -> P115AccountLock:
    """带等待重试获取 P115AccountLock 跨进程锁；超时抛出 busy_exc_cls。"""
    deadline = time.monotonic() + max(0.0, float(wait_seconds or 0.0))
    warned = False
    while True:
        lock = P115AccountLock(lock_id, lock_dir=lock_dir, enabled=True)
        try:
            lock.__enter__()
            return lock
        except RuntimeError as exc:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise busy_exc_cls(f"{label}被占用，等待 {wait_seconds:.0f}s 超时，请稍后重试：{exc}") from exc
            if not warned and logger:
                logger(f"[hub115] {label} ({lock_id}) 被占用，等待最多 {wait_seconds:.0f}s...")
                warned = True
            time.sleep(min(1.5, remaining))


@contextmanager
def hub_write_lock(
    cfg: HubConfig,
    *,
    wait_seconds: float = 300.0,
    logger: Optional[LogFn] = None,
) -> Iterator[None]:
    """
    本地写锁 (W)：进程内线程锁 + 跨进程文件锁，保护本地 tree_cache / DB / STRM 落盘原子性。
    铁律：持有 W 时绝不再申请账号锁 A（始终按 A -> W 顺序获取）。
    """
    lock_dir = cfg.db_path.parent
    lock_dir.mkdir(parents=True, exist_ok=True)
    tkey = str(lock_dir.resolve())
    tlock = _get_thread_lock(tkey)
    deadline = time.monotonic() + max(0.0, float(wait_seconds or 0.0))
    acquired_t = tlock.acquire(timeout=max(0.05, float(wait_seconds or 0.0)))
    if not acquired_t:
        raise WriteLockBusyError(f"本地写锁 (线程) 被占用，等待 {wait_seconds:.0f}s 超时")
    proc_lock: Optional[P115AccountLock] = None
    try:
        rem = max(0.0, deadline - time.monotonic())
        proc_lock = acquire_lock_with_wait(
            "hub115-write",
            lock_dir=lock_dir,
            wait_seconds=rem,
            busy_exc_cls=WriteLockBusyError,
            label="本地写锁",
            logger=logger,
        )
        yield
    finally:
        if proc_lock is not None:
            try:
                proc_lock.__exit__(None, None, None)
            except Exception:
                pass
        tlock.release()


@contextmanager
def life_singleton_lock(cfg: HubConfig, *, wait_seconds: float = 0.0, logger: Optional[LogFn] = None) -> Iterator[None]:
    """生活事件增量单实例锁 (L)：默认非阻塞，防止重复运行 life；落盘同步也持有它（L -> A -> W），与 tick 互斥。"""
    lock_dir = cfg.db_path.parent
    lock_dir.mkdir(parents=True, exist_ok=True)
    proc_lock = acquire_lock_with_wait(
        "hub115-life",
        lock_dir=lock_dir,
        wait_seconds=wait_seconds,
        busy_exc_cls=LifeSingletonBusyError,
        label="生活事件单实例锁",
        logger=logger,
    )
    try:
        yield
    finally:
        try:
            proc_lock.__exit__(None, None, None)
        except Exception:
            pass


_MAINT_LOCK = threading.Lock()
_MAINT_ACTIVE = False


def is_maintenance() -> bool:
    """是否正处于配置迁移/回滚维护状态（各后台调度器与写接口均应主动避让）。"""
    return _MAINT_ACTIVE


def enter_maintenance() -> bool:
    """原子进入维护态；若已在维护态返回 False 防止重入。"""
    global _MAINT_ACTIVE
    with _MAINT_LOCK:
        if _MAINT_ACTIVE:
            return False
        _MAINT_ACTIVE = True
        return True


def leave_maintenance() -> None:
    """退出维护态。"""
    global _MAINT_ACTIVE
    with _MAINT_LOCK:
        _MAINT_ACTIVE = False


__all__ = [
    "AccountLockBusyError",
    "WriteLockBusyError",
    "LifeSingletonBusyError",
    "acquire_lock_with_wait",
    "hub_write_lock",
    "life_singleton_lock",
    "is_maintenance",
    "enter_maintenance",
    "leave_maintenance",
]
