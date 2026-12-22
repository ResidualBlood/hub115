# -*- coding: utf-8 -*-
"""
hub115 115 生活事件实时增量同步引擎（LifeEngine）。

设计原则：
  - 严格限定 Emby 监控范围：只监听配置中已启用（enabled=True）的映射目录，
    115 网盘其他目录产生的事件一律判定 outside 并彻底剔除（不落 STRM、不留日志、不入面板列表，
    未知外部目录 24 小时负缓存，零重复探测开销）；
  - 绝不影响 302 播放与 MediaInfo：Gate 速率固定 3.0 次/秒（全局槽位仅占 0.33s），
    通过锁外翻页冷却（>=5s App / >=2s Web）与单轮预算控制频率；
  - 严格遵守全局锁序 A -> W，且 A 非阻塞让行（全量同步持有 A 时立即标记 yield 退出码 75）；
  - 单次 tick 划分六阶段：N1 拉取 -> N2 补拉与未知父探测 -> L1~L4(W 锁) 应用/落盘/写穿 -> S 字幕 -> E Emby 队列 -> H 日清理。
"""

from __future__ import annotations

import gzip
import json
import re
import signal
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

from api115 import (
    BatchError,
    BatchFatalError,
    BudgetExceededError,
)
from api115.life import DELETE_BEHAVIOR_TYPE, MOVE_TYPES
from api115.utils import RISK_PAT, extract_file_ext

from ..core.config import HubConfig, MappingCfg
from ..core.db import (
    connect,
    dir_probe_get,
    dir_probe_set,
    emby_count_pending,
    finish_sync_run,
    life_cleanup,
    life_commit_applied,
    life_get_state,
    life_journal_insert,
    life_load_new,
    life_load_recent,
    life_set_state,
    load_mapping_dirs,
    load_mapping_files,
    load_mapping_row,
    lookup_master_owners,
    mapping_set_held,
    mapping_set_life_cursor,
    mark_mapping_synced,
    pull_counts,
    pull_drop,
    pull_drop_held,
    pull_due,
    pull_enqueue,
    pull_mark_fail,
    pull_ready,
    pull_store_payload,
    transaction,
)
from ..core.locks import (
    AccountLockBusyError,
    LifeSingletonBusyError,
    WriteLockBusyError,
    hub_write_lock,
    life_singleton_lock,
)
from . import apply_trees_locked, load_candidate_trees, run_subtitle_stage
from .emby import EmbyQueue
from .lifeapply import SNAPSHOT_SKEW_SECONDS, PullRequest, TreeIndex, row_to_life_event
from .planner import PlanScope
from .remote import (
    RemoteTree,
    SyncSession,
    _peek_cookie_uid,
    build_tree_from_db,
    dir_parts_excluded,
    load_subtree_payload,
    load_tree_cache,
    peek_tree_cache_meta,
    relist_dir_payload,
    save_tree_cache,
)

LogFn = Callable[[str], None]

_PROBE_FILE_EVENT_TYPES = frozenset((1, 2, 5, 6, 14, 23, 24))
_DIR_CREATE_OR_MOVE_TYPES = frozenset((5, 6, 14, 17, 18, 20))
_MAX_PROBES_PER_TICK = 10


@dataclass
class LifeTickReport:
    status: str = "idle"  # idle|applied|yield|backoff|paused|tripped|flood|error|busy
    exit_code: int = 0
    channel: str = ""
    polled_raw: int = 0
    polled_new: int = 0
    applied_events: int = 0
    outside_purged: int = 0
    pulls_fetched: int = 0
    pulls_merged: int = 0
    probes_done: int = 0
    touched_mappings: list[str] = field(default_factory=list)
    strm_create: int = 0
    strm_rewrite: int = 0
    strm_move: int = 0
    strm_delete: int = 0
    emby_sent: int = 0
    emby_status: str = ""
    api_calls: int = 0
    needs_full: bool = False
    error: str = ""
    duration_sec: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _backfill_pull_meta(payload: dict[str, Any], row: Mapping[str, Any]) -> None:
    mname = str(row.get("mapping_name") or "").strip()
    if mname and not payload.get("mapping_name"):
        payload["mapping_name"] = mname
    anc_raw = str(row.get("ancestors_json") or "").strip()
    if anc_raw and not payload.get("ancestors"):
        try:
            anc = json.loads(anc_raw)
            if isinstance(anc, list) and anc:
                payload["ancestors"] = anc
        except Exception:
            pass


def _enabled_mappings(cfg: HubConfig) -> list[MappingCfg]:
    return [m for m in cfg.mappings if m.enabled]


def _resolve_enabled_root_cids(conn: sqlite3.Connection, cfg: HubConfig) -> dict[str, tuple[MappingCfg, Optional[int]]]:
    """收集全部已启用 Emby 映射的云端根 cloud_cid -> (MappingCfg, db_mapping_id)。"""
    out: dict[str, tuple[MappingCfg, Optional[int]]] = {}
    for m in _enabled_mappings(cfg):
        db_m = load_mapping_row(conn, m.name)
        if db_m is not None and db_m.cloud_cid:
            out[str(db_m.cloud_cid)] = (m, db_m.id)
            continue
        meta = peek_tree_cache_meta(cfg, m.name)
        if meta and meta.get("scan_cid"):
            out[str(meta["scan_cid"])] = (m, None)
            continue
        raw_c = str(m.cloud or "").strip()
        if raw_c.isdigit():
            out[raw_c] = (m, None)
    return out


def _reset_uid_tables(conn: sqlite3.Connection) -> None:
    """换号时清空旧账号残留的生活事件、补拉队列与目录探测缓存。"""
    with transaction(conn):
        conn.execute("DELETE FROM life_events")
        conn.execute("DELETE FROM life_pending_pull")
        conn.execute("DELETE FROM life_dir_probe")
        conn.execute("UPDATE mappings SET tree_life_id = 0, life_flag = CASE life_flag WHEN 'held' THEN 'held' ELSE '' END")


