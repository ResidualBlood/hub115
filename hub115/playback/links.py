# -*- coding: utf-8 -*-
"""
Phase 2 直链 30 分钟滑动续期缓存 + 单飞去重 + 30 分钟防穿透负缓存（100% 纯标准库，绝不落盘）。
"""

from __future__ import annotations

import hashlib
import threading
import time
import urllib.parse
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Optional

from ..core.contracts import DirectLink


def ua_fingerprint(user_agent: str) -> str:
    return hashlib.sha1(str(user_agent or "").encode("utf-8", errors="replace")).hexdigest()[:16]


def _extract_url_hard_expiry(url: str, *, created_wall: float, default_max_sec: float = 5400.0) -> float:
    """从 115 直链 URL 的 t= 时间戳推导绝对过期上限（留 300s 安全裕量），防止滑动续期无限延长导致 403 死循环。"""
    cap = created_wall + max(1800.0, float(default_max_sec))
    try:
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(str(url)).query)
        t_vals = qs.get("t") or qs.get("expires") or []
        if t_vals and str(t_vals[0]).isdigit():
            t_ts = float(int(t_vals[0]))
            # 仅当 t 为合理的未来 Unix 秒级时间戳（10 分钟 ~ 24 小时内）时采纳
            if created_wall + 300.0 < t_ts < created_wall + 86400.0:
                return min(cap, t_ts - 300.0)
    except Exception:
        pass
    return cap


@dataclass
class _CacheEntry:
    link: DirectLink
    account_key: str
    account_name: str
    pickcode: str
    sha1: str
    file_name: str
    ua_fp: str
    client_type: str
    created_at: float
    last_hit_at: float
    expires_mono: float
    hard_exp: float
    hits: int = 0


