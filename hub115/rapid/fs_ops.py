# -*- coding: utf-8 -*-

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Callable
from typing import Any

from ..core.db import fs_ops_add, transaction


def _write_with_retry(conn: sqlite3.Connection, db_lock: threading.Lock, write: Callable[[], None]) -> None:
    for delay in (0.05, 0.15, None):
        try:
            with db_lock:
                busy_timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
                conn.execute(f"PRAGMA busy_timeout={min(busy_timeout, 100)}")
                try:
                    with transaction(conn):
                        write()
                finally:
                    conn.execute(f"PRAGMA busy_timeout={busy_timeout}")
            return
        except sqlite3.OperationalError as exc:
            error_name = getattr(exc, "sqlite_errorname", "")
            locked = error_name.startswith(("SQLITE_BUSY", "SQLITE_LOCKED")) or str(exc).startswith(
                ("database is locked", "database table is locked", "database schema is locked")
            )
            if delay is None or not locked:
                raise
            time.sleep(delay)


def enqueue_job_fs_op(
    conn: sqlite3.Connection,
    db_lock: threading.Lock,
    *,
    uid: str,
    payload: dict[str, Any],
    cloud_detail: dict[str, Any],
    bump_seq: bool,
) -> None:
    if not bump_seq:
        with db_lock:
            fs_ops_add(conn, op="upload", uid=uid, payload=payload, cloud_detail=cloud_detail)
        return

    def write() -> None:
        fs_ops_add(conn, op="upload", uid=uid, payload=payload, cloud_detail=cloud_detail, in_tx=True)
        conn.execute("UPDATE rapid_jobs SET fs_ops_seq = fs_ops_seq + 1 WHERE id = ?", (payload["job_id"],))

    _write_with_retry(conn, db_lock, write)


def report_job_fs_ops_failure(
    conn: sqlite3.Connection,
    db_lock: threading.Lock,
    *,
    job_id: int,
    pending_count: int,
    exc: Exception,
    log: Callable[[str], None] | None,
    log_prefix: str,
) -> None:
    pending = f"{pending_count} 条变更未落盘" if pending_count else "统一刷新信号未落盘"
    msg = f"任务 #{job_id} 本地 STRM/Emby 联动失败，{pending}：{exc}。请检查数据库并重新同步受影响的映射。"

    def save_error() -> None:
        conn.execute(
            "UPDATE rapid_jobs SET error = CASE WHEN error = '' THEN ? ELSE error || char(10) || ? END WHERE id = ?",
            (msg, msg, job_id),
        )

    try:
        _write_with_retry(conn, db_lock, save_error)
    except sqlite3.Error as report_exc:
        msg += f" 写入任务告警失败：{report_exc}"
    (log or logging.getLogger(__name__).error)(f"{log_prefix} {msg}")