def get_life_status_snapshot(cfg: HubConfig, *, recent_limit: int = 50) -> dict[str, Any]:
    """只读读取生活事件运行状态、补拉统计、Emby 积压与仅限已启用 Emby 目录的最近事件。"""
    if not cfg.db_path.is_file():
        return {
            "enabled": cfg.life.enabled,
            "state": {
                "uid": "",
                "poll_id": 0,
                "poll_time": 0,
                "applied_id": 0,
                "last_poll_at": 0,
                "last_ok_at": 0,
                "last_event_time": 0,
                "channel_eff": cfg.life.channel,
                "status": "idle",
                "paused": 0,
                "fail_streak": 0,
                "next_poll_at": 0,
                "needs_full": 0,
                "last_error": "",
            },
            "pulls": {"queued": 0, "ready": 0, "dead": 0},
            "emby_pending": 0,
            "today_applied": 0,
            "mapping_flags": {},
            "recent_events": [],
            "monitored_mappings": [m.name for m in _enabled_mappings(cfg)],
        }
    conn = connect(cfg.db_path, readonly=True)
    try:
        st = life_get_state(conn)
        p_cnt = pull_counts(conn)
        e_cnt = emby_count_pending(conn)
        enabled_set = {m.name for m in _enabled_mappings(cfg)}
        raw_recent = life_load_recent(conn, limit=max(50, recent_limit * 3), include_outside=False)
        recent = [
            ev
            for ev in raw_recent
            if any(nm.strip() in enabled_set for nm in str(ev.get("mapping_ids") or "").split(",") if nm.strip())
        ][:recent_limit]
        day_start = int(time.time()) - 86400
        try:
            today_applied = int(
                conn.execute(
                    "SELECT COUNT(*) FROM life_events WHERE state = 'applied' AND applied_at >= ?",
                    (day_start,),
                ).fetchone()[0]
            )
        except sqlite3.OperationalError:
            today_applied = 0
        try:
            pending_new = int(
                conn.execute("SELECT COUNT(*) FROM life_events WHERE state = 'new'").fetchone()[0]
            )
        except sqlite3.OperationalError:
            pending_new = 0
        flags: dict[str, str] = {}
        try:
            for r in conn.execute("SELECT name, life_flag FROM mappings WHERE life_flag != ''").fetchall():
                nm = str(r["name"])
                if nm in enabled_set:
                    flags[nm] = str(r["life_flag"])
        except sqlite3.OperationalError:
            pass
        reasons = json.loads(st.get("stats_json") or "{}").get("held", {})
        return {
            "enabled": cfg.life.enabled,
            "held_reasons": {nm: reasons.get(nm) or "删除熔断保护" for nm, f in flags.items() if f == "held"},
            "state": st,
            "pulls": p_cnt,
            "emby_pending": e_cnt,
            "today_applied": today_applied,
            "pending_new": pending_new,
            "mapping_flags": flags,
            "recent_events": recent,
            "monitored_mappings": [m.name for m in _enabled_mappings(cfg)],
        }
    finally:
        conn.close()


