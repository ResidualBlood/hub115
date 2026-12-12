# -*- coding: utf-8 -*-
"""
Phase 2 统一播放路由（支持 own / assigned / pool / master / local / deny 六种模式）。

核心规则：
  - own（用户自备）：只用该用户自己绑定的 115，任何失败（未绑定/锁定/失效/秒传失败）直接报错提示，不回落池/本地；
  - assigned（管理员指定小号）：固定走管理员为该 Emby 用户指定的池号；
  - pool（负载均衡池）：按四级调度选最闲健康池号；
  - master（源盘直连）：仅限显式指定的内部用户，直接大号 302；
  - local（游客回源）：告知代理层透传回 Emby 本地播放；
  - deny：拒绝播放 hub115 STRM（403）。
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Optional

from api115 import BatchError, BatchFatalError, BudgetExceededError

from ..core.config import HubConfig
from ..core.contracts import DirectLink, MasterFileRef
from ..core.db import connect, transaction, utc_now_iso
from ..gateway.stats import GatewayStats, classify_ua
from ..vault import VaultDecryptError, VaultLockedError
from .accounts import AccountInfo, AccountManager
from .links import NegativeCache, SlidingLinkCache
from .scheduler import PoolScheduler, SessionTracker
from .transfer import RapidTransferEngine, TransferError, TransferQuotaError

LogFn = Callable[[str], None]


@dataclass(frozen=True, slots=True)
class EmbyUserPolicy:
    emby_user_id: str
    name: str
    mode: str
    assigned_account_id: Optional[int]
    last_account_id: Optional[int]
    max_streams: int
    daily_transfer_limit: int
    allow_transcode: bool
    enabled: bool
    expires_at: Optional[str]


@dataclass(frozen=True, slots=True)
class RouteDecision:
    action: str  # 'redirect' | 'passthrough' | 'error'
    status: int
    location: str = ""
    tier: str = ""
    account_name: str = ""
    cache_hit: bool = False
    error_message: str = ""


class PlaybackRouter:
    def __init__(
        self,
        cfg: HubConfig,
        accounts: AccountManager,
        transfer: RapidTransferEngine,
        link_cache: SlidingLinkCache,
        neg_cache: NegativeCache,
        sessions: SessionTracker,
        stats: GatewayStats,
        *,
        logger: Optional[LogFn] = None,
    ):
        self.cfg = cfg
        self.accounts = accounts
        self.transfer = transfer
        self.link_cache = link_cache
        self.neg_cache = neg_cache
        self.sessions = sessions
        self.scheduler = PoolScheduler(accounts, sessions)
        self.stats = stats
        self.logger = logger
        self._log_dedup_lock = threading.Lock()
        # (emby_user_id, account_id, sha1, client_type) -> last_logged_mono（60s 内同片缓存命中 Range 不重复刷日志）
        self._recent_play_log: dict[tuple[str, int, str, str], float] = {}
        self._ua_ban_lock = threading.Lock()
        self._ua_bans: list[tuple[str, str, str]] = []
        # 用户策略 5 秒热缓存，消除每次播放/Range 请求的重复 SQLite 查表
        self._policy_lock = threading.Lock()
        self._policy_cache: dict[str, tuple[EmbyUserPolicy, float]] = {}
        # 异步批量写库队列（play_events / last_account_id / mark_ok），彻底解除播放 302 与 STRM 写锁竞争
        self._async_lock = threading.Lock()
        self._pending_events: list[tuple[Any, ...]] = []
        self._pending_last_acc: dict[str, int] = {}
        self._pending_mark_ok: dict[int, bool] = {}
        self._stop_evt = threading.Event()
        self._flush_thread = threading.Thread(target=self._async_flush_loop, name="hub115-play-flush", daemon=True)
        self._flush_thread.start()
        # PlaybackInfo 黄金窗口异步预热池（4 线程 + 30s 去重）
        self._prewarm_lock = threading.Lock()
        self._prewarm_seen: dict[tuple[str, str], float] = {}
        self._prewarm_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="hub115-prewarm")
        self.reload_ua_bans()

    def close(self) -> None:
        self._stop_evt.set()
        try:
            self._prewarm_pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        self.flush_async_writes()

    def invalidate_policy_cache(self, emby_user_id: Optional[str] = None) -> None:
        with self._policy_lock:
            if emby_user_id is None:
                self._policy_cache.clear()
            else:
                self._policy_cache.pop(str(emby_user_id), None)

    def _async_flush_loop(self) -> None:
        while not self._stop_evt.wait(3.0):
            self.flush_async_writes()

    def flush_async_writes(self) -> None:
        with self._async_lock:
            events = self._pending_events
            self._pending_events = []
            last_accs = dict(self._pending_last_acc)
            self._pending_last_acc.clear()
            mark_oks = dict(self._pending_mark_ok)
            self._pending_mark_ok.clear()
        if not events and not last_accs and not mark_oks:
            return
        now = utc_now_iso()
        try:
            conn = connect(self.cfg.db_path, readonly=False)
            try:
                conn.execute("PRAGMA busy_timeout = 800")
                with transaction(conn):
                    if events:
                        conn.executemany(
                            "INSERT INTO play_events("
                            "ts, emby_user_id, emby_user_name, account_id, account_name, tier, sha1, pickcode, "
                            "item_id, name, ua, client_type, ip, status, ms, detail"
                            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            events,
                        )
                    if last_accs:
                        conn.executemany(
                            "UPDATE emby_users SET last_account_id = ?, updated_at = ? WHERE emby_user_id = ?",
                            [(aid, now, uid) for uid, aid in last_accs.items()],
                        )
                    if mark_oks:
                        for aid, disp in mark_oks.items():
                            if disp:
                                conn.execute(
                                    "UPDATE accounts SET fail_streak=0, cooldown_until=NULL, last_error='', "
                                    "total_dispatches=total_dispatches+1, updated_at=? WHERE id=?",
                                    (now, int(aid)),
                                )
                            else:
                                conn.execute(
                                    "UPDATE accounts SET fail_streak=0, cooldown_until=NULL, last_error='', updated_at=? WHERE id=?",
                                    (now, int(aid)),
                                )
            finally:
                conn.close()
            if mark_oks:
                self.accounts.invalidate_account_cache()
        except Exception:
            # 尽力而为：遇暂态写锁不阻塞播放，仅在队列不大时回滚 events 重试
            if events and len(events) < 2000:
                with self._async_lock:
                    if len(self._pending_events) < 4000:
                        self._pending_events = events + self._pending_events

    def reload_ua_bans(self) -> None:
        if not self.cfg.db_path.is_file():
            return
        try:
            conn = connect(self.cfg.db_path, readonly=True)
            try:
                rows = conn.execute("SELECT emby_user_id, ua_pattern, reason FROM ua_bans").fetchall()
            finally:
                conn.close()
            items = [
                (str(r["emby_user_id"] or "").strip(), str(r["ua_pattern"] or "").strip().lower(), str(r["reason"] or "").strip())
                for r in rows
                if str(r["ua_pattern"] or "").strip()
            ]
            with self._ua_ban_lock:
                self._ua_bans = items
        except Exception:
            pass

    def _match_ua_ban(self, emby_user_id: str, ua: str, client_type: str) -> Optional[str]:
        ua_l = str(ua or "").lower()
        ct_l = str(client_type or "").lower()
        with self._ua_ban_lock:
            rules = list(self._ua_bans)
        for uid_rule, pat, reason in rules:
            if uid_rule and uid_rule != emby_user_id:
                continue
            if pat and (pat in ua_l or pat == ct_l or pat in ct_l):
                return reason or f"客户端 {client_type or pat} 已被管理员禁止播放"
        return None

    def _should_log_play(self, *, uid: str, acc_id: int, sha1: str, ctype: str, tier: str, hit: bool) -> bool:
        """首播、全域探测、秒传必记；60 秒内同一用户同一影片的重复缓存命中 Range 请求静音去重。"""
        now = time.monotonic()
        key = (uid, int(acc_id), sha1.upper(), ctype)
        with self._log_dedup_lock:
            if len(self._recent_play_log) > 2048:
                cutoff = now - 120.0
                self._recent_play_log = {k: v for k, v in self._recent_play_log.items() if v > cutoff}
            last = self._recent_play_log.get(key, 0.0)
            if hit and tier in ("HIT", "MASTER") and (now - last) < 60.0:
                return False
            self._recent_play_log[key] = now
            return True

    @staticmethod
    def _tier_label(tier: str, hit: bool) -> str:
        if tier == "PROBE":
            return "全域探测"
        if tier in ("O2T", "R2T", "O2R+R2T"):
            return f"秒传({tier})"
        if tier == "MASTER":
            return "大号缓存" if hit else "大号直链"
        return "直链缓存" if hit else "已有副本"

    def _log(self, msg: str) -> None:
        if self.logger:
            self.logger(msg)

    # ---------------------------------------------------------------- 用户策略查询 / 自动建档
    def get_or_create_user_policy(self, emby_user_id: str, emby_user_name: str) -> EmbyUserPolicy:
        uid = str(emby_user_id or "").strip()
        uname = str(emby_user_name or uid or "unknown").strip()
        now_m = time.monotonic()
        with self._policy_lock:
            cached = self._policy_cache.get(uid)
            if cached is not None and (now_m - cached[1]) < 5.0 and (not uname or uname == cached[0].name):
                return cached[0]
        # 快速只读路径：拖动进度条高频命中时不拿写锁、不跑 ensure_schema
        if self.cfg.db_path.is_file():
            rconn = connect(self.cfg.db_path, readonly=True)
            try:
                row = rconn.execute("SELECT * FROM emby_users WHERE emby_user_id = ?", (uid,)).fetchone()
            finally:
                rconn.close()
            if row is not None and (not uname or uname == str(row["name"])):
                pol = EmbyUserPolicy(
                    emby_user_id=str(row["emby_user_id"]),
                    name=uname or str(row["name"]),
                    mode=str(row["mode"]),
                    assigned_account_id=int(row["assigned_account_id"]) if row["assigned_account_id"] is not None else None,
                    last_account_id=int(row["last_account_id"]) if row["last_account_id"] is not None else None,
                    max_streams=int(row["max_streams"] or 3),
                    daily_transfer_limit=int(row["daily_transfer_limit"] or 0),
                    allow_transcode=bool(row["allow_transcode"]),
                    enabled=bool(row["enabled"]),
                    expires_at=str(row["expires_at"]) if row["expires_at"] else None,
                )
                with self._policy_lock:
                    self._policy_cache[uid] = (pol, now_m)
                return pol

        conn = connect(self.cfg.db_path, readonly=False)
        try:
            row = conn.execute("SELECT * FROM emby_users WHERE emby_user_id = ?", (uid,)).fetchone()
            if row is None:
                now = utc_now_iso()
                mode = self.cfg.proxy.default_user_mode
                with transaction(conn):
                    conn.execute(
                        "INSERT INTO emby_users("
                        "emby_user_id, name, mode, max_streams, daily_transfer_limit, allow_transcode, enabled, created_at, updated_at"
                        ") VALUES (?, ?, ?, 3, ?, ?, 1, ?, ?)",
                        (
                            uid,
                            uname,
                            mode,
                            self.cfg.proxy.daily_transfer_limit,
                            1 if self.cfg.proxy.allow_transcode_strm else 0,
                            now,
                            now,
                        ),
                    )
                row = conn.execute("SELECT * FROM emby_users WHERE emby_user_id = ?", (uid,)).fetchone()
            elif uname and uname != str(row["name"]):
                with transaction(conn):
                    conn.execute(
                        "UPDATE emby_users SET name = ?, updated_at = ? WHERE emby_user_id = ?",
                        (uname, utc_now_iso(), uid),
                    )
            assert row is not None
            return EmbyUserPolicy(
                emby_user_id=str(row["emby_user_id"]),
                name=uname or str(row["name"]),
                mode=str(row["mode"]),
                assigned_account_id=int(row["assigned_account_id"]) if row["assigned_account_id"] is not None else None,
                last_account_id=int(row["last_account_id"]) if row["last_account_id"] is not None else None,
                max_streams=int(row["max_streams"] or 3),
                daily_transfer_limit=int(row["daily_transfer_limit"] or 0),
                allow_transcode=bool(row["allow_transcode"]),
                enabled=bool(row["enabled"]),
                expires_at=str(row["expires_at"]) if row["expires_at"] else None,
            )
        finally:
            conn.close()

    def _count_today_transfers(self, emby_user_id: str) -> int:
        # 统计过去 24 小时内该用户触发的实际秒传次数（O2T / R2T / O2R+R2T）
        since = int(time.time()) - 86400
        conn = connect(self.cfg.db_path, readonly=True)
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM play_events WHERE emby_user_id = ? AND ts >= ? "
                "AND tier IN ('O2T','R2T','O2R+R2T') AND status = 302",
                (str(emby_user_id), since),
            ).fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()

    def _update_last_account(self, emby_user_id: str, account_id: int) -> None:
        uid = str(emby_user_id)
        aid = int(account_id)
        with self._async_lock:
            self._pending_last_acc[uid] = aid
        self.invalidate_policy_cache(uid)

    def _enqueue_mark_ok(self, account_id: int, *, dispatched: bool = False) -> None:
        aid = int(account_id)
        with self._async_lock:
            self._pending_mark_ok[aid] = bool(self._pending_mark_ok.get(aid) or dispatched)

    def _record_event(
        self,
        *,
        policy: EmbyUserPolicy,
        account_id: Optional[int],
        account_name: str,
        tier: str,
        ref: MasterFileRef,
        item_id: str,
        ua: str,
        client_type: str,
        ip: str,
        status: int,
        ms: int,
        hit: Optional[bool],
        detail: str = "",
    ) -> None:
        try:
            self.stats.record(
                status=status,
                hit=hit,
                ua=ua,
                pickcode=ref.pickcode,
                name=ref.name,
                ms=ms,
                route=f"{tier}:{account_name}",
                method="GET",
                client=ip,
            )
        except Exception:
            pass
        rec = (
            int(time.time()),
            policy.emby_user_id,
            policy.name,
            account_id,
            account_name,
            tier,
            ref.sha1,
            ref.pickcode,
            str(item_id),
            ref.name,
            str(ua)[:200],
            client_type,
            str(ip),
            int(status),
            int(ms),
            str(detail)[:300],
        )
        with self._async_lock:
            if len(self._pending_events) < 8000:
                self._pending_events.append(rec)

    # ---------------------------------------------------------------- PlaybackInfo 黄金窗口异步预热
    def prewarm_from_playback_info(
        self,
        *,
        emby_user_id: str,
        emby_user_name: str,
        emby_token: str,
        ref: MasterFileRef,
        is_playback: bool = False,
    ) -> None:
        """
        在客户端收到 PlaybackInfo 响应到发起 stream 请求的 150~500ms 黄金窗口内后台预热：
          - 默认（0 大号请求、不扣配额）：选号 -> 解封 Vault 客户端 -> 预取 user_key -> 查 L1 -> 提前跑 L2 shasearch；
          - 仅当 is_playback=True（显式点播放而非逛详情页）且通过配额检查时，才提前单飞预触发 L3 秒传；
          - 不预取 download_url（避免客户端 PlaybackInfo 与内核播放器 UA 不一致造成白调）。
        """
        uid = str(emby_user_id or "").strip()
        sha1_u = str(ref.sha1 or "").strip().upper()
        if not uid or len(sha1_u) != 40:
            return
        now_m = time.monotonic()
        key = (uid, sha1_u)
        with self._prewarm_lock:
            if len(self._prewarm_seen) > 2048:
                cutoff = now_m - 60.0
                self._prewarm_seen = {k: v for k, v in self._prewarm_seen.items() if v > cutoff}
            if now_m - self._prewarm_seen.get(key, 0.0) < 30.0:
                return
            self._prewarm_seen[key] = now_m

        def _job() -> None:
            try:
                pol = self.get_or_create_user_policy(uid, emby_user_name)
                if not pol.enabled or pol.mode in ("deny", "local", "master"):
                    return
                if pol.expires_at and self._is_expired(pol.expires_at):
                    return
                target_acc: Optional[AccountInfo] = None
                if pol.mode == "own":
                    target_acc = self.accounts.get_user_account(pol.emby_user_id)
                elif pol.mode == "assigned" and pol.assigned_account_id is not None:
                    cand = self.accounts.get_account(pol.assigned_account_id)
                    if cand is not None and cand.kind != "relay":
                        target_acc = cand
                elif pol.mode == "pool":
                    target_acc = self.scheduler.pick_pool_account(sha1=sha1_u, last_account_id=pol.last_account_id)
                if target_acc is None or not target_acc.enabled or target_acc.state != "active":
                    return
                target_api = self.accounts.get_client(target_acc.id, token=emby_token)
                if self.transfer.lookup_account_file(target_acc.id, sha1_u) is not None:
                    return
                if is_playback:
                    def _qchk() -> None:
                        if pol.daily_transfer_limit > 0 and self._count_today_transfers(pol.emby_user_id) >= pol.daily_transfer_limit:
                            raise TransferQuotaError("prewarm quota reached")
                        if not self.sessions.check_transfer_burst(pol.emby_user_id, self.cfg.proxy.per_minute_transfer_limit):
                            raise TransferQuotaError("prewarm burst reached")

                    self.transfer.ensure_on_account(
                        ref,
                        target_acc,
                        target_api,
                        require_relay=self.cfg.proxy.require_relay,
                        before_transfer_fn=_qchk,
                    )
                else:
                    # 仅安全执行 L2 全域探测（0 大号请求、不扣秒传配额、偶发失败不触发账号冷却）
                    self.transfer._probe_account_sha1(target_acc, target_api, ref, penalize_on_error=False)
            except Exception:
                pass

        try:
            self._prewarm_pool.submit(_job)
        except Exception:
            pass

    @staticmethod
    def _is_expired(expires_at: str) -> bool:
        s = str(expires_at or "").strip()
        if not s:
            return False
        # 纯日期 YYYY-MM-DD 按当日结束（23:59:59Z）计算，避免比北京时间早 8 小时提前失效
        if len(s) == 10 and s[4] == "-" and s[7] == "-":
            s = s + "T23:59:59Z"
        return s < utc_now_iso()

    # ---------------------------------------------------------------- 主路由入口
    def route_stream(
        self,
        *,
        emby_user_id: str,
        emby_user_name: str,
        emby_token: str,
        item_id: str,
        ref: MasterFileRef,
        user_agent: str,
        client_ip: str,
    ) -> RouteDecision:
        t0 = time.monotonic()
        ua = str(user_agent or "").strip() or "Mozilla/5.0"
        ctype = classify_ua(ua)
        policy = self.get_or_create_user_policy(emby_user_id, emby_user_name)

        def _err(status: int, msg: str, *, acc_id: Optional[int] = None, acc_name: str = "", tier: str = "ERR") -> RouteDecision:
            ms = int((time.monotonic() - t0) * 1000)
            self._log(f"[play-{status}] user={policy.name} mode={policy.mode} ms={ms} {msg} file={ref.name}")
            self._record_event(
                policy=policy,
                account_id=acc_id,
                account_name=acc_name,
                tier=tier,
                ref=ref,
                item_id=item_id,
                ua=ua,
                client_type=ctype,
                ip=client_ip,
                status=status,
                ms=ms,
                hit=None,
                detail=msg,
            )
            return RouteDecision(action="error", status=status, error_message=msg, tier=tier, account_name=acc_name)

        # 0. UA 封禁拦截
        ban_msg = self._match_ua_ban(policy.emby_user_id, ua, ctype)
        if ban_msg is not None:
            return _err(403, ban_msg, tier="BAN")

        # 1. 账号启用、有效期与熔断检查
        if not policy.enabled or policy.mode == "deny":
            return _err(403, "当前用户未获授权播放 115 媒体库")
        if policy.expires_at and self._is_expired(policy.expires_at):
            return _err(403, f"账号已于 {policy.expires_at} 到期")
        if self.sessions.is_killed(policy.emby_user_id, item_id):
            return _err(403, "当前播放会话已被熔断，请稍后重试")

        # 2. 游客本地回源
        if policy.mode == "local":
            ms = int((time.monotonic() - t0) * 1000)
            self._record_event(
                policy=policy,
                account_id=None,
                account_name="Emby本地",
                tier="LOCAL",
                ref=ref,
                item_id=item_id,
                ua=ua,
                client_type=ctype,
                ip=client_ip,
                status=200,
                ms=ms,
                hit=None,
            )
            return RouteDecision(action="passthrough", status=200, tier="LOCAL", account_name="Emby本地")

        # 3. 并发流上限检查（同一影片重连/分片请求不重复占用新槽位）
        skey = self.sessions.make_key(policy.emby_user_id, item_id, ctype, client_ip)
        if policy.max_streams > 0 and self.sessions.active_count_for_user(policy.emby_user_id, exclude_key=skey) >= policy.max_streams:
            return _err(429, f"超出最大同时播放流上限 ({policy.max_streams})")

        # 4. 源盘直连（仅限管理员显式分配的极少数内部账号）
        if policy.mode == "master":
            try:
                master_api = self.transfer.get_master_client()
                link, hit = self.link_cache.get_or_fetch(
                    account_key="master",
                    account_name="大号直连",
                    pickcode=ref.pickcode,
                    sha1=ref.sha1,
                    file_name=ref.name,
                    user_agent=ua,
                    client_type=ctype,
                    fetcher=lambda: self._fetch_link(master_api, ref.pickcode, ua),
                )
            except Exception as exc:
                return _err(502, f"大号获取直链失败: {exc}", acc_name="大号直连", tier="MASTER")
            ms = int((time.monotonic() - t0) * 1000)
            self.sessions.record_activity(
                emby_user_id=policy.emby_user_id,
                emby_user_name=policy.name,
                account_id=0,
                account_name="大号直连",
                item_id=item_id,
                sha1=ref.sha1,
                file_name=ref.name,
                tier="MASTER",
                client_type=ctype,
                ua=ua,
                ip=client_ip,
            )
            if self._should_log_play(uid=policy.emby_user_id, acc_id=0, sha1=ref.sha1, ctype=ctype, tier="MASTER", hit=hit):
                self._record_event(
                    policy=policy,
                    account_id=None,
                    account_name="大号直连",
                    tier="MASTER",
                    ref=ref,
                    item_id=item_id,
                    ua=ua,
                    client_type=ctype,
                    ip=client_ip,
                    status=302,
                    ms=ms,
                    hit=hit,
                )
                self._log(
                    f"[播放 302] {self._tier_label('MASTER', hit)} | {policy.name} -> 大号直连 | {ms}ms | {ctype} | {ref.name}"
                )
            return RouteDecision(action="redirect", status=302, location=link.url, tier="MASTER", account_name="大号直连", cache_hit=hit)

        # 5. 选定目标 115 小号（own / assigned / pool）并原子预占并发槽位（防 TOCTOU 突破并发红线）
        target_acc: Optional[AccountInfo] = None
        reserved_acc_id: Optional[int] = None
        if policy.mode == "own":
            target_acc = self.accounts.get_user_account(policy.emby_user_id)
            if target_acc is None:
                return _err(403, "您尚未绑定自有 115 账号，请访问 /hub/ 完成扫码绑定")
            if not target_acc.enabled or target_acc.state == "auth_failed":
                return _err(403, f"您的自有 115 账号({target_acc.uid_masked}) Cookie 已失效，请访问 /hub/ 重新扫码", acc_id=target_acc.id, acc_name=target_acc.name)
            if not self.sessions.try_reserve(target_acc.id, target_acc.max_concurrent, existing_session_key=skey):
                return _err(429, f"您的 115 账号已达并发上限 ({target_acc.max_concurrent})", acc_id=target_acc.id, acc_name=target_acc.name)
            reserved_acc_id = target_acc.id
        elif policy.mode == "assigned":
            if policy.assigned_account_id is None:
                return _err(503, "管理员尚未为您指定播放小号")
            target_acc = self.accounts.get_account(policy.assigned_account_id)
            if target_acc is None or not target_acc.enabled or target_acc.state != "active":
                return _err(503, f"指定的播放小号当前不可用 ({target_acc.state if target_acc else '不存在'})")
            if target_acc.kind == "relay":
                return _err(503, "配置异常：指定播放小号不能为中转护盾(relay)角色，请在用户管理重新指定 pool 小号", acc_id=target_acc.id, acc_name=target_acc.name)
            if not self.sessions.try_reserve(target_acc.id, target_acc.max_concurrent, existing_session_key=skey):
                return _err(429, f"指定小号 {target_acc.name} 已达并发红线 ({target_acc.max_concurrent})", acc_id=target_acc.id, acc_name=target_acc.name)
            reserved_acc_id = target_acc.id
        elif policy.mode == "pool":
            target_acc = self.scheduler.pick_pool_account(
                sha1=ref.sha1,
                last_account_id=policy.last_account_id,
                reserve=True,
                existing_session_key=skey,
            )
            if target_acc is None:
                return _err(503, "负载均衡池当前无可用小号（全部离线、冷却或已满载）")
            reserved_acc_id = target_acc.id
        else:
            return _err(403, f"未知路由模式: {policy.mode}")

        try:
            # 6. 解封并获取目标小号客户端（user 模式需要当前设备 Token 或已解锁的内存 DEK）
            try:
                target_api = self.accounts.get_client(target_acc.id, token=emby_token)
            except VaultLockedError as exc:
                return _err(403, str(exc), acc_id=target_acc.id, acc_name=target_acc.name)
            except (VaultDecryptError, BatchFatalError) as exc:
                return _err(503, f"目标账号凭据不可用: {exc}", acc_id=target_acc.id, acc_name=target_acc.name)
            except Exception as exc:
                return _err(503, f"初始化账号客户端失败: {exc}", acc_id=target_acc.id, acc_name=target_acc.name)

            # 7. 本地缓存 -> 全域 SHA-1 实时探测 -> 确认不存在才触发配额检查并执行纯秒传
            def _check_transfer_quota() -> None:
                if policy.daily_transfer_limit > 0 and self._count_today_transfers(policy.emby_user_id) >= policy.daily_transfer_limit:
                    raise TransferQuotaError(f"已达单日秒存上限 ({policy.daily_transfer_limit} 次/24h)")
                if not self.sessions.check_transfer_burst(policy.emby_user_id, self.cfg.proxy.per_minute_transfer_limit):
                    raise TransferQuotaError("短时间内触发过多新影片秒传，已触发防扫库保护，请稍后再试")

            try:
                worker_pc, _worker_fid, tier = self.transfer.ensure_on_account(
                    ref,
                    target_acc,
                    target_api,
                    require_relay=self.cfg.proxy.require_relay,
                    before_transfer_fn=_check_transfer_quota,
                )
            except TransferQuotaError as exc:
                return _err(429, str(exc), acc_id=target_acc.id, acc_name=target_acc.name)
            except TransferError as exc:
                return _err(503, str(exc), acc_id=target_acc.id, acc_name=target_acc.name)
            except Exception as exc:
                return _err(502, f"调度秒传异常: {type(exc).__name__}: {exc}", acc_id=target_acc.id, acc_name=target_acc.name)

            # 8. 经目标小号按来访精确 UA 取 302 直链（命中 30 分钟滑动缓存则 0 API）
            acc_key = f"acc:{target_acc.id}"

            def _recover_stale_replica(orig_exc: Exception) -> tuple[DirectLink, bool, str]:
                # 先用 find_by_sha1 核实副本是否真的被删或换了 pickcode
                self.link_cache.invalidate(account_key=acc_key, pickcode=worker_pc)
                still = None
                try:
                    still = target_api.find_by_sha1(ref.sha1.upper())
                except BatchFatalError:
                    raise
                except Exception:
                    still = None
                if still and still.get("pickcode") and str(still["pickcode"]) != worker_pc:
                    new_pc = str(still["pickcode"])
                    self.transfer._save_account_file(
                        target_acc.id, ref, file_id=str(still.get("file_id") or ""), pickcode=new_pc, source_kind="scan"
                    )
                    lnk, h2 = self.link_cache.get_or_fetch(
                        account_key=acc_key,
                        account_name=target_acc.name,
                        pickcode=new_pc,
                        sha1=ref.sha1,
                        file_name=ref.name,
                        user_agent=ua,
                        client_type=ctype,
                        fetcher=lambda: self._fetch_link(target_api, new_pc, ua),
                    )
                    return lnk, h2, "PROBE"
                if still is not None:
                    # 副本仍在但非缺失原因导致取链失败，上抛原错不盲目删行重传
                    raise orig_exc
                self.transfer.remove_account_file(target_acc.id, ref.sha1)
                new_pc2, _fid2, tier2 = self.transfer.ensure_on_account(
                    ref,
                    target_acc,
                    target_api,
                    require_relay=self.cfg.proxy.require_relay,
                    before_transfer_fn=_check_transfer_quota,
                )
                lnk2, h3 = self.link_cache.get_or_fetch(
                    account_key=acc_key,
                    account_name=target_acc.name,
                    pickcode=new_pc2,
                    sha1=ref.sha1,
                    file_name=ref.name,
                    user_agent=ua,
                    client_type=ctype,
                    fetcher=lambda: self._fetch_link(target_api, new_pc2, ua),
                )
                return lnk2, h3, tier2

            try:
                link, hit = self.link_cache.get_or_fetch(
                    account_key=acc_key,
                    account_name=target_acc.name,
                    pickcode=worker_pc,
                    sha1=ref.sha1,
                    file_name=ref.name,
                    user_agent=ua,
                    client_type=ctype,
                    fetcher=lambda: self._fetch_link(target_api, worker_pc, ua),
                )
            except BatchFatalError as exc:
                self.accounts.mark_auth_failed(target_acc.id, str(exc))
                self.link_cache.invalidate(account_key=acc_key)
                return _err(503, f"账号 {target_acc.name}({target_acc.uid_masked}) 鉴权失效，请重新扫码", acc_id=target_acc.id, acc_name=target_acc.name)
            except (FileNotFoundError, BatchError) as exc:
                # L1/L2 历史副本已被删或失效时自动核实自愈一次
                if tier in ("HIT", "PROBE"):
                    try:
                        link, hit, tier = _recover_stale_replica(exc)
                    except BatchFatalError as fexc:
                        self.accounts.mark_auth_failed(target_acc.id, str(fexc))
                        self.link_cache.invalidate(account_key=acc_key)
                        return _err(503, f"账号 {target_acc.name}({target_acc.uid_masked}) 鉴权失效，请重新扫码", acc_id=target_acc.id, acc_name=target_acc.name)
                    except Exception as exc2:
                        self.accounts.mark_failure(target_acc.id, str(exc2))
                        return _err(502, f"重建副本后获取直链仍失败: {exc2}", acc_id=target_acc.id, acc_name=target_acc.name)
                else:
                    self.accounts.mark_failure(target_acc.id, str(exc))
                    return _err(502, f"获取 115 直链失败: {exc}", acc_id=target_acc.id, acc_name=target_acc.name)
            except TimeoutError as exc:
                # 并发等待直链超时不计入小号连续失败，避免误触发冷却
                return _err(504, f"等待 115 直链响应超时: {exc}", acc_id=target_acc.id, acc_name=target_acc.name)
            except (BudgetExceededError, Exception) as exc:
                self.accounts.mark_failure(target_acc.id, str(exc))
                return _err(502, f"获取 115 直链失败: {exc}", acc_id=target_acc.id, acc_name=target_acc.name)

            ms = int((time.monotonic() - t0) * 1000)
            if not hit or target_acc.fail_streak > 0:
                self._enqueue_mark_ok(target_acc.id, dispatched=(not hit))
            if policy.mode == "pool" and policy.last_account_id != target_acc.id:
                self._update_last_account(policy.emby_user_id, target_acc.id)
            self.sessions.record_activity(
                emby_user_id=policy.emby_user_id,
                emby_user_name=policy.name,
                account_id=target_acc.id,
                account_name=target_acc.name,
                item_id=item_id,
                sha1=ref.sha1,
                file_name=ref.name,
                tier=tier,
                client_type=ctype,
                ua=ua,
                ip=client_ip,
            )
            if self._should_log_play(uid=policy.emby_user_id, acc_id=target_acc.id, sha1=ref.sha1, ctype=ctype, tier=tier, hit=hit):
                self._record_event(
                    policy=policy,
                    account_id=target_acc.id,
                    account_name=target_acc.name,
                    tier=tier,
                    ref=ref,
                    item_id=item_id,
                    ua=ua,
                    client_type=ctype,
                    ip=client_ip,
                    status=302,
                    ms=ms,
                    hit=hit,
                )
                self._log(
                    f"[播放 302] {self._tier_label(tier, hit)} | {policy.name} -> {target_acc.name}({target_acc.uid_masked}) | "
                    f"{ms}ms | {ctype} | {ref.name}"
                )
            return RouteDecision(
                action="redirect",
                status=302,
                location=link.url,
                tier=tier,
                account_name=target_acc.name,
                cache_hit=hit,
            )
        finally:
            if reserved_acc_id is not None:
                self.sessions.release_reservation(reserved_acc_id)

    def _fetch_link(self, api: Any, pickcode: str, ua: str) -> DirectLink:
        url_obj = api.get_download_url(pickcode, user_agent=ua, strict=True)
        url_str = str(url_obj or "").strip()
        if not url_str or not url_str.startswith(("http://", "https://")):
            raise RuntimeError(f"115 未返回有效直链 (pickcode={pickcode})")
        return DirectLink(
            url=url_str,
            headers=dict(getattr(url_obj, "headers", None) or {"user-agent": ua}),
            expires_at=time.monotonic() + float(self.cfg.proxy.link_cache_ttl),
        )


__all__ = ["EmbyUserPolicy", "RouteDecision", "PlaybackRouter"]
