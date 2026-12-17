# -*- coding: utf-8 -*-
"""
tidy_jobs 数据访问层（SQLite Schema v8）：作业入队、状态流转、心跳、取消、恢复与历史查询。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from ..core.db import utc_now_iso

ACTIVE_TIDY_STATES: tuple[str, ...] = ("queued", "running", "cancelling")
TERMINAL_TIDY_STATES: tuple[str, ...] = ("done", "partial", "failed", "cancelled", "interrupted")


def _row_to_job(row: sqlite3.Row, *, include_summary: bool = True) -> dict[str, Any]:
    d = dict(row)
    for jk, short in (("options_json", "options"), ("progress_json", "progress"), ("summary_json", "summary")):
        raw = d.pop(jk, "{}")
        if jk == "summary_json" and not include_summary:
            # 列表页仍保留核心数字字段供徽标展示，剥离大预览数组
            try:
                s = json.loads(raw or "{}")
                if isinstance(s, dict):
                    s = {k: v for k, v in s.items() if not str(k).endswith("_preview") and k != "touched_cids"}
                d[short] = s if isinstance(s, dict) else {}
            except Exception:
                d[short] = {}
        else:
            try:
                parsed = json.loads(raw or "{}")
                d[short] = parsed if isinstance(parsed, dict) else {}
            except Exception:
                d[short] = {}
    return d


def tidy_job_create(
    conn: sqlite3.Connection,
    *,
    kind: str,
    uid: str = "",
    parent_id: Optional[int] = None,
    scan_cid: str = "",
    scan_path: str = "",
    out_cid: str = "",
    out_path: str = "",
    options: Optional[dict[str, Any]] = None,
    plan_sha256: str = "",
    metadb_fp: str = "",
) -> int:
    now = utc_now_iso()
    cur = conn.execute(
        """
        INSERT INTO tidy_jobs (
            kind, parent_id, state, control, uid,
            scan_cid, scan_path, out_cid, out_path,
            options_json, plan_sha256, metadb_fp, created_at
        ) VALUES (?,?, 'queued', '', ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            kind,
            parent_id,
            str(uid or ""),
            str(scan_cid or ""),
            str(scan_path or ""),
            str(out_cid or ""),
            str(out_path or ""),
            json.dumps(options or {}, ensure_ascii=False, separators=(",", ":")),
            str(plan_sha256 or ""),
            str(metadb_fp or ""),
            now,
        ),
    )
    return int(cur.lastrowid)


def tidy_job_get(conn: sqlite3.Connection, job_id: int, *, include_summary: bool = True) -> Optional[dict[str, Any]]:
    row = conn.execute("SELECT * FROM tidy_jobs WHERE id=?", (int(job_id),)).fetchone()
    return _row_to_job(row, include_summary=include_summary) if row else None


def tidy_job_active(conn: sqlite3.Connection) -> Optional[dict[str, Any]]:
    row = conn.execute(
        "SELECT * FROM tidy_jobs WHERE state IN ('running','cancelling','queued') ORDER BY id ASC LIMIT 1"
    ).fetchone()
    return _row_to_job(row, include_summary=False) if row else None


def tidy_job_has_active(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM tidy_jobs WHERE state IN ('running','cancelling','queued') LIMIT 1"
    ).fetchone()
    return row is not None


def tidy_job_next_queued(conn: sqlite3.Connection) -> Optional[dict[str, Any]]:
    row = conn.execute("SELECT * FROM tidy_jobs WHERE state='queued' ORDER BY id ASC LIMIT 1").fetchone()
    return _row_to_job(row, include_summary=False) if row else None


