# -*- coding: utf-8 -*-
"""
115 滚动 24 小时非秒传实体上传配额账本（QuotaLedger）：
  - 仅统计真实 PUT 到阿里云 OSS 的字节（包含分片重试字节），秒传/已存在/移动改名复用绝不计入；
  - 严格采用十进制 GB（1 GB = 10^9 B，默认 750 GB ≈ 698.5 GiB，代码硬上限 790 GB，彻底规避 800 GB 封禁 5 天红线）；
  - 滚动窗口 = 86400s + slack（默认 30 分钟保守边界），全操作在 SQLite BEGIN IMMEDIATE 事务内原子执行；
  - 支持文件级预占（留 2% + 2 片重试余量）、每分片发送前硬熔断、最早释放倒计时预测与外部客户端手动校准。
"""

from __future__ import annotations

import os
import sqlite3
import time
from datetime import datetime
from typing import Any, Optional

from ..core.config import DEFAULT_DAILY_UPLOAD_BYTES, HARD_MAX_DAILY_UPLOAD_BYTES, HubConfig
from ..core.db import transaction
from ..sync.remote import _peek_cookie_uid
from .dao import _pid_alive


def resolve_master_uid(cfg: HubConfig) -> str:
    """全系统（面板、引擎、CLI）统一使用的 24h 上传配额账本 uid，杜绝读写分裂到不同账本。"""
    return _peek_cookie_uid(cfg.account.cookie_path) or "default"


class FileExceedsDailyLimitError(RuntimeError):
    """单文件体积本身超过 24 小时实体上传上限，无法在单日窗口内完成上传。"""


