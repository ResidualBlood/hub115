# -*- coding: utf-8 -*-
"""
TMDB 独立持久响应缓存（media_tidy_cache.sqlite）。

设计原则：
  - 独立于 emby_meta.sqlite 存放，确保“只读预览绝不写离线主库”，且不受 --rebuild-master 影响；
  - 仅缓存白名单接口：/tv/{id}、/tv/{id}/season/{n}、/movie/{id}、/find/*（搜索接口不缓存）；
  - 智能 TTL：完结剧集 60 天、连载剧集 3 天（且 next_episode_to_air 到期立即失效）、
    已完播超过 30 天的季 90 天、连载季 2 天、电影 30 天、/find 14 天、404 缓存 3 天；
  - 线程安全（SQLite WAL + 写入锁），任何 IO/SQLite 异常自动优雅降级，绝不中断主流程。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
import zlib
from datetime import date, datetime, timedelta
from typing import Any, Optional

_WHITELIST_PATTERNS = (
    re.compile(r"^/tv/\d+$"),
    re.compile(r"^/tv/\d+/season/\d+$"),
    re.compile(r"^/movie/\d+$"),
    re.compile(r"^/find/[^/]+$"),
)

_SENTINEL_MISS = object()


def is_cacheable_tmdb_path(path: str) -> bool:
    return any(rx.match(path or "") for rx in _WHITELIST_PATTERNS)


def _parse_iso_date(raw: Any) -> Optional[date]:
    s = str(raw or "").strip()[:10]
    if len(s) != 10:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        return None


def compute_tmdb_ttl_seconds(path: str, payload: Any) -> int:
    """按接口类型与剧集播出状态动态计算合理 TTL（秒）。"""
    day = 86400
    if payload is None:
        return 3 * day  # 404 负结果 3 天

    if not isinstance(payload, dict):
        return 7 * day

    today = date.today()

    if re.match(r"^/tv/\d+$", path):
        status = str(payload.get("status") or "").strip().lower()
        if status in ("ended", "canceled", "cancelled"):
            return 60 * day
        # 连载中：若 next_episode_to_air 已到/刚过，给极短 TTL 及时刷新；否则 3 天
        nxt = payload.get("next_episode_to_air")
        if isinstance(nxt, dict):
            nxt_d = _parse_iso_date(nxt.get("air_date"))
            if nxt_d is not None:
                delta_days = (nxt_d - today).days
                if delta_days <= 0:
                    return 6 * 3600  # 当日待刷新
                return min(3 * day, max(12 * 3600, delta_days * day))
        return 3 * day

    if re.match(r"^/tv/\d+/season/\d+$", path):
        eps = payload.get("episodes") or []
        air_dates = [_parse_iso_date(ep.get("air_date")) for ep in eps if isinstance(ep, dict)]
        valid_dates = [d for d in air_dates if d is not None]
        if valid_dates:
            latest = max(valid_dates)
            if latest <= today - timedelta(days=30) and len(valid_dates) == len(eps):
                return 90 * day
        return 2 * day

    if re.match(r"^/movie/\d+$", path):
        return 30 * day

    if path.startswith("/find/"):
        return 14 * day

    return 7 * day


def _is_payload_dynamically_stale(path: str, payload: Any) -> bool:
    """读取时二次检查：连载剧集若 next_episode_to_air 已到期则主动判过期。"""
    if not isinstance(payload, dict):
        return False
    if re.match(r"^/tv/\d+$", path):
        status = str(payload.get("status") or "").strip().lower()
        if status not in ("ended", "canceled", "cancelled"):
            nxt = payload.get("next_episode_to_air")
            if isinstance(nxt, dict):
                nxt_d = _parse_iso_date(nxt.get("air_date"))
                if nxt_d is not None and nxt_d <= date.today():
                    return True
    return False


class TMDBPersistentCache:
    """线程安全的 TMDB 响应持久化 SQLite 缓存。"""

    def __init__(self, db_path: str = ""):
        self.db_path = (db_path or "").strip()
        self.enabled = False
        self._lock = threading.Lock()
        self._conn: Optional[sqlite3.Connection] = None
        self.hits = 0
        self.writes = 0
        if self.db_path:
            self._init_db()

    def _init_db(self) -> None:
        try:
            parent = os.path.dirname(os.path.abspath(self.db_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            conn = sqlite3.connect(self.db_path, timeout=30, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=15000;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tmdb_resp_cache (
                    cache_key    TEXT PRIMARY KEY,
                    path         TEXT NOT NULL,
                    is_null      INTEGER NOT NULL DEFAULT 0,
                    payload_zlib BLOB,
                    expires_at   INTEGER NOT NULL,
                    updated_at   INTEGER NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tmdb_cache_exp ON tmdb_resp_cache(expires_at)")
            conn.commit()
            self._conn = conn
            self.enabled = True
        except Exception as exc:
            print(f"[警告] 初始化 TMDB 持久缓存失败 ({self.db_path})，将仅使用内存缓存: {exc}")
            self.enabled = False

    def get(self, cache_key: str, path: str) -> Any:
        """命中返回反序列化结果（可能是 None 表示 404）；未命中/过期返回 SENTINEL_MISS。"""
        if not self.enabled or self._conn is None or not is_cacheable_tmdb_path(path):
            return _SENTINEL_MISS
        now = int(time.time())
        try:
            with self._lock:
                row = self._conn.execute(
                    "SELECT is_null, payload_zlib, expires_at FROM tmdb_resp_cache WHERE cache_key=?",
                    (cache_key,),
                ).fetchone()
            if not row:
                return _SENTINEL_MISS
            is_null, blob, expires_at = int(row[0]), row[1], int(row[2])
            if expires_at <= now:
                return _SENTINEL_MISS
            if is_null:
                with self._lock:
                    self.hits += 1
                return None
            if not blob:
                return _SENTINEL_MISS
            payload = json.loads(zlib.decompress(blob).decode("utf-8"))
            if _is_payload_dynamically_stale(path, payload):
                return _SENTINEL_MISS
            with self._lock:
                self.hits += 1
            return payload
        except Exception:
            return _SENTINEL_MISS

    def put(self, cache_key: str, path: str, payload: Any) -> None:
        if not self.enabled or self._conn is None or not is_cacheable_tmdb_path(path):
            return
        now = int(time.time())
        ttl = compute_tmdb_ttl_seconds(path, payload)
        expires_at = now + max(60, ttl)
        is_null = 1 if payload is None else 0
        blob = None
        if not is_null:
            raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            blob = zlib.compress(raw, level=6)
        try:
            with self._lock:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO tmdb_resp_cache
                        (cache_key, path, is_null, payload_zlib, expires_at, updated_at)
                    VALUES (?,?,?,?,?,?)
                    """,
                    (cache_key, path, is_null, blob, expires_at, now),
                )
                self._conn.commit()
                self.writes += 1
        except sqlite3.Error:
            pass

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None
            self.enabled = False


SENTINEL_MISS = _SENTINEL_MISS