class LifeEngine:
    """115 生活事件实时增量引擎（单次 tick 或常驻 run_forever）。"""

    def __init__(self, cfg: HubConfig, logger: Optional[LogFn] = None):
        self.cfg = cfg
        self.logger = logger

    def _log(self, msg: str) -> None:
        if self.logger:
            self.logger(msg)

    def anchor(
        self,
        *,
        mode: str = "auto",
        since_ts: int = 0,
        wait_lock_seconds: float = 15.0,
    ) -> dict[str, Any]:
        """
        锚定生活事件游标（持有 L 锁；联网查最新事件持 A 锁并释放后再持 W 锁写库，严格遵守 A -> W）：
          - auto  : 若所有已启用 mapping 均存在有效 tree_cache 且最小 snapshot_at 距今 <= backfill_max_hours，
                    则进入 backfill 模式从 min(snapshot_at)-120 补齐缺口；否则退化为 now（仅 1 次请求 + needs_full=1）；
          - now   : 单次 latest_life_event() 锚定至当前最新事件，并标记 needs_full=1 交由夜间全量兜底；
          - since : 从指定 Unix 时间戳开始回放。
        """
        with life_singleton_lock(self.cfg):
            conn = connect(self.cfg.db_path, readonly=False)
            try:
                return self._anchor_conn(conn, mode=mode, since_ts=since_ts, wait_lock_seconds=wait_lock_seconds)
            finally:
                conn.close()

    def _anchor_conn(
        self,
        conn: sqlite3.Connection,
        *,
        mode: str = "auto",
        since_ts: int = 0,
        wait_lock_seconds: float = 15.0,
    ) -> dict[str, Any]:
        cur_uid = _peek_cookie_uid(self.cfg.account.cookie_path)
        st = life_get_state(conn)
        uid_changed = bool(st.get("uid") and st["uid"] != cur_uid)

        enabled = _enabled_mappings(self.cfg)
        now = int(time.time())
        eff_mode = str(mode or "auto").strip().lower()
        anchor_id = 0

        if eff_mode == "auto":
            metas: list[dict[str, Any]] = []
            all_ok = bool(enabled) and not int(st.get("needs_full") or 0)
            for m in enabled:
                if not all_ok:
                    break
                db_m = load_mapping_row(conn, m.name)
                if db_m is not None and db_m.life_flag in ("cache_stale", "held"):
                    all_ok = False
                    break
                meta = peek_tree_cache_meta(self.cfg, m.name)
                if meta is None:
                    all_ok = False
                    break
                metas.append(meta)
            max_gap = self.cfg.life.backfill_max_hours * 3600
            if all_ok and metas:
                if all(int(x.get("life_cursor") or 0) > 0 for x in metas):
                    eff_mode = "backfill"
                    anchor_id = min(int(x["life_cursor"]) for x in metas)
                    snaps = [int(x.get("snapshot_at") or 0) for x in metas if int(x.get("snapshot_at") or 0) > 0]
                    since_ts = min(snaps) if snaps else now
                elif all(int(x.get("snapshot_at") or 0) > 0 for x in metas):
                    min_snap = min(int(x["snapshot_at"]) for x in metas)
                    if (now - min_snap) <= max_gap:
                        eff_mode = "backfill"
                        since_ts = max(1, min_snap - SNAPSHOT_SKEW_SECONDS)
                    else:
                        eff_mode = "now"
                else:
                    eff_mode = "now"
            else:
                eff_mode = "now"

        if eff_mode in ("backfill", "since"):
            ts = max(1, int(since_ts or now))
            try:
                with SyncSession(
                    self.cfg,
                    enable_call_log=True,
                    wait_seconds=wait_lock_seconds,
                    max_calls=10,
                    rate=3.0,
                    cookie_only=True,
                    logger=self.logger,
                ) as sess:
                    assert sess.api is not None
                    try:
                        sess.api.ensure_life_recording()
                    except Exception as exc:
                        self._log(f"[hub115-life] 开启生活事件记录选项告警（可忽略）: {exc}")
            except AccountLockBusyError:
                pass
            with hub_write_lock(self.cfg, wait_seconds=30.0, logger=self.logger):
                if uid_changed:
                    self._log(f"[hub115-life] 检测到主号 UID 变更 ({st['uid']} -> {cur_uid})，已清空旧账号增量游标")
                    _reset_uid_tables(conn)
                st_now = life_get_state(conn)
                has_stale = any(
                    (rm := load_mapping_row(conn, m.name)) is not None and rm.life_flag in ("cache_stale", "held")
                    for m in enabled
                )
                keep_needs_full = 1 if (eff_mode != "backfill" or int(st_now.get("needs_full") or 0) or has_stale) else 0
                life_set_state(
                    conn,
                    uid=cur_uid,
                    poll_id=anchor_id,
                    poll_time=ts,
                    applied_id=anchor_id,
                    anchor_mode=eff_mode,
                    anchored_at=now,
                    status="idle",
                    paused=0,
                    fail_streak=0,
                    next_poll_at=0,
                    needs_full=keep_needs_full,
                    last_error="",
                )
            self._log(
                f"[hub115-life] 游标已锚定 ({eff_mode})：poll_id=#{anchor_id}, from_time={ts}（监控 {len(enabled)} 个已启用 Emby 目录）"
            )
            return {
                "mode": eff_mode,
                "uid": cur_uid,
                "poll_id": anchor_id,
                "poll_time": ts,
                "needs_full": keep_needs_full,
            }

        # mode == "now"：先持 A 查最新事件，释放 A 后再持 W 写库
        with SyncSession(
            self.cfg,
            enable_call_log=True,
            wait_seconds=wait_lock_seconds,
            max_calls=10,
            rate=3.0,
            cookie_only=True,
            logger=self.logger,
        ) as sess:
            assert sess.api is not None
            lid, lt = sess.api.latest_life_event(channel=self.cfg.life.channel, app=self.cfg.life.app)
            try:
                sess.api.ensure_life_recording()
            except Exception as exc:
                self._log(f"[hub115-life] 开启生活事件记录选项告警（可忽略）: {exc}")

        with hub_write_lock(self.cfg, wait_seconds=30.0, logger=self.logger):
            if uid_changed:
                self._log(f"[hub115-life] 检测到主号 UID 变更 ({st['uid']} -> {cur_uid})，已清空旧账号增量游标")
                _reset_uid_tables(conn)
            life_set_state(
                conn,
                uid=cur_uid,
                poll_id=lid,
                poll_time=lt,
                applied_id=lid,
                anchor_mode="now",
                anchored_at=now,
                last_event_time=lt,
                status="idle",
                paused=0,
                fail_streak=0,
                next_poll_at=0,
                needs_full=1,
                last_error="",
            )
            for m in enabled:
                db_m = load_mapping_row(conn, m.name)
                if db_m is not None and db_m.life_flag in ("held", "cache_stale"):
                    continue
                mapping_set_life_cursor(conn, m.name, lid)
        self._log(
            f"[hub115-life] 游标已锚定 (now)：poll_id=#{lid}（历史缺口将由下次定时全量自动补齐，监控 {len(enabled)} 个已启用 Emby 目录）"
        )
        return {"mode": "now", "uid": cur_uid, "poll_id": lid, "poll_time": lt, "needs_full": 1}

    def resume(self) -> dict[str, Any]:
        """手动恢复暂停或熔断状态，立即允许下一轮拉取。"""
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            life_set_state(
                conn,
                paused=0,
                status="idle",
                fail_streak=0,
                next_poll_at=0,
                last_error="",
            )
            return life_get_state(conn)
        finally:
            conn.close()

    def pause(self) -> dict[str, Any]:
        """手动暂停生活事件监听。"""
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            life_set_state(conn, paused=1, status="paused")
            return life_get_state(conn)
        finally:
            conn.close()

    def tick(self, *, force: bool = False, dry_run: bool = False) -> LifeTickReport:
        """执行单轮生活事件增量同步（严格遵守 A -> W 锁序与 Emby 监控目录白名单）。"""
        t0 = time.monotonic()
        rep = LifeTickReport()
        try:
            with life_singleton_lock(self.cfg):
                return self._tick_under_singleton(rep, t0, force=force, dry_run=dry_run)
        except LifeSingletonBusyError as exc:
            rep.status = "busy"
            rep.exit_code = 75
            rep.error = str(exc)
            rep.duration_sec = round(time.monotonic() - t0, 3)
            return rep

    def _tick_under_singleton(
        self,
        rep: LifeTickReport,
        t0: float,
        *,
        force: bool,
        dry_run: bool,
    ) -> LifeTickReport:
        enabled = _enabled_mappings(self.cfg)
        if not enabled:
            rep.status = "idle"
            rep.duration_sec = round(time.monotonic() - t0, 3)
            return rep

        if dry_run:
            conn = connect(self.cfg.db_path if self.cfg.db_path.is_file() else None, readonly=self.cfg.db_path.is_file())
        else:
            conn = connect(self.cfg.db_path, readonly=False)

        try:
            now = int(time.time())
            st = life_get_state(conn)

            if int(st.get("paused") or 0) == 1:
                rep.status = "paused"
                rep.duration_sec = round(time.monotonic() - t0, 3)
                return rep

            if str(st.get("status") or "") == "tripped":
                rep.status = "tripped"
                rep.exit_code = 3
                rep.error = str(st.get("last_error") or "生活事件已熔断，请确认后恢复")
                rep.duration_sec = round(time.monotonic() - t0, 3)
                return rep

            cur_uid = _peek_cookie_uid(self.cfg.account.cookie_path)
            uid_changed = bool(st.get("uid") and str(st.get("uid")) != cur_uid)
            if not uid_changed:
                if str(st.get("status") or "") == "flood" and not force:
                    rep.status = "flood"
                    rep.exit_code = 5
                    rep.needs_full = True
                    rep.error = str(st.get("last_error") or "生活事件处于洪峰降级状态，需先执行全量对账或手动恢复")
                    rep.duration_sec = round(time.monotonic() - t0, 3)
                    return rep

                if not force and int(st.get("next_poll_at") or 0) > now:
                    rep.status = "backoff"
                    rep.error = str(st.get("last_error") or "")
                    rep.duration_sec = round(time.monotonic() - t0, 3)
                    return rep

            need_anchor = (
                not st.get("uid")
                or uid_changed
                or (int(st.get("poll_id") or 0) == 0 and int(st.get("poll_time") or 0) == 0)
            )
            if need_anchor:
                if dry_run:
                    rep.status = "idle"
                    rep.error = "尚未锚定游标（dry-run 不自动写入）"
                    rep.duration_sec = round(time.monotonic() - t0, 3)
                    return rep
                try:
                    self._anchor_conn(conn, mode="auto", wait_lock_seconds=0.0)
                except (AccountLockBusyError, WriteLockBusyError):
                    rep.status = "yield"
                    rep.exit_code = 75
                    if not uid_changed:
                        life_set_state(conn, status="yield")
                    rep.duration_sec = round(time.monotonic() - t0, 3)
                    return rep
                except BatchFatalError as exc:
                    rep.status = "error"
                    rep.exit_code = 5
                    rep.error = str(exc)
                    if not uid_changed:
                        streak = int(st.get("fail_streak") or 0) + 1
                        backoff = min(1800, 60 * (2 ** min(streak - 1, 5)))
                        life_set_state(
                            conn, status="error", fail_streak=streak,
                            next_poll_at=now + backoff, last_error=str(exc)[:400],
                        )
                    rep.duration_sec = round(time.monotonic() - t0, 3)
                    return rep
                st = life_get_state(conn)

            # ---- Stage N1 + N2：非阻塞获取 A 锁；N1 生活事件拉取纯走 Cookie（延迟加载 OpenAPI，消除夜间空闲 90m 续期刷屏）
            is_flood = False
            dry_events: list[Any] = []
            deferred_probe_pids: set[str] = set()
            try:
                with SyncSession(
                    self.cfg,
                    enable_call_log=not dry_run,
                    wait_seconds=0.0,
                    max_calls=self.cfg.life.budget_per_tick,
                    rate=3.0,
                    cookie_only=True,
                    logger=self.logger,
                ) as sess:
                    assert sess.api is not None and sess.gate is not None
                    eff_ch = self.cfg.life.channel
                    if eff_ch == "auto" and int(st.get("app_risk_until") or 0) > now:
                        eff_ch = "web"

                    from_id = int(st.get("poll_id") or 0)
                    from_time = 0 if from_id > 0 else int(st.get("poll_time") or 0)
                    max_pages = 50 if (from_id == 0 and from_time > 0) else self.cfg.life.max_pages

                    try:
                        fetch_res = sess.api.iter_life_events(
                            from_id=from_id,
                            from_time=from_time,
                            channel=eff_ch,
                            app=self.cfg.life.app,
                            cooldown=self.cfg.life.cooldown,
                            max_pages=max_pages,
                        )
                    except BatchFatalError:
                        rep.api_calls += sess.gate.call_count
                        raise
                    except (BatchError, BudgetExceededError, Exception) as exc:
                        rep.api_calls += sess.gate.call_count
                        err_s = str(exc)
                        rep.status = "backoff"
                        rep.exit_code = 4
                        rep.error = err_s
                        if not dry_run:
                            streak = int(st.get("fail_streak") or 0) + 1
                            backoff = min(1800, 60 * (2 ** min(streak - 1, 5)))
                            upd: dict[str, Any] = {
                                "status": "backoff",
                                "fail_streak": streak,
                                "next_poll_at": now + backoff,
                                "last_error": err_s[:400],
                            }
                            if (
                                self.cfg.life.channel == "auto"
                                and eff_ch != "web"
                                and (streak >= 3 or RISK_PAT.search(err_s))
                            ):
                                upd["app_risk_until"] = now + 3600
                            life_set_state(conn, **upd)
                        rep.duration_sec = round(time.monotonic() - t0, 3)
                        return rep

                    rep.channel = fetch_res.channel
                    rep.polled_raw = fetch_res.raw_count
                    new_poll_id = max(from_id, fetch_res.max_id)
                    new_poll_time = max(int(st.get("poll_time") or 0), fetch_res.max_time)

                    is_flood = bool(fetch_res.truncated or len(fetch_res.events) > self.cfg.life.flood_events)
                    if is_flood:
                        rep.status = "flood"
                        rep.exit_code = 5
                        rep.needs_full = True
                        msg = f"事件洪峰降级 ({len(fetch_res.events)} 条, truncated={fetch_res.truncated})，将触发全量对账"
                        rep.error = msg
                        self._log(f"[hub115-life] {msg}")
                        if not dry_run:
                            life_set_state(
                                conn,
                                last_poll_at=now,
                                channel_eff=fetch_res.channel,
                                status="flood",
                                fail_streak=0,
                                next_poll_at=0,
                                needs_full=1,
                                last_error=msg,
                            )
                    elif dry_run:
                        dry_events = list(fetch_res.events)
                        rep.polled_new = len(dry_events)
                    else:
                        rep.polled_new = life_journal_insert(
                            conn,
                            fetch_res.events,
                            poll_id=new_poll_id,
                            poll_time=new_poll_time,
                            channel_eff=fetch_res.channel,
                            last_event_time=fetch_res.max_time,
                        )

                    # ---- Stage N2a: 拉取到期 pending_pull（仅实际存在到期补拉时才按需启用 OpenAPI）
                    if not dry_run and not is_flood:
                        pull_drop_held(conn)
                        due = pull_due(conn, now_ts=now, limit=20)
                        if due and not self.cfg.account.cookie_only:
                            sess.api.ensure_open_client()
                        for item in due:
                            if sess.gate.call_count >= max(10, self.cfg.life.budget_per_tick - 10):
                                break
                            cid = str(item["cid"])
                            kind = str(item["kind"])
                            try:
                                if kind == "relist":
                                    payload = relist_dir_payload(sess.api, cid)
                                else:
                                    payload = load_subtree_payload(sess.api, cid, type_filter=0, logger=self.logger)
                                _backfill_pull_meta(payload, item)
                                raw_gz = gzip.compress(
                                    json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                                    compresslevel=3,
                                )
                                pull_store_payload(conn, cid, raw_gz, pulled_at=int(payload["pulled_at"]))
                                rep.pulls_fetched += 1
                            except FileNotFoundError:
                                pull_drop(conn, [cid])
                            except BudgetExceededError:
                                break
                            except BatchFatalError:
                                rep.api_calls += sess.gate.call_count
                                raise
                            except Exception as exc:
                                pull_mark_fail(conn, cid, str(exc))

                        # ---- Stage N2b (P1): 仅对媒体/字幕扩展名的未知父目录做祖先链探测（每轮最多 10 次，非 Emby 目录 24h 负缓存）
                        try:
                            rep.probes_done, probed_pulls, deferred_probe_pids = self._probe_unknown_parents(conn, sess, now)
                            rep.pulls_fetched += probed_pulls
                        except BatchFatalError:
                            rep.api_calls += sess.gate.call_count
                            raise

                        # ---- Stage H-pre: 每日保活生活事件记录开关
                        if (now - int(st.get("housekeep_at") or 0)) >= 86400:
                            try:
                                sess.api.ensure_life_recording()
                            except Exception:
                                pass

                    rep.api_calls += sess.gate.call_count

            except BatchFatalError as exc:
                rep.status = "error"
                rep.exit_code = 5
                rep.error = str(exc)
                if not dry_run:
                    streak = int(st.get("fail_streak") or 0) + 1
                    backoff = min(1800, 60 * (2 ** min(streak - 1, 5)))
                    life_set_state(
                        conn,
                        status="error",
                        fail_streak=streak,
                        next_poll_at=now + backoff,
                        last_error=str(exc)[:400],
                    )
                rep.duration_sec = round(time.monotonic() - t0, 3)
                return rep
            except AccountLockBusyError:
                rep.status = "yield"
                rep.exit_code = 75
                if not dry_run:
                    life_set_state(conn, status="yield")
                    if self.cfg.emby.enabled:
                        self._flush_emby_stage(conn, rep)
                rep.duration_sec = round(time.monotonic() - t0, 3)
                return rep

            # 若洪峰降级，跳过 L/S，仅执行 Emby 与清理
            if is_flood:
                if not dry_run and self.cfg.emby.enabled:
                    self._flush_emby_stage(conn, rep)
                rep.duration_sec = round(time.monotonic() - t0, 3)
                return rep

            # ---- Stage L1~L4：持 W 锁应用事件、Scoped 落盘、写穿 tree_cache v2、原子提交游标（彻底剔除非监控目录事件）
            pending_sub_tasks: list[tuple[MappingCfg, int, Any, Any, int]] = []
            run_id_created: Optional[int] = None
            has_partial_err = False
            has_tripped = False

            if dry_run:
                self._apply_dry_run(conn, dry_events, enabled, rep)
            else:
                try:
                    with hub_write_lock(cfg=self.cfg, wait_seconds=30.0, logger=self.logger):
                        run_id_created, pending_sub_tasks, has_tripped, has_partial_err = self._apply_under_write_lock(
                            conn, enabled, rep, deferred_probe_pids=deferred_probe_pids
                        )
                except WriteLockBusyError as exc:
                    rep.status = "yield"
                    rep.exit_code = 75
                    rep.error = str(exc)
                    rep.duration_sec = round(time.monotonic() - t0, 3)
                    return rep

            # ---- Stage S：外挂字幕补齐（非阻塞尝试 A -> W，忙时自动转 relist 延迟重试）
            if pending_sub_tasks and not dry_run:
                self._run_subtitle_stage(conn, pending_sub_tasks, run_id_created or 0, rep)

            # ---- Stage E：持久化 Emby 精准局部刷新队列（无 A 无 W，安静去抖 + 大目录防刷保护）
            if not dry_run and self.cfg.emby.enabled:
                self._flush_emby_stage(conn, rep)

            # ---- Stage H：每日维护清理过期事件 / dead 补拉 / 过期目录负缓存
            if not dry_run and (now - int(st.get("housekeep_at") or 0)) >= 86400:
                clean_res = life_cleanup(conn, keep_days=self.cfg.life.keep_days)
                if clean_res.get("gap"):
                    rep.needs_full = True

            st_final = life_get_state(conn)
            rep.needs_full = bool(int(st_final.get("needs_full") or 0))
            if has_tripped or str(st_final.get("status") or "") == "tripped":
                rep.status = "tripped"
                rep.exit_code = 3
            elif has_partial_err:
                rep.exit_code = 4
            elif rep.applied_events > 0 or rep.pulls_merged > 0:
                rep.status = "applied"
            else:
                rep.status = "idle"
            rep.duration_sec = round(time.monotonic() - t0, 3)
            return rep
        finally:
            conn.close()

    def _probe_unknown_parents(
        self,
        conn: sqlite3.Connection,
        sess: SyncSession,
        now: int,
    ) -> tuple[int, int, set[str]]:
        """P1：对仅限媒体/字幕扩展名的未知父目录做祖先链探测（每轮 <=10 次，非 Emby 目录 24h 负缓存；超限或瞬时失败的 pid 保留待下轮再探）。"""
        assert sess.api is not None and sess.gate is not None
        new_rows = life_load_new(conn, limit=5000)
        if not new_rows:
            return 0, 0, set()

        video_exts = self.cfg.filters.video_exts
        sub_exts = self.cfg.subtitles.exts
        batch_dir_cids = {
            str(r["file_id"]) for r in new_rows if int(r["type"]) in _DIR_CREATE_OR_MOVE_TYPES
        }
        cand_pids: list[str] = []
        seen_p: set[str] = set()
        for r in new_rows:
            et = int(r["type"])
            if et not in _PROBE_FILE_EVENT_TYPES:
                continue
            pid = str(r["parent_id"] or "").strip()
            if not pid or pid == "0" or pid in seen_p or pid in batch_dir_cids:
                continue
            ext = extract_file_ext(str(r.get("name") or "")).lower()
            if ext not in video_exts and ext not in sub_exts:
                continue
            seen_p.add(pid)
            cand_pids.append(pid)

        if not cand_pids:
            return 0, 0, set()

        _, known_cids = lookup_master_owners(conn, cids=cand_pids)
        root_map = _resolve_enabled_root_cids(conn, self.cfg)
        probes_done = 0
        pulled = 0
        deferred_pids: set[str] = set()

        for pid in cand_pids:
            if pid in known_cids or pid in root_map:
                continue
            cached = dir_probe_get(conn, pid, ttl_seconds=86400)
            if cached is not None:
                continue
            if probes_done >= _MAX_PROBES_PER_TICK or sess.gate.call_count >= max(8, self.cfg.life.budget_per_tick - 5):
                deferred_pids.add(pid)
                continue

            probes_done += 1
            if not self.cfg.account.cookie_only:
                sess.api.ensure_open_client()
            try:
                ancestors = sess.api.get_dir_ancestors(pid)
            except BudgetExceededError:
                deferred_pids.add(pid)
                continue
            except BatchFatalError:
                raise
            except Exception as exc:
                err_s = str(exc)
                if re.search(r"(?:^|\b)(?:20018|50038|990002)(?:\b|$)|不存在|已删除|not\s*found", err_s, re.I):
                    # 父目录在 115 云端已被删除，记为 outside 缓存，避免触发全局事件屏障永久阻塞后续事件
                    dir_probe_set(conn, pid, "outside", None)
                    self._log(f"[hub115-life] 未知父目录 pid={pid} 已不存在，记为 outside 放行后续事件: {err_s}")
                else:
                    self._log(f"[hub115-life] 探测未知父目录 pid={pid} 暂失败（留待下轮重试）: {err_s}")
                    deferred_pids.add(pid)
                continue

            hit_idx = -1
            hit_m: Optional[MappingCfg] = None
            hit_mid: Optional[int] = None
            for idx_a, (acid, _) in enumerate(ancestors):
                if acid in root_map:
                    hit_idx = idx_a
                    hit_m, hit_mid = root_map[acid]
                    break

            if hit_m is None or hit_idx < 0:
                dir_probe_set(conn, pid, "outside", None)
                continue

            rel_chain = ancestors[hit_idx + 1 :]
            rel_parts = [nm for _, nm in rel_chain]
            if dir_parts_excluded(rel_parts, self.cfg):
                dir_probe_set(conn, pid, "excluded", hit_mid)
                continue

            dir_probe_set(conn, pid, "inside", hit_mid)
            if (row_m := load_mapping_row(conn, hit_m.name)) is not None and row_m.life_flag == "held":
                continue  # 冻结映射解冻时全量对账，不登记也不拉取
            # 找出受控根下最顶层的未知祖先目录做整棵 subtree 补拉（附带祖先链供 L2 挂载）
            anc_cids = [c for c, _ in rel_chain]
            _, anc_known = lookup_master_owners(conn, cids=anc_cids)
            top_pos = 0
            for j, (acid, _) in enumerate(rel_chain):
                if acid not in anc_known:
                    top_pos = j
                    break
            if not rel_chain:
                continue
            top_cid = rel_chain[top_pos][0]
            attach_ancestors = [[c, n] for c, n in rel_chain[: top_pos + 1]]
            anc_json = json.dumps(attach_ancestors, ensure_ascii=False, separators=(",", ":"))
            pull_enqueue(
                conn,
                top_cid,
                kind="subtree",
                reason="unknown_parent",
                mapping_name=hit_m.name,
                ancestors_json=anc_json,
            )
            if sess.gate.call_count < max(10, self.cfg.life.budget_per_tick - 8):
                try:
                    payload = load_subtree_payload(sess.api, top_cid, type_filter=0, logger=self.logger)
                    payload["mapping_name"] = hit_m.name
                    payload["ancestors"] = attach_ancestors
                    raw_gz = gzip.compress(
                        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                        compresslevel=3,
                    )
                    pull_store_payload(conn, top_cid, raw_gz, pulled_at=int(payload["pulled_at"]))
                    pulled += 1
                except Exception as exc:
                    pull_mark_fail(conn, top_cid, str(exc))

        return probes_done, pulled, deferred_pids

    def _apply_dry_run(
        self,
        conn: sqlite3.Connection,
        dry_events: list[Any],
        enabled: list[MappingCfg],
        rep: LifeTickReport,
    ) -> None:
        if not dry_events:
            return
        enabled_by_name = {m.name: m for m in enabled}
        fids = [e.file_id for e in dry_events]
        cids = list({e.parent_id for e in dry_events} | {e.file_id for e in dry_events})
        fid_o, cid_o = lookup_master_owners(conn, fids=fids, cids=cids)
        cand_names = {nm for nm in (*fid_o.values(), *cid_o.values()) if nm in enabled_by_name}
        if not cand_names:
            rep.outside_purged = len(dry_events)
            return
        trees: dict[str, RemoteTree] = {}
        for nm in sorted(cand_names):
            mcfg = enabled_by_name[nm]
            db_m = load_mapping_row(conn, nm)
            hit = load_tree_cache(self.cfg, mcfg, expected_cid=db_m.cloud_cid if db_m else "")
            if hit is not None:
                trees[nm] = hit[0]
        idx = TreeIndex(trees, self.cfg)
        for ev in dry_events:
            out = idx.apply_event(ev)
            if out.state == "outside":
                rep.outside_purged += 1
            elif out.state == "applied":
                rep.applied_events += 1
        rep.touched_mappings = sorted(idx.touched_mappings())

    def _apply_under_write_lock(
        self,
        conn: sqlite3.Connection,
        enabled: list[MappingCfg],
        rep: LifeTickReport,
        *,
        deferred_probe_pids: Optional[set[str]] = None,
    ) -> tuple[Optional[int], list[tuple[MappingCfg, int, Any, Any, int]], bool, bool]:
        all_new_rows = life_load_new(conn, limit=50000)
        ready_pulls = pull_ready(conn)
        st = life_get_state(conn)
        cur_applied_id = int(st.get("applied_id") or 0)

        # 未完成未知父目录探测的事件保持 state='new' 留待下轮；按全局事件序号屏障截断，严禁乱序越过
        def_pids = deferred_probe_pids or set()
        deferred_ids = [
            int(r["id"])
            for r in all_new_rows
            if (
                def_pids
                and int(r["type"]) in _PROBE_FILE_EVENT_TYPES
                and str(r["parent_id"] or "") in def_pids
            )
        ]
        barrier_id = min(deferred_ids) if deferred_ids else None
        new_rows = [r for r in all_new_rows if int(r["id"]) < barrier_id] if barrier_id is not None else list(all_new_rows)

        if not new_rows and not ready_pulls:
            if str(st.get("status") or "") not in ("tripped", "paused"):
                life_set_state(conn, status="idle", fail_streak=0, next_poll_at=0, last_error="")
            return None, [], False, False

        enabled_by_name = {m.name: m for m in enabled}
        raw_max_id = max([cur_applied_id, *(int(r["id"]) for r in new_rows)])
        max_ev_id = max(cur_applied_id, min(raw_max_id, barrier_id - 1)) if barrier_id is not None else raw_max_id

        # 解压 ready_pulls 载荷，同时提取可能携带的 mapping_name 与祖先 cid
        decoded_pulls: list[tuple[dict[str, Any], dict[str, Any]]] = []
        extra_cids: set[str] = set()
        forced_mappings: set[str] = set()
        for p in ready_pulls:
            cid = str(p["cid"])
            extra_cids.add(cid)
            try:
                raw_bytes = p["payload"]
                payload = json.loads(gzip.decompress(raw_bytes).decode("utf-8")) if raw_bytes else {}
            except Exception:
                payload = {}
            if isinstance(payload, dict):
                _backfill_pull_meta(payload, p)
            if payload.get("mapping_name") in enabled_by_name:
                forced_mappings.add(str(payload["mapping_name"]))
            decoded_pulls.append((p, payload))

        # 快速预筛选：仅定位实际被本批事件或补拉命中的已启用 Emby 映射，零加载未受影响的 38w 大树
        fids = [str(r["file_id"]) for r in new_rows]
        cids = list({str(r["parent_id"]) for r in new_rows} | {str(r["file_id"]) for r in new_rows} | extra_cids)
        fid_owners, cid_owners = lookup_master_owners(conn, fids=fids, cids=cids)
        root_map = _resolve_enabled_root_cids(conn, self.cfg)

        cand_names: set[str] = set(forced_mappings)
        for nm in (*fid_owners.values(), *cid_owners.values()):
            if nm in enabled_by_name:
                cand_names.add(nm)
        for c in cids:
            if c in root_map:
                cand_names.add(root_map[c][0].name)
        # 元数据文件不入库，移出、跨映射移动或缺父目录的删除反查不到来源映射：按缓存清单定位。
        # 只认能正常加载的缓存，免得多出一个缺树的候选而卡住全局游标
        gone = {
            fid
            for r in new_rows
            if (int(r["type"]) in MOVE_TYPES or (int(r["type"]) == DELETE_BEHAVIOR_TYPE and str(r["parent_id"] or "") in ("", "0")))
            and (fid := str(r["file_id"])) not in fid_owners and fid not in cid_owners
        }
        for m in enabled if gone else ():
            if m.name in cand_names or not self.cfg.metadata_exts(m):
                continue
            row = load_mapping_row(conn, m.name)
            if row is not None and row.life_flag in ("held", "cache_stale"):
                continue
            subs_on = self.cfg.subtitles.enabled if m.subtitles is None else bool(m.subtitles)
            hit = load_tree_cache(self.cfg, m, expected_cid=row.cloud_cid if row else "", include_subtitles=subs_on)
            if hit is not None and not gone.isdisjoint(hit[0].meta_files):
                cand_names.add(m.name)
        if any(
            cid_owners.get(str(p["cid"])) not in enabled_by_name
            and str(p["cid"]) not in root_map
            and payload.get("mapping_name") not in enabled_by_name
            for p, payload in decoded_pulls
        ):
            cand_names.update(enabled_by_name.keys())
        db_row_by_name: dict[str, Any] = {}
        protected_mappings: set[str] = set()
        for m in enabled:
            db_m = load_mapping_row(conn, m.name)
            db_row_by_name[m.name] = db_m
            if db_m is not None and db_m.life_flag in ("held", "cache_stale"):
                protected_mappings.add(m.name)
            elif db_m is not None and db_m.tree_life_id < cur_applied_id:
                cand_names.add(m.name)
        # 删除熔断只冻结出事映射：不加载、不规划，其事件按监控外剔除，解冻时全量对账；但其受控根被删仍全局熔断
        frozen = {nm for nm, row in db_row_by_name.items() if row is not None and row.life_flag == "held"}
        cand_names -= frozen
        root_tripped = any(
            int(r["type"]) == DELETE_BEHAVIOR_TYPE and (hit := root_map.get(str(r["file_id"]))) is not None
            and hit[0].name in frozen and int(r["id"]) > db_row_by_name[hit[0].name].tree_life_id
            for r in new_rows
        )
        if root_tripped:
            life_set_state(conn, status="tripped")  # 先于事件清除，中断也不丢

        untouched_caught_up = {
            m.name: max_ev_id
            for m in enabled
            if m.name not in cand_names
            and m.name not in protected_mappings
            and db_row_by_name.get(m.name) is not None
            and (db_row_by_name[m.name].tree_life_id >= cur_applied_id or cur_applied_id == 0)
        }

        # 极速通道：所有事件全部属于非 Emby 外部目录且无待合并补拉 -> 0 MB 内存、毫秒级剔除并推进游标
        if not cand_names and not decoded_pulls and not root_tripped:
            purge_ids = [int(r["id"]) for r in new_rows]
            life_commit_applied(
                conn,
                event_marks=(),
                applied_id=max_ev_id,
                mapping_cursors=untouched_caught_up,
                drop_pull_cids=(),
                purge_outside_ids=purge_ids,
            )
            if str(st.get("status") or "") not in ("tripped", "paused"):
                life_set_state(conn, status="idle")
            rep.outside_purged = len(purge_ids)
            return None, [], False, False

        # 加载候选的已启用 Emby 映射目录树（不加载任何停用映射或未受影响映射）
        loaded_trees, db_snapshots, rebuilt_from_db, catchup_scopes, catchup_pulls = load_candidate_trees(
            conn,
            self.cfg,
            sorted(cand_names),
            cur_applied_id=cur_applied_id,
            logger=self.logger,
        )

        missing_cands = cand_names - set(loaded_trees.keys())
        if missing_cands:
            miss_s = ", ".join(sorted(missing_cands))
            msg = f"候选映射目录树缺失 ({miss_s})，请先执行一次全量同步"
            self._log(f"[hub115-life] {msg}，已置 needs_full=1 并跳过本轮清理")
            life_set_state(conn, needs_full=1, last_error=msg)
            rep.needs_full = True
            rep.error = msg
            return None, [], False, True

        idx = TreeIndex(loaded_trees, self.cfg)
        pull_merge_owners: list[tuple[str, Optional[str]]] = []
        unknown_pull_cids: list[str] = []
        new_pulls: list[PullRequest] = list(catchup_pulls)
        for p, payload in decoded_pulls:
            cid = str(p["cid"])
            if not payload:
                unknown_pull_cids.append(cid)
                continue
            merged_m, merge_pulls = idx.merge_pull_payload(cid, payload)
            if merged_m is not None:
                pull_merge_owners.append((cid, merged_m))
            else:
                own_after = idx.dir_owner.get(cid)
                if own_after is not None and own_after[1] == "excluded":
                    pull_merge_owners.append((cid, None))
                else:
                    unknown_pull_cids.append(cid)
            if merge_pulls:
                new_pulls.extend(merge_pulls)

        raw_event_marks: list[tuple[int, str, str, tuple[str, ...]]] = []
        purge_outside_ids: list[int] = []
        mapping_flags: dict[str, str] = {}

        for r in new_rows:
            ev = row_to_life_event(r)
            out = idx.apply_event(ev)
            if out.state == "outside":
                purge_outside_ids.append(ev.id)
                rep.outside_purged += 1
            else:
                raw_event_marks.append((ev.id, out.state, out.action, out.mapping_names))
            if out.pulls:
                new_pulls.extend(out.pulls)
            if out.root_flag is not None:
                rf_m, rf_flag = out.root_flag
                if rf_m not in protected_mappings:
                    mapping_flags[rf_m] = rf_flag
                if rf_flag == "root_deleted":
                    root_tripped = True

        scopes = idx.collect_scopes()
        for nm, cu_sc in catchup_scopes.items():
            prev_sc = scopes.get(nm)
            if prev_sc is None:
                scopes[nm] = cu_sc
            else:
                scopes[nm] = PlanScope(
                    dirty_parents=prev_sc.dirty_parents | cu_sc.dirty_parents,
                    dirty_subtrees=prev_sc.dirty_subtrees | cu_sc.dirty_subtrees,
                )
        touched_names = sorted(scopes.keys())
        rep.touched_mappings = touched_names

        run_id: Optional[int] = None
        pending_sub_tasks: list[tuple[MappingCfg, int, Any, Any, int]] = []
        has_tripped = root_tripped
        has_partial_err = False
        failed_mappings: set[str] = set()
        held_mappings: set[str] = set()
        stats_summary: dict[str, Any] = {}

        if touched_names:
            touched_mcfgs = [enabled_by_name[nm] for nm in touched_names]
            run_id, reports, pending_sub_tasks, _, tripped_now, partial_now = apply_trees_locked(
                self.cfg,
                conn,
                touched_mcfgs,
                loaded_trees,
                scopes=scopes,
                db_snapshots=db_snapshots,
                dry_run=False,
                no_subs=False,
                no_emby=False,
                adopt_strm=False,
                force_delete=False,
                trigger="life",
                logger=self.logger,
            )
            has_tripped = has_tripped or tripped_now
            has_partial_err = has_partial_err or partial_now

            for r in reports:
                if r.plan is not None and r.plan.delete_held:
                    mapping_flags[r.name] = "held"
                    held_mappings.add(r.name)
                    why = "；".join(r.plan.tripped)
                    mapping_set_held(conn, r.name, why)  # 先于游标提交，中断时旗标与原因也不会缺
                    rep.error = f"映射 {r.name} 删除熔断，已单独冻结：{why}"
                    self._log(f"[hub115-life] {rep.error}")
                if r.aborted or r.result is None or r.result.errors:
                    failed_mappings.add(r.name)
                    has_partial_err = True
                    stats_summary[r.name] = {"errors": r.result.errors if r.result else [r.abort_reason]}
                    continue
                st_c = r.result.stats
                rep.strm_create += int(st_c.get("create", 0))
                rep.strm_rewrite += int(st_c.get("rewrite", 0))
                rep.strm_move += int(st_c.get("move", 0)) + int(st_c.get("move_dir", 0))
                rep.strm_delete += int(st_c.get("delete", 0))
                stats_summary[r.name] = dict(st_c)

        # 先登记本批新补拉再推进缓存与游标：中断只会重复登记，不会丢（同 cid 由 pull_enqueue 合并，subtree 优先）
        for pr in new_pulls:
            pull_enqueue(conn, pr.cid, kind=pr.kind, reason=pr.reason, event_id=pr.event_id, delay_sec=pr.delay_sec, mapping_name=pr.mapping_name)

        # L4a: 仅对成功（未失败、未删除熔断、非已有熔断/陈旧保护且缓存成功落盘）的受触及 mapping 推进游标
        uncommitted_mappings = failed_mappings | held_mappings | (protected_mappings & set(loaded_trees.keys()))
        committed_trees: dict[str, int] = {}
        for nm, tree in loaded_trees.items():
            if nm in uncommitted_mappings:
                continue
            tree.life_cursor = max(tree.life_cursor, max_ev_id)
            if nm in scopes or nm in rebuilt_from_db or tree.meta_stale:
                if not save_tree_cache(self.cfg, tree, logger=self.logger):
                    has_partial_err = True
                    failed_mappings.add(nm)
                    uncommitted_mappings.add(nm)
                    continue
            committed_trees[nm] = tree.life_cursor

        event_marks: list[tuple[int, str, str, str]] = []
        uncommitted_ev_ids: list[int] = []
        for eid, ev_st, ev_act, mnames in raw_event_marks:
            if mnames and all(m in uncommitted_mappings for m in mnames):
                uncommitted_ev_ids.append(eid)
                continue
            if ev_st == "applied":
                rep.applied_events += 1
            event_marks.append((eid, ev_st, ev_act, ",".join(mnames)))

        commit_applied_id = max(cur_applied_id, min(uncommitted_ev_ids) - 1) if uncommitted_ev_ids else max_ev_id
        mapping_cursors: dict[str, int] = {
            nm: min(cur, commit_applied_id) for nm, cur in untouched_caught_up.items()
        }
        mapping_cursors.update(committed_trees)
        drop_pull_cids = [
            cid
            for cid, owner_m in pull_merge_owners
            if owner_m is None or owner_m not in uncommitted_mappings
        ]
        rep.pulls_merged = sum(
            1 for _, owner_m in pull_merge_owners if owner_m is not None and owner_m not in uncommitted_mappings
        )

        # L4b: 单事务提交事件标记 + 剔除外部噪音 + 推进游标 + 清理已合并补拉
        life_commit_applied(
            conn,
            event_marks=event_marks,
            applied_id=commit_applied_id,
            mapping_cursors=mapping_cursors,
            mapping_flags=mapping_flags or None,
            drop_pull_cids=drop_pull_cids,
            purge_outside_ids=purge_outside_ids,
        )

        if unknown_pull_cids:
            now_u = int(time.time())
            with transaction(conn):
                conn.execute("UPDATE life_state SET needs_full = 1, updated_at = ? WHERE id = 1", (now_u,))
                for ucid in unknown_pull_cids:
                    conn.execute(
                        "UPDATE life_pending_pull SET state = 'dead', attempts = attempts + 1, "
                        "next_try_at = ?, last_error = ? WHERE cid = ? AND state = 'ready'",
                        (now_u + 86400, "补拉归属未知，无法挂载到受控目录树", str(ucid)),
                    )
            self._log(
                f"[hub115-life] 发现 {len(unknown_pull_cids)} 条归属未知的补拉 ({', '.join(unknown_pull_cids[:5])})，已置 needs_full=1"
            )

        if rebuilt_from_db:
            life_set_state(conn, needs_full=1)

        if root_tripped:
            life_set_state(
                conn,
                status="tripped",
                last_error="检测到受控 Emby 根目录被删除，已自动熔断（未删除本地任何 STRM）",
            )
        elif str(st.get("status") or "") not in ("tripped", "paused"):
            life_set_state(conn, status="idle")

        if run_id is not None and not pending_sub_tasks:
            run_st = "tripped" if has_tripped else ("partial" if has_partial_err else "ok")
            finish_sync_run(conn, run_id, status=run_st, stats=stats_summary, api_calls=rep.api_calls)

        if rep.applied_events > 0 or rep.pulls_merged > 0:
            self._log(
                f"[hub115-life] 增量应用完成: 命中={rep.applied_events} 剔除外部={rep.outside_purged} "
                f"补拉合并={rep.pulls_merged} STRM(+{rep.strm_create}/~{rep.strm_rewrite}/->{rep.strm_move}/-{rep.strm_delete})"
            )
        return run_id, pending_sub_tasks, has_tripped, has_partial_err

    def _run_subtitle_stage(
        self,
        conn: sqlite3.Connection,
        pending_sub_tasks: list[tuple[MappingCfg, int, Any, Any, int]],
        run_id: int,
        rep: LifeTickReport,
    ) -> None:
        rep.api_calls += run_subtitle_stage(
            conn,
            self.cfg,
            pending_sub_tasks,
            run_id=run_id,
            wait_seconds=0.0,
            max_calls=self.cfg.life.budget_per_tick,
            log_prefix="[hub115-life]",
            logger=self.logger,
        )

    def _flush_emby_stage(self, conn: sqlite3.Connection, rep: LifeTickReport) -> None:
        emby_q = EmbyQueue(
            self.cfg.emby,
            delay_seconds=self.cfg.life.emby_delay,
            max_items=self.cfg.life.emby_max_items,
            logger=self.logger,
        )
        ok, sent, detail = emby_q.flush(conn, force=False, single_batch=True)
        rep.emby_sent = sent
        rep.emby_status = "ok" if ok else f"warn:{detail}"

    def run_forever(self) -> int:
        """无面板部署下的独立前台常驻循环（支持 SIGTERM/SIGINT 优雅退出）。"""
        stop = False

        def _on_sig(signum, _frame):
            nonlocal stop
            stop = True
            self._log(f"[hub115-life] 收到信号 {signum}，准备优雅退出...")

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, _on_sig)
            except Exception:
                pass

        self._log(
            f"[hub115-life] 生活事件常驻守护启动 (interval={self.cfg.life.interval}s, "
            f"channel={self.cfg.life.channel}, 监控 {len(_enabled_mappings(self.cfg))} 个已启用 Emby 目录)"
        )
        while not stop:
            try:
                rep = self.tick(force=False, dry_run=False)
                if rep.status in ("error", "tripped", "flood"):
                    self._log(f"[hub115-life] tick={rep.status} err={rep.error}")
            except Exception as exc:
                self._log(f"[hub115-life] tick 未捕获异常: {type(exc).__name__}: {exc}")

            sleep_sec = max(10, int(self.cfg.life.interval))
            end_at = time.monotonic() + sleep_sec
            while not stop and time.monotonic() < end_at:
                time.sleep(min(1.0, max(0.05, end_at - time.monotonic())))
        self._log("[hub115-life] 生活事件常驻守护已退出")
        return 0


__all__ = [
    "LifeTickReport",
    "LifeEngine",
    "get_life_status_snapshot",
]