def tidy_job_list(
    conn: sqlite3.Connection,
    *,
    kind: str = "",
    state: str = "",
    task_mode: str = "",
    offset: int = 0,
    limit: int = 50,
) -> tuple[list[dict[str, Any]], int]:
    where = []
    params: list[Any] = []
    if kind:
        where.append("kind=?")
        params.append(kind)
    if state:
        where.append("state=?")
        params.append(state)
    tm = str(task_mode or "").strip().lower()
    if tm == "merge":
        where.append("options_json LIKE '%\"task_mode\":\"merge\"%'")
    elif tm == "tidy":
        where.append("options_json NOT LIKE '%\"task_mode\":\"merge\"%'")
    wsql = (" WHERE " + " AND ".join(where)) if where else ""
    tot = int(conn.execute(f"SELECT COUNT(*) FROM tidy_jobs{wsql}", params).fetchone()[0])
    lim = max(1, min(100, int(limit or 50)))
    off = max(0, int(offset or 0))
    rows = conn.execute(
        f"SELECT * FROM tidy_jobs{wsql} ORDER BY id DESC LIMIT ? OFFSET ?",
        [*params, lim, off],
    ).fetchall()
    return [_row_to_job(r, include_summary=False) for r in rows], tot


def tidy_job_mark_running(conn: sqlite3.Connection, job_id: int, *, pid: int, phase: str = "init") -> None:
    now = utc_now_iso()
    conn.execute(
        "UPDATE tidy_jobs SET state='running', pid=?, phase=?, started_at=COALESCE(started_at, ?), heartbeat_at=? WHERE id=?",
        (int(pid), phase, now, now, int(job_id)),
    )


def tidy_job_heartbeat(
    conn: sqlite3.Connection,
    job_id: int,
    *,
    phase: Optional[str] = None,
    progress: Optional[dict[str, Any]] = None,
    bump_cloud_seq: bool = False,
) -> str:
    """更新心跳与进度，返回最新 control 字段（用于优雅取消轮询）。"""
    now = utc_now_iso()
    sets = ["heartbeat_at=?"]
    params: list[Any] = [now]
    if phase is not None:
        sets.append("phase=?")
        params.append(str(phase))
    if progress is not None:
        sets.append("progress_json=?")
        params.append(json.dumps(progress, ensure_ascii=False, separators=(",", ":")))
    if bump_cloud_seq:
        sets.append("cloud_seq = cloud_seq + 1")
    params.append(int(job_id))
    conn.execute(f"UPDATE tidy_jobs SET {', '.join(sets)} WHERE id=?", params)
    row = conn.execute("SELECT control FROM tidy_jobs WHERE id=?", (int(job_id),)).fetchone()
    return str(row[0] or "") if row else ""


def tidy_job_finish(
    conn: sqlite3.Connection,
    job_id: int,
    *,
    state: str,
    summary: Optional[dict[str, Any]] = None,
    run_id: Optional[str] = None,
    plan_sha256: Optional[str] = None,
    metadb_fp: Optional[str] = None,
    error: str = "",
    phase: Optional[str] = None,
) -> None:
    now = utc_now_iso()
    sets = ["state=?", "finished_at=?", "heartbeat_at=?", "error=?"]
    params: list[Any] = [state, now, now, str(error or "")[:2000]]
    if summary is not None:
        sets.append("summary_json=?")
        params.append(json.dumps(summary, ensure_ascii=False, separators=(",", ":")))
    if run_id is not None:
        sets.append("run_id=?")
        params.append(str(run_id))
    if plan_sha256 is not None:
        sets.append("plan_sha256=?")
        params.append(str(plan_sha256))
    if metadb_fp is not None:
        sets.append("metadb_fp=?")
        params.append(str(metadb_fp))
    if phase is not None:
        sets.append("phase=?")
        params.append(str(phase))
    params.append(int(job_id))
    conn.execute(f"UPDATE tidy_jobs SET {', '.join(sets)} WHERE id=?", params)