class _Flight:
    __slots__ = ("event", "result", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: Optional[DirectLink] = None
        self.error: Optional[BaseException] = None


class SlidingLinkCache:
    """
    线程安全 30 分钟动态滑动续期直链 LRU 缓存：
      - 每次命中自动将过期时间重置回满 ttl_seconds（默认 1800s）；
      - 同 (account_key, pickcode, ua_fp) 并发请求单飞去重；
      - 支持管理面板查看条目列表与精准/全量手动清理。
    """

    def __init__(self, *, max_entries: int = 10000, ttl_seconds: float = 1800.0):
        self.max_entries = max(64, int(max_entries))
        self.ttl_seconds = max(30.0, float(ttl_seconds))
        self._lock = threading.Lock()
        self._store: OrderedDict[tuple[str, str, str], _CacheEntry] = OrderedDict()
        self._flights: dict[tuple[str, str, str], _Flight] = {}

    def __len__(self) -> int:
        with self._lock:
            return len(self._store)

    def get_or_fetch(
        self,
        *,
        account_key: str,
        account_name: str,
        pickcode: str,
        sha1: str,
        file_name: str,
        user_agent: str,
        client_type: str,
        fetcher: Callable[[], DirectLink],
    ) -> tuple[DirectLink, bool]:
        ufp = ua_fingerprint(user_agent)
        key = (str(account_key), str(pickcode), ufp)
        now_m = time.monotonic()
        now_w = time.time()
        leader = False
        flight: Optional[_Flight] = None

        with self._lock:
            ent = self._store.get(key)
            if ent is not None:
                if ent.expires_mono > now_m and now_w < ent.hard_exp:
                    # 滑动续期：受 hard_exp 绝对硬上限约束，绝不超过 115 直链真实有效期
                    ent.expires_mono = now_m + self.ttl_seconds
                    ent.last_hit_at = now_w
                    ent.hits += 1
                    self._store.move_to_end(key)
                    return ent.link, True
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
            flight.event.wait(timeout=35.0)
            if flight.error is not None:
                raise flight.error
            if flight.result is not None:
                return flight.result, True
            raise TimeoutError("等待并发直链请求超时")

        assert flight is not None
        try:
            fresh = fetcher()
            now_m2 = time.monotonic()
            now_w2 = time.time()
            hard_exp = _extract_url_hard_expiry(
                fresh.url,
                created_wall=now_w2,
                default_max_sec=max(5400.0, self.ttl_seconds * 2.0),
            )
            entry = _CacheEntry(
                link=fresh,
                account_key=str(account_key),
                account_name=str(account_name),
                pickcode=str(pickcode),
                sha1=str(sha1),
                file_name=str(file_name),
                ua_fp=ufp,
                client_type=str(client_type),
                created_at=now_w2,
                last_hit_at=now_w2,
                expires_mono=now_m2 + self.ttl_seconds,
                hard_exp=hard_exp,
                hits=0,
            )
            with self._lock:
                self._store[key] = entry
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

    def invalidate(
        self,
        *,
        account_key: Optional[str] = None,
        pickcode: Optional[str] = None,
        ua_fp: Optional[str] = None,
    ) -> int:
        removed = 0
        with self._lock:
            for k in list(self._store.keys()):
                if account_key is not None and k[0] != str(account_key):
                    continue
                if pickcode is not None and k[1] != str(pickcode):
                    continue
                if ua_fp is not None and k[2] != str(ua_fp):
                    continue
                self._store.pop(k, None)
                removed += 1
        return removed

    def list_entries(self, limit: int = 200) -> list[dict[str, Any]]:
        now_m = time.monotonic()
        now_w = time.time()
        out: list[dict[str, Any]] = []
        with self._lock:
            dead: list[tuple[str, str, str]] = []
            for k, ent in reversed(self._store.items()):
                rem = min(ent.expires_mono - now_m, ent.hard_exp - now_w)
                if rem <= 0:
                    dead.append(k)
                    continue
                if len(out) < limit:
                    out.append(
                        {
                            "account_key": ent.account_key,
                            "account_name": ent.account_name,
                            "pickcode": ent.pickcode,
                            "sha1": ent.sha1,
                            "file_name": ent.file_name,
                            "ua_fp": ent.ua_fp,
                            "client_type": ent.client_type,
                            "hits": ent.hits,
                            "ttl_left": int(rem),
                            "created_at": int(ent.created_at),
                            "last_hit_at": int(ent.last_hit_at),
                        }
                    )
            for k in dead:
                self._store.pop(k, None)
        return out


class NegativeCache:
    """防穿透负缓存：确认云端丢失或不可秒传的文件默认锁定 30 分钟，防止重复重试打爆大号。"""

    def __init__(self, *, ttl_seconds: float = 1800.0, max_entries: int = 4096):
        self.ttl_seconds = max(30.0, float(ttl_seconds))
        self.max_entries = max(64, int(max_entries))
        self._lock = threading.Lock()
        # key -> (reason, file_name, expires_mono, created_wall, hits)
        self._items: OrderedDict[str, list[Any]] = OrderedDict()

    def get(self, key: str) -> Optional[str]:
        now = time.monotonic()
        with self._lock:
            it = self._items.get(key)
            if it is None:
                return None
            if it[2] <= now:
                self._items.pop(key, None)
                return None
            it[4] += 1
            return str(it[0])

    def put(self, key: str, reason: str, *, file_name: str = "", ttl: Optional[float] = None) -> None:
        exp = time.monotonic() + (self.ttl_seconds if ttl is None else max(15.0, float(ttl)))
        with self._lock:
            self._items[key] = [str(reason), str(file_name), exp, int(time.time()), 0]
            self._items.move_to_end(key)
            while len(self._items) > self.max_entries:
                self._items.popitem(last=False)

    def clear(self, key: Optional[str] = None) -> int:
        with self._lock:
            if key is None:
                n = len(self._items)
                self._items.clear()
                return n
            return 1 if self._items.pop(key, None) is not None else 0

    def list_entries(self, limit: int = 200) -> list[dict[str, Any]]:
        now = time.monotonic()
        out: list[dict[str, Any]] = []
        with self._lock:
            dead: list[str] = []
            for k, it in reversed(self._items.items()):
                rem = it[2] - now
                if rem <= 0:
                    dead.append(k)
                    continue
                if len(out) < limit:
                    out.append(
                        {
                            "key": k,
                            "reason": it[0],
                            "file_name": it[1],
                            "ttl_left": int(rem),
                            "created_at": it[3],
                            "hits": it[4],
                        }
                    )
            for k in dead:
                self._items.pop(k, None)
        return out


__all__ = ["ua_fingerprint", "SlidingLinkCache", "NegativeCache"]
