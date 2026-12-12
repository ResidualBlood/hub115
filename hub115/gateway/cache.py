# -*- coding: utf-8 -*-
"""
进程内线程安全直链 LRU 缓存 + 单飞去重（纯 Python 标准库）。

设计原则：
  - 直链短命且敏感，仅驻留进程内存，绝不落盘；
  - 缓存键为 (account_key, pickcode, ua_fp)，其中 ua_fp = sha1(原始 User-Agent)[:16]；
    确保 Emby ffprobe (Lavf)、Infuse、VidHub、mpv 各自拿到与自身 UA 严格绑定的 115 CDN 直链；
  - 单飞去重（Singleflight）：并发到达的同一 (account_key, pickcode, ua_fp) 请求仅向 115 发起 1 次 downurl。
"""

from __future__ import annotations

import hashlib
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Optional

from ..core.contracts import DirectLink


def ua_fingerprint(user_agent: str) -> str:
    return hashlib.sha1(str(user_agent or "").encode("utf-8", errors="replace")).hexdigest()[:16]


class _Flight:
    __slots__ = ("event", "result", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: Optional[DirectLink] = None
        self.error: Optional[BaseException] = None


class DirectLinkCache:
    """线程安全内存 LRU 直链缓存，内置单飞去重与按账号/文件失效摘除。"""

    def __init__(self, *, max_entries: int = 10000, ttl_seconds: float = 900.0):
        self.max_entries = max(64, int(max_entries))
        self.ttl_seconds = max(15.0, float(ttl_seconds))
        self._lock = threading.Lock()
        self._store: OrderedDict[tuple[str, str, str], DirectLink] = OrderedDict()
        self._flights: dict[tuple[str, str, str], _Flight] = {}

    def __len__(self) -> int:
        with self._lock:
            return len(self._store)

    def get(self, account_key: str, pickcode: str, user_agent: str) -> Optional[DirectLink]:
        key = (str(account_key), str(pickcode), ua_fingerprint(user_agent))
        now = time.monotonic()
        with self._lock:
            link = self._store.get(key)
            if link is None:
                return None
            if link.expires_at <= now:
                self._store.pop(key, None)
                return None
            self._store.move_to_end(key)
            return link

    def get_or_fetch(
        self,
        account_key: str,
        pickcode: str,
        user_agent: str,
        fetcher: Callable[[], DirectLink],
    ) -> tuple[DirectLink, bool]:
        """
        获取缓存直链；未命中时通过单飞锁保证同一 key 仅执行一次 fetcher()。
        返回 (DirectLink, cache_hit)。
        """
        key = (str(account_key), str(pickcode), ua_fingerprint(user_agent))
        now = time.monotonic()
        leader = False
        flight: Optional[_Flight] = None

        with self._lock:
            link = self._store.get(key)
            if link is not None:
                if link.expires_at > now:
                    self._store.move_to_end(key)
                    return link, True
                self._store.pop(key, None)
            existing = self._flights.get(key)
            if existing is not None:
                flight = existing
            else:
                flight = _Flight()
                self._flights[key] = flight
                leader = True

        if not leader:
            assert flight is not None
            flight.event.wait(timeout=65.0)
            if flight.error is not None:
                raise flight.error
            if flight.result is not None:
                return flight.result, True
            raise TimeoutError("等待并发直链请求超时")

        assert flight is not None
        try:
            fresh = fetcher()
            with self._lock:
                self._store[key] = fresh
                self._store.move_to_end(key)
                while len(self._store) > self.max_entries:
                    self._store.popitem(last=False)
                flight.result = fresh
            return fresh, False
        except BaseException as exc:
            flight.error = exc
            raise
        finally:
            with self._lock:
                self._flights.pop(key, None)
            flight.event.set()

    def invalidate(self, account_key: str, pickcode: Optional[str] = None) -> int:
        """摘除指定账号（或指定账号下某 pickcode）的全部缓存直链，返回移除条数。"""
        ak = str(account_key)
        pc = None if pickcode is None else str(pickcode)
        removed = 0
        with self._lock:
            for k in list(self._store.keys()):
                if k[0] == ak and (pc is None or k[1] == pc):
                    self._store.pop(k, None)
                    removed += 1
        return removed


__all__ = ["ua_fingerprint", "DirectLinkCache"]