def tidy_job_request_cancel(conn: sqlite3.Connection, job_id: int) -> Optional[str]:
    row = conn.execute("SELECT state FROM tidy_jobs WHERE id=?", (int(job_id),)).fetchone()
    if not row:
        return None
    st = str(row[0])
    if st == "queued":
        conn.execute(
            "UPDATE tidy_jobs SET state='cancelled', control='cancel', finished_at=?, error='用户取消排队作业' WHERE id=?",
            (utc_now_iso(), int(job_id)),
        )
        return "cancelled"
    if st in ("running", "cancelling"):
        conn.execute("UPDATE tidy_jobs SET state='cancelling', control='cancel' WHERE id=?", (int(job_id),))
        return "cancelling"
    return st


def tidy_job_update_parent_undo(
    conn: sqlite3.Connection,
    parent_id: int,
    *,
    undo_state: Optional[str] = None,
    wb_state: Optional[str] = None,
) -> None:
    sets = []
    params: list[Any] = []
    if undo_state is not None:
        sets.append("undo_state=?")
        params.append(undo_state)
    if wb_state is not None:
        sets.append("wb_state=?")
        params.append(wb_state)
    if not sets:
        return
    params.append(int(parent_id))
    conn.execute(f"UPDATE tidy_jobs SET {', '.join(sets)} WHERE id=?", params)


def tidy_preview_has_successful_apply(conn: sqlite3.Connection, preview_job_id: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM tidy_jobs WHERE kind='apply' AND parent_id=? AND state IN ('queued','running','cancelling','done','partial') LIMIT 1",
        (int(preview_job_id),),
    ).fetchone()
    return row is not None


def tidy_job_recover_crashed(conn: sqlite3.Connection) -> int:
    """服务重启时恢复上次意外中断的活动作业：apply/undo 标为 interrupted，其余标为 failed。"""
    now = utc_now_iso()
    rows = conn.execute(
        "SELECT id, kind FROM tidy_jobs WHERE state IN ('running','cancelling')"
    ).fetchall()
    n = 0
    for r in rows:
        jid, kind = int(r[0]), str(r[1])
        new_st = "interrupted" if kind in ("apply", "undo_cloud") else "failed"
        conn.execute(
            "UPDATE tidy_jobs SET state=?, finished_at=?, error=? WHERE id=?",
            (new_st, now, "面板服务重启导致作业中断", jid),
        )
        n += 1
    return n


def tidy_job_delete(conn: sqlite3.Connection, job_id: int) -> bool:
    cur = conn.execute("DELETE FROM tidy_jobs WHERE id=? AND state NOT IN ('queued','running','cancelling')", (int(job_id),))
    return cur.rowcount > 0


def tidy_jobs_overview(conn: sqlite3.Connection, *, recent_limit: int = 5) -> dict[str, Any]:
    active = tidy_job_active(conn)
    rows = conn.execute(
        "SELECT * FROM tidy_jobs ORDER BY id DESC LIMIT ?",
        (max(1, min(20, int(recent_limit))),),
    ).fetchall()
    return {
        "active": active,
        "recent": [_row_to_job(r, include_summary=False) for r in rows],
    }


def tidy_jobs_prune_candidates(conn: sqlite3.Connection, *, keep_recent: int = 200, keep_days: int = 90) -> list[int]:
    """找出可安全清理的旧作业 ID（永不清理活动作业，永不自动清理仍有未回滚 ops 的 apply 作业）。"""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=max(7, int(keep_days)))).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = conn.execute(
        """
        SELECT id, kind, undo_state, created_at FROM tidy_jobs
        WHERE state NOT IN ('queued','running','cancelling')
        ORDER BY id DESC
        """
    ).fetchall()
    out: list[int] = []
    for idx, r in enumerate(rows):
        jid, kind, undo_st, created = int(r[0]), str(r[1]), str(r[2] or ""), str(r[3] or "")
        if idx < keep_recent and created >= cutoff:
            continue
        if kind == "apply" and not undo_st:
            continue
        out.append(jid)
    return out