def _minute_floor(ts: Optional[float] = None) -> int:
    return (int(ts if ts is not None else time.time()) // 60) * 60


class QuotaLedger:
    """跨进程安全的 24h 非秒传实体上传配额管理器（按 115 uid 隔离）。"""

    def __init__(
        self,
        *,
        daily_limit_bytes: int = DEFAULT_DAILY_UPLOAD_BYTES,
        window_slack_min: int = 30,
    ):
        self.limit_bytes = max(10_000_000_000, min(HARD_MAX_DAILY_UPLOAD_BYTES, int(daily_limit_bytes or DEFAULT_DAILY_UPLOAD_BYTES)))
        self.window_sec = 86400 + max(0, min(180, int(window_slack_min or 0))) * 60

    def update_limits(
        self,
        *,
        daily_limit_bytes: Optional[int] = None,
        window_slack_min: Optional[int] = None,
    ) -> None:
        """运行时热更新 24h 配额安全上限与滚动窗口裕量（仍严守 790 GB 代码硬顶）。"""
        if daily_limit_bytes is not None:
            self.limit_bytes = max(
                10_000_000_000,
                min(HARD_MAX_DAILY_UPLOAD_BYTES, int(daily_limit_bytes or DEFAULT_DAILY_UPLOAD_BYTES)),
            )
        if window_slack_min is not None:
            self.window_sec = 86400 + max(0, min(180, int(window_slack_min or 0))) * 60

    def _window_cutoff(self, now: Optional[int] = None) -> int:
        t = int(now if now is not None else time.time())
        return t - self.window_sec

    def gc_stale(self, conn: sqlite3.Connection, *, in_tx: bool = False) -> int:
        """清理超过 48h 的历史分钟桶，并回收崩溃或心跳超时的僵尸预占记录。"""
        now = int(time.time())
        old_cutoff = now - 48 * 3600
        stale_hb = now - 90

        def _do() -> int:
            conn.execute("DELETE FROM upload_quota_buckets WHERE minute_ts < ?", (old_cutoff,))
            rows = conn.execute(
                "SELECT id, owner_pid, heartbeat_at FROM upload_quota_reservations"
            ).fetchall()
            dead_ids = [
                int(r["id"])
                for r in rows
                if int(r["heartbeat_at"] or 0) < stale_hb or not _pid_alive(r["owner_pid"])
            ]
            if dead_ids:
                ph = ",".join("?" for _ in dead_ids)
                conn.execute(f"DELETE FROM upload_quota_reservations WHERE id IN ({ph})", dead_ids)
            return len(dead_ids)

        if in_tx:
            return _do()
        with transaction(conn):
            return _do()

    def _sum_used_and_reserved(self, conn: sqlite3.Connection, uid: str, now: int) -> tuple[int, int]:
        cutoff = self._window_cutoff(now)
        used = int(
            conn.execute(
                "SELECT COALESCE(SUM(bytes), 0) FROM upload_quota_buckets WHERE uid = ? AND minute_ts > ?",
                (uid, cutoff),
            ).fetchone()[0]
        )
        reserved = int(
            conn.execute(
                "SELECT COALESCE(SUM(MAX(0, bytes_remaining)), 0) FROM upload_quota_reservations WHERE uid = ?",
                (uid,),
            ).fetchone()[0]
        )
        return used, reserved

    def _predict_release_time(
        self,
        conn: sqlite3.Connection,
        uid: str,
        need_free_bytes: int,
        now: int,
    ) -> int:
        """按分钟桶时间序累加最早释放的字节数，计算配额足够容纳 need_free_bytes 的最早 Unix 时间戳。"""
        cutoff = self._window_cutoff(now)
        rows = conn.execute(
            "SELECT minute_ts, bytes FROM upload_quota_buckets "
            "WHERE uid = ? AND minute_ts > ? AND bytes > 0 ORDER BY minute_ts ASC",
            (uid, cutoff),
        ).fetchall()
        acc = 0
        for r in rows:
            acc += int(r["bytes"] or 0)
            if acc >= need_free_bytes:
                return int(r["minute_ts"]) + self.window_sec + 60
        # 仍有在途预占时预计 10 分钟后复检
        return now + 600

    def predict_wait_until(self, conn: sqlite3.Connection, uid: str, need_bytes: int) -> int:
        """计算配额足够容纳 need_bytes 时的最早 Unix 时间戳（当前已够则返回 0）。"""
        now = int(time.time())
        used, reserved = self._sum_used_and_reserved(conn, uid, now)
        avail = self.limit_bytes - used - reserved
        if need_bytes <= avail:
            return 0
        return self._predict_release_time(conn, uid, need_bytes - max(0, avail), now)

    def reserve_file(
        self,
        conn: sqlite3.Connection,
        *,
        uid: str,
        job_id: int,
        item_id: int,
        filesize: int,
        part_size: int,
    ) -> tuple[Optional[int], int]:
        """
        开始实体上传前原子预占配额（含 2% + 2 片重试安全缓冲）。
        成功返回 (reservation_id, 0)；配额不足返回 (None, defer_until_ts)；单文件超日限抛 FileExceedsDailyLimitError。
        """
        sz = max(0, int(filesize or 0))
        ps = max(1024 * 1024, int(part_size or 16 * 1024 * 1024))
        safety_reserve = int(sz * 1.02) + min(sz, 2 * ps)
        if sz > self.limit_bytes:
            raise FileExceedsDailyLimitError(
                f"单文件体积 ({sz / 1e9:.2f} GB) 超过 24h 上传上限 ({self.limit_bytes / 1e9:.0f} GB)"
            )
        eff_reserve = min(self.limit_bytes, max(sz, safety_reserve))
        now = int(time.time())
        with transaction(conn):
            self.gc_stale(conn, in_tx=True)
            used, reserved = self._sum_used_and_reserved(conn, uid, now)
            available = self.limit_bytes - used - reserved
            if eff_reserve > available:
                deficit = eff_reserve - max(0, available)
                defer_until = self._predict_release_time(conn, uid, deficit, now)
                return None, defer_until
            cur = conn.execute(
                "INSERT INTO upload_quota_reservations("
                "uid, job_id, item_id, bytes_total, bytes_remaining, owner_pid, heartbeat_at, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (uid, int(job_id), int(item_id), eff_reserve, eff_reserve, os.getpid(), now, now),
            )
            return int(cur.lastrowid), 0

    def consume_part_before_put(
        self,
        conn: sqlite3.Connection,
        *,
        uid: str,
        reservation_id: int,
        part_bytes: int,
    ) -> tuple[bool, int]:
        """
        每个分片 PUT 发送前的硬熔断闸门：先原子记账再发送，绝不少算；
        若因用户下调上限或手动校准导致超额，返回 (False, defer_until_ts) 并在分片边界暂停保留 uploadId。
        """
        pb = max(0, int(part_bytes or 0))
        if pb <= 0:
            return True, 0
        now = int(time.time())
        m_ts = _minute_floor(now)
        with transaction(conn):
            used, _ = self._sum_used_and_reserved(conn, uid, now)
            if (used + pb) > self.limit_bytes:
                defer_until = self._predict_release_time(conn, uid, (used + pb) - self.limit_bytes, now)
                return False, defer_until
            conn.execute(
                "INSERT INTO upload_quota_buckets(uid, minute_ts, bytes) VALUES (?, ?, ?) "
                "ON CONFLICT(uid, minute_ts) DO UPDATE SET bytes = bytes + excluded.bytes",
                (uid, m_ts, pb),
            )
            conn.execute(
                "UPDATE upload_quota_reservations SET bytes_remaining = MAX(0, bytes_remaining - ?), "
                "heartbeat_at = ? WHERE id = ?",
                (pb, now, int(reservation_id)),
            )
            return True, 0

    def release_reservation(self, conn: sqlite3.Connection, reservation_id: Optional[int]) -> None:
        if not reservation_id:
            return
        with transaction(conn):
            conn.execute("DELETE FROM upload_quota_reservations WHERE id = ?", (int(reservation_id),))

    def heartbeat_reservations(self, conn: sqlite3.Connection, pid: Optional[int] = None) -> None:
        p = int(pid if pid is not None else os.getpid())
        now = int(time.time())
        try:
            with transaction(conn):
                conn.execute("UPDATE upload_quota_reservations SET heartbeat_at = ? WHERE owner_pid = ?", (now, p))
        except sqlite3.Error:
            pass

    def add_manual_adjust(
        self,
        conn: sqlite3.Connection,
        *,
        uid: str,
        bytes_added: int,
        hours_ago: float = 1.0,
        note: str = "",
    ) -> dict[str, Any]:
        """手动校准：录入外部客户端（如 115 官方客户端或其他工具）过去 N 小时已上传的实体字节。"""
        b = int(bytes_added or 0)
        if b <= 0:
            raise ValueError("校准上传量必须大于 0")
        if b > HARD_MAX_DAILY_UPLOAD_BYTES:
            raise ValueError("单次校准值超出合理范围")
        ha = max(0.0, min(23.5, float(hours_ago or 0.0)))
        now = int(time.time())
        target_min = _minute_floor(now - int(ha * 3600))
        with transaction(conn):
            conn.execute(
                "INSERT INTO upload_quota_buckets(uid, minute_ts, bytes) VALUES (?, ?, ?) "
                "ON CONFLICT(uid, minute_ts) DO UPDATE SET bytes = bytes + excluded.bytes",
                (uid, target_min, b),
            )
            conn.execute(
                "INSERT INTO upload_quota_adjust(uid, bytes, hours_ago, note, created_at) VALUES (?, ?, ?, ?, ?)",
                (uid, b, ha, str(note or "").strip()[:200], now),
            )
        return self.get_snapshot(conn, uid)

    def get_snapshot(self, conn: sqlite3.Connection, uid: str) -> dict[str, Any]:
        """返回供面板仪表盘展示的 24h 实时配额快照、最早释放倒计时、24 小时柱状图与近期校准记录。"""
        now = int(time.time())
        cutoff = self._window_cutoff(now)
        try:
            rows_b = conn.execute(
                "SELECT minute_ts, bytes FROM upload_quota_buckets "
                "WHERE uid = ? AND minute_ts > ? AND bytes > 0 ORDER BY minute_ts ASC",
                (uid, cutoff),
            ).fetchall()
            rows_r = conn.execute(
                "SELECT id, job_id, item_id, bytes_total, bytes_remaining, owner_pid, heartbeat_at "
                "FROM upload_quota_reservations WHERE uid = ?",
                (uid,),
            ).fetchall()
            rows_a = conn.execute(
                "SELECT id, bytes, hours_ago, note, created_at FROM upload_quota_adjust "
                "WHERE uid = ? ORDER BY id DESC LIMIT 15",
                (uid,),
            ).fetchall()
        except sqlite3.OperationalError:
            rows_b, rows_r, rows_a = [], [], []

        used = sum(int(r["bytes"] or 0) for r in rows_b)
        stale_hb = now - 90
        reserved = sum(
            max(0, int(r["bytes_remaining"] or 0))
            for r in rows_r
            if int(r["heartbeat_at"] or 0) >= stale_hb and _pid_alive(r["owner_pid"])
        )
        remaining = max(0, self.limit_bytes - used - reserved)
        pct = round(min(100.0, ((used + reserved) / max(1, self.limit_bytes)) * 100.0), 1)
        used_pct = round(min(100.0, (used / max(1, self.limit_bytes)) * 100.0), 1)

        # 计算最早一批（按小时聚类）即将释放的时刻与字节数
        next_release_at = 0
        next_release_bytes = 0
        if rows_b:
            first_ts = int(rows_b[0]["minute_ts"])
            first_hour = (first_ts // 3600) * 3600
            next_release_at = first_ts + self.window_sec
            for r in rows_b:
                mt = int(r["minute_ts"])
                if mt < first_hour + 3600:
                    next_release_bytes += int(r["bytes"] or 0)
                else:
                    break

        # 24 个整点柱状图
        cur_hour = (now // 3600) * 3600
        hour_map: dict[int, int] = {}
        for r in rows_b:
            hk = (int(r["minute_ts"]) // 3600) * 3600
            hour_map[hk] = hour_map.get(hk, 0) + int(r["bytes"] or 0)
        hourly_24: list[dict[str, Any]] = []
        for i in range(23, -1, -1):
            hk = cur_hour - i * 3600
            lbl = datetime.fromtimestamp(hk).strftime("%H:00")
            hourly_24.append({"hour_ts": hk, "label": lbl, "bytes": hour_map.get(hk, 0)})

        return {
            "uid": uid,
            "limit_bytes": self.limit_bytes,
            "hard_max_bytes": HARD_MAX_DAILY_UPLOAD_BYTES,
            "window_slack_min": max(0, (self.window_sec - 86400) // 60),
            "used_bytes": used,
            "reserved_bytes": reserved,
            "remaining_bytes": remaining,
            "pct": pct,
            "used_pct": used_pct,
            "next_release_at": next_release_at,
            "next_release_bytes": next_release_bytes,
            "hourly_24": hourly_24,
            "recent_adjusts": [dict(r) for r in rows_a],
            "server_ts": now,
        }


__all__ = ["FileExceedsDailyLimitError", "QuotaLedger", "resolve_master_uid"]
