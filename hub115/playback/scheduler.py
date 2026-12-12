# -*- coding: utf-8 -*-
"""
Phase 2 负载均衡四级调度 + 实时会话追踪 + 并发红线与速率防刷保护。
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Optional

from ..core.db import connect, utc_now_iso
from .accounts import AccountInfo, AccountManager


@dataclass
class ActiveSession:
    session_key: str
    emby_user_id: str
    emby_user_name: str
    account_id: int
    account_name: str
    item_id: str
    sha1: str
    file_name: str
    tier: str
    client_type: str
    ua: str
    ip: str
    started_at: float
    last_active_at: float


class SessionTracker:
    """进程内实时播放会话与防扫库速率保护（支持 Emby Stopped 信号即时释放与面板一键熔断）。"""

    def __init__(self, *, idle_ttl: float = 2400.0):
        self.idle_ttl = max(120.0, float(idle_ttl))
        self._lock = threading.Lock()
        self._sessions: dict[str, ActiveSession] = {}
        # account_id -> 进行中的首播并发预占计数（彻底消除 L3 耗时期间的 TOCTOU 并发超限）
        self._reserved: dict[int, int] = {}
        # emby_user_id -> deque[timestamps]（记录最近 60 秒触发新文件秒传的时间戳）
        self._xfer_burst: dict[str, deque[float]] = {}
        # (emby_user_id, item_id) -> 已被管理员/用户熔断的截止时间
        self._killed: dict[tuple[str, str], float] = {}

    def _prune_locked(self, now: float) -> None:
        dead = [k for k, s in self._sessions.items() if now - s.last_active_at > self.idle_ttl]
        for k in dead:
            self._sessions.pop(k, None)
        dead_k = [k for k, exp in self._killed.items() if exp <= now]
        for k in dead_k:
            self._killed.pop(k, None)

    def is_killed(self, emby_user_id: str, item_id: str) -> bool:
        now = time.time()
        with self._lock:
            exp = self._killed.get((str(emby_user_id), str(item_id)))
            return bool(exp and exp > now)

    def check_transfer_burst(self, emby_user_id: str, limit_per_min: int) -> bool:
        """检查用户 60 秒内新文件秒传次数是否超限；超限返回 False。"""
        if limit_per_min <= 0:
            return True
        now = time.time()
        with self._lock:
            dq = self._xfer_burst.setdefault(str(emby_user_id), deque())
            while dq and now - dq[0] > 60.0:
                dq.popleft()
            if len(dq) >= limit_per_min:
                return False
            dq.append(now)
            return True

    def active_count_for_account(self, account_id: int) -> int:
        now = time.time()
        aid = int(account_id)
        with self._lock:
            self._prune_locked(now)
            return sum(1 for s in self._sessions.values() if s.account_id == aid) + int(self._reserved.get(aid, 0))

    def has_session_on_account(self, session_key: str, account_id: int) -> bool:
        if not session_key:
            return False
        now = time.time()
        with self._lock:
            s = self._sessions.get(session_key)
            return bool(s is not None and (now - s.last_active_at) <= self.idle_ttl and s.account_id == int(account_id))

    def try_reserve(self, account_id: int, max_concurrent: int, *, existing_session_key: str = "") -> bool:
        """在锁内原子检查并发上限并预占 1 个进行中槽位；若该会话已活跃则无需重复占槽。"""
        now = time.time()
        aid = int(account_id)
        cap = max(1, int(max_concurrent))
        with self._lock:
            self._prune_locked(now)
            if existing_session_key and existing_session_key in self._sessions:
                if self._sessions[existing_session_key].account_id == aid:
                    self._reserved[aid] = self._reserved.get(aid, 0) + 1
                    return True
            cur = sum(1 for s in self._sessions.values() if s.account_id == aid) + int(self._reserved.get(aid, 0))
            if cur >= cap:
                return False
            self._reserved[aid] = self._reserved.get(aid, 0) + 1
            return True

    def release_reservation(self, account_id: int) -> None:
        aid = int(account_id)
        with self._lock:
            n = self._reserved.get(aid, 0)
            if n <= 1:
                self._reserved.pop(aid, None)
            else:
                self._reserved[aid] = n - 1

    def touch_user_item(self, emby_user_id: str, item_id: str = "") -> int:
        """收到 Emby /Sessions/Playing/Progress 进度心跳时续期会话，防止长片播放中途被 idle_ttl 误清。"""
        now = time.time()
        touched = 0
        uid = str(emby_user_id)
        iid = str(item_id)
        with self._lock:
            for s in self._sessions.values():
                if s.emby_user_id == uid and (not iid or s.item_id == iid):
                    s.last_active_at = now
                    touched += 1
        return touched

    def active_count_for_user(self, emby_user_id: str, *, exclude_key: str = "") -> int:
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            return sum(
                1
                for k, s in self._sessions.items()
                if s.emby_user_id == str(emby_user_id) and k != exclude_key
            )

    def make_key(self, emby_user_id: str, item_id: str, client_type: str, ip: str) -> str:
        return f"{emby_user_id}:{item_id}:{client_type}:{ip}"

    def record_activity(
        self,
        *,
        emby_user_id: str,
        emby_user_name: str,
        account_id: int,
        account_name: str,
        item_id: str,
        sha1: str,
        file_name: str,
        tier: str,
        client_type: str,
        ua: str,
        ip: str,
    ) -> str:
        now = time.time()
        key = self.make_key(emby_user_id, item_id, client_type, ip)
        with self._lock:
            self._prune_locked(now)
            existing = self._sessions.get(key)
            if existing is not None:
                existing.last_active_at = now
                existing.account_id = int(account_id)
                existing.account_name = str(account_name)
                if tier != "HIT":
                    existing.tier = tier
                return key
            self._sessions[key] = ActiveSession(
                session_key=key,
                emby_user_id=str(emby_user_id),
                emby_user_name=str(emby_user_name),
                account_id=int(account_id),
                account_name=str(account_name),
                item_id=str(item_id),
                sha1=str(sha1),
                file_name=str(file_name),
                tier=str(tier),
                client_type=str(client_type),
                ua=str(ua)[:160],
                ip=str(ip),
                started_at=now,
                last_active_at=now,
            )
            return key

    def release_user_item(self, emby_user_id: str, item_id: str = "") -> int:
        """收到 Emby /Sessions/Playing/Stopped 信号时释放对应并发会话。"""
        removed = 0
        with self._lock:
            for k in list(self._sessions.keys()):
                s = self._sessions[k]
                if s.emby_user_id == str(emby_user_id) and (not item_id or s.item_id == str(item_id)):
                    self._sessions.pop(k, None)
                    removed += 1
        return removed

    def kill_session(self, session_key: str, *, block_seconds: float = 120.0) -> Optional[ActiveSession]:
        with self._lock:
            s = self._sessions.pop(session_key, None)
            if s is not None:
                self._killed[(s.emby_user_id, s.item_id)] = time.time() + block_seconds
            return s

    def list_active(self, *, emby_user_id: Optional[str] = None) -> list[dict[str, Any]]:
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            items = list(self._sessions.values())
        items.sort(key=lambda s: s.last_active_at, reverse=True)
        out: list[dict[str, Any]] = []
        for s in items:
            if emby_user_id is not None and s.emby_user_id != str(emby_user_id):
                continue
            out.append(
                {
                    "session_key": s.session_key,
                    "emby_user_id": s.emby_user_id,
                    "emby_user_name": s.emby_user_name,
                    "account_id": s.account_id,
                    "account_name": s.account_name,
                    "item_id": s.item_id,
                    "sha1": s.sha1,
                    "file_name": s.file_name,
                    "tier": s.tier,
                    "client_type": s.client_type,
                    "ip": s.ip,
                    "started_at": int(s.started_at),
                    "last_active_at": int(s.last_active_at),
                    "duration": int(now - s.started_at),
                }
            )
        return out


class PoolScheduler:
    """
    负载均衡池四级调度器：
      1. 当前空闲度（active / max_concurrent 越小越优，排除达到 max_concurrent 红线的账号）；
      2. 用户历史粘合（上次用过的账号优先，保持链路稳定）；
      3. 已有副本优先（account_files 已有该 sha1 可零秒传直接 HIT）；
      4. 累计分配次数最少兜底。
    """

    def __init__(self, accounts: AccountManager, sessions: SessionTracker):
        self.accounts = accounts
        self.sessions = sessions

    def pick_pool_account(
        self,
        *,
        sha1: str,
        last_account_id: Optional[int] = None,
        reserve: bool = False,
        existing_session_key: str = "",
    ) -> Optional[AccountInfo]:
        now_iso = utc_now_iso()
        all_active = [
            a for a in self.accounts.list_accounts(kinds=("pool",)) if a.enabled and a.state == "active"
        ]
        if not all_active:
            return None

        # 多号池优先挑健康且未冷却的账号；若全池（或单号池）均处于软冷却期，按最早解冻兜底，绝不无故 503 饿死全池
        healthy = [
            a for a in all_active
            if a.fail_streak < 3 and (not a.cooldown_until or a.cooldown_until <= now_iso)
        ]
        not_cooling = [a for a in all_active if not a.cooldown_until or a.cooldown_until <= now_iso]
        candidates = healthy or not_cooling or all_active

        # 查哪些候选池号已有该 sha1 副本
        has_replica: set[int] = set()
        if sha1:
            conn = connect(self.accounts.cfg.db_path, readonly=True)
            try:
                rows = conn.execute(
                    "SELECT account_id FROM account_files WHERE sha1 = ? AND state = 'ready'",
                    (sha1.upper(),),
                ).fetchall()
                has_replica = {int(r["account_id"]) for r in rows}
            finally:
                conn.close()

        eligible: list[tuple[tuple[int, str, int, int, int, float, int, int], AccountInfo]] = []
        for a in candidates:
            active = self.sessions.active_count_for_account(a.id)
            cap = max(1, a.max_concurrent)
            if active >= cap and not self.sessions.has_session_on_account(existing_session_key, a.id):
                continue
            idle_ratio = active / float(cap)
            in_cd = 1 if (a.cooldown_until and a.cooldown_until > now_iso) else 0
            cd_key = a.cooldown_until if in_cd else ""
            replica_rank = 0 if a.id in has_replica else 1
            sticky_rank = 0 if (last_account_id is not None and a.id == last_account_id) else 1
            weight_score = int(a.total_dispatches * 100 / max(1, a.weight))
            # 只要未触及并发上限，健康/已有现成副本的账号绝对优先（13ms 直出 vs 1.5s 秒传 + 打大号）
            eligible.append(((in_cd, cd_key, a.fail_streak, replica_rank, sticky_rank, idle_ratio, weight_score, a.id), a))

        if not eligible:
            return None
        eligible.sort(key=lambda pair: pair[0])
        if not reserve:
            return eligible[0][1]
        for _, acc in eligible:
            if self.sessions.try_reserve(acc.id, acc.max_concurrent, existing_session_key=existing_session_key):
                return acc
        return None


__all__ = ["ActiveSession", "SessionTracker", "PoolScheduler"]
