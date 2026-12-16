# -*- coding: utf-8 -*-
"""GD -> 115 纯秒传任务持久化 SQLite DAO（rapid_jobs / rapid_job_dirs / rapid_job_items）。"""

from __future__ import annotations

import csv
import io
import json
import os
import sqlite3
import time
from collections.abc import Mapping, Sequence
from typing import Any, Optional

from ..core.db import transaction

ACTIVE_JOB_STATES: tuple[str, ...] = ("queued", "scanning", "running", "waiting_sync", "cancelling")
TERMINAL_JOB_STATES: tuple[str, ...] = ("done", "cancelled", "failed")


def _pid_alive(pid: Optional[int]) -> bool:
    if not pid or int(pid) <= 0:
        return False
    p = int(pid)
    if os.name == "nt":
        try:
            import ctypes

            SYNCHRONIZE = 0x00100000
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            h = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, p)
            if not h:
                return False
            try:
                exit_code = ctypes.c_ulong(0)
                if ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(exit_code)):
                    return exit_code.value == 259  # STILL_ACTIVE
                return True
            finally:
                ctypes.windll.kernel32.CloseHandle(h)
        except Exception:
            return False
    try:
        os.kill(p, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def parse_job_row(row: sqlite3.Row | Mapping[str, Any]) -> dict[str, Any]:
    d = dict(row)
    for k, default in (("src_json", []), ("options_json", {})):
        raw = d.get(k)
        if isinstance(raw, str):
            try:
                d[k] = json.loads(raw)
            except Exception:
                d[k] = default
        elif raw is None:
            d[k] = default
    d["src"] = d.pop("src_json", [])
    opts = d.pop("options_json", {})
    if not isinstance(opts, dict):
        opts = {}
    d["options"] = opts
    d["sync_stats"] = opts.get("_sync_stats") if isinstance(opts.get("_sync_stats"), dict) else {}
    # 还原通用源/目标端点（100% 兼容旧版未写入 src_endpoint/dst_endpoint 的 GD -> 115 任务）
    src_ep = opts.get("src_endpoint") if isinstance(opts.get("src_endpoint"), Mapping) else None
    dst_ep = opts.get("dst_endpoint") if isinstance(opts.get("dst_endpoint"), Mapping) else None
    if src_ep and src_ep.get("kind"):
        d["src_endpoint"] = dict(src_ep)
    else:
        d["src_endpoint"] = {
            "kind": "gdrive",
            "drive_id": int(d.get("drive_id") or 0),
            "drive_name": str(d.get("drive_name") or "Google Drive"),
            "id": str(((d.get("src") or [{}])[0] or {}).get("id") or "root"),
            "path": str(d.get("drive_name") or "Google Drive"),
        }
    if dst_ep and dst_ep.get("kind"):
        d["dst_endpoint"] = dict(dst_ep)
    else:
        d["dst_endpoint"] = {
            "kind": "115",
            "drive_id": 0,
            "drive_name": "115 主账号",
            "id": str(d.get("dst_cid") or "0"),
            "path": str(d.get("dst_path") or "/"),
        }
    d["src_kind"] = str(d["src_endpoint"].get("kind") or "gdrive")
    d["dst_kind"] = str(d["dst_endpoint"].get("kind") or "115")
    tm_raw = str(d.get("target_mappings") or "").strip()
    d["target_mappings_list"] = [x for x in tm_raw.split(",") if x] if tm_raw else []

    n_total = int(d.get("n_total") or 0)
    n_done = (
        int(d.get("n_ok") or 0)
        + int(d.get("n_exists") or 0)
        + int(d.get("n_miss") or 0)
        + int(d.get("n_no_sha1") or 0)
        + int(d.get("n_filtered") or 0)
        + int(d.get("n_conflict") or 0)
        + int(d.get("n_failed") or 0)
    )
    d["n_done"] = n_done
    d["n_pending"] = max(0, n_total - n_done)
    d["n_uploaded"] = int(d.get("n_uploaded") or 0)
    d["n_deferred"] = int(d.get("n_deferred") or 0)
    d["bytes_uploaded"] = int(d.get("bytes_uploaded") or 0)
    d["wait_reason"] = str(d.get("wait_reason") or "")
    d["progress_pct"] = round(min(100.0, (n_done / n_total) * 100.0), 1) if n_total > 0 else (
        100.0 if d.get("state") == "done" else 0.0
    )
    return d


def rapid_job_create(
    conn: sqlite3.Connection,
    *,
    drive_id: Optional[int],
    drive_name: str,
    src_items: Sequence[Mapping[str, Any]],
    dst_cid: str,
    dst_path: str,
    options: Mapping[str, Any],
    target_mappings: Sequence[str] = (),
    rule_id: Optional[int] = None,
) -> int:
    now = int(time.time())
    tm_str = ",".join(str(x) for x in target_mappings if x)
    did_val = int(drive_id) if (drive_id is not None and int(drive_id) > 0) else None
    with transaction(conn):
        cur = conn.execute(
            "INSERT INTO rapid_jobs(drive_id, drive_name, rule_id, created_at, src_json, dst_cid, dst_path, options_json, target_mappings, state) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued')",
            (
                did_val,
                str(drive_name or ""),
                int(rule_id) if rule_id is not None else None,
                now,
                json.dumps(list(src_items), ensure_ascii=False),
                str(dst_cid or "0"),
                str(dst_path or "/"),
                json.dumps(dict(options), ensure_ascii=False),
                tm_str,
            ),
        )
        return int(cur.lastrowid)


def rapid_job_get(conn: sqlite3.Connection, job_id: int) -> Optional[dict[str, Any]]:
    try:
        row = conn.execute("SELECT * FROM rapid_jobs WHERE id = ?", (int(job_id),)).fetchone()
    except sqlite3.OperationalError:
        return None
    return parse_job_row(row) if row is not None else None


def rapid_job_list(
    conn: sqlite3.Connection,
    *,
    active_only: bool = False,
    limit: int = 50,
) -> list[dict[str, Any]]:
    lim = max(1, min(200, int(limit or 50)))
    try:
        if active_only:
            ph = ",".join("?" for _ in ACTIVE_JOB_STATES)
            rows = conn.execute(
                f"SELECT * FROM rapid_jobs WHERE state IN ({ph}) ORDER BY id DESC LIMIT ?",
                (*ACTIVE_JOB_STATES, lim),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM rapid_jobs ORDER BY id DESC LIMIT ?",
                (lim,),
            ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [parse_job_row(r) for r in rows]


def rapid_job_next_queued(conn: sqlite3.Connection) -> Optional[dict[str, Any]]:
    now = int(time.time())
    try:
        row = conn.execute(
            "SELECT * FROM rapid_jobs WHERE state = 'queued' AND (cooldown_until = 0 OR cooldown_until <= ?) "
            "ORDER BY id ASC LIMIT 1",
            (now,),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return parse_job_row(row) if row is not None else None


def rapid_job_recover_crashed(conn: sqlite3.Connection, *, stale_seconds: int = 45) -> int:
    """服务启动时将遗留但进程已不存在（或心跳超时）的运行中任务安全置为 paused/cancelled。"""
    try:
        rows = conn.execute(
            "SELECT id, pid, state, heartbeat_at FROM rapid_jobs WHERE state IN ('scanning','running','waiting_sync','cancelling')"
        ).fetchall()
    except sqlite3.OperationalError:
        return 0
    now = int(time.time())
    recovered = 0
    for r in rows:
        hb = int(r["heartbeat_at"] or 0)
        hb_stale = hb > 0 and (now - hb) > max(15, int(stale_seconds))
        if _pid_alive(r["pid"]) and not hb_stale:
            continue
        new_state = "cancelled" if str(r["state"]) == "cancelling" else "paused"
        note = "任务进程因服务重启中断，点击「继续」可断点续跑" if new_state == "paused" else "已终止"
        with transaction(conn):
            conn.execute(
                "UPDATE rapid_jobs SET state = ?, control = '', pid = NULL, finished_at = COALESCE(finished_at, ?), "
                "error = CASE WHEN error='' THEN ? ELSE error END WHERE id = ?",
                (new_state, now if new_state == "cancelled" else None, note, int(r["id"])),
            )
        recovered += 1
    return recovered


def rapid_job_set_control(conn: sqlite3.Connection, job_id: int, action: str) -> dict[str, Any]:
    """控制任务状态：pause / resume / cancel。"""
    act = str(action or "").strip().lower()
    jid = int(job_id)
    now = int(time.time())
    with transaction(conn):
        row = conn.execute("SELECT * FROM rapid_jobs WHERE id = ?", (jid,)).fetchone()
        if row is None:
            raise KeyError(f"未找到秒传任务 #{jid}")
        st = str(row["state"])
        if act == "pause":
            if st == "queued":
                conn.execute("UPDATE rapid_jobs SET state = 'paused', control = '' WHERE id = ?", (jid,))
            elif st in ("scanning", "running", "waiting_sync"):
                conn.execute("UPDATE rapid_jobs SET control = 'pause' WHERE id = ?", (jid,))
        elif act == "cancel":
            if st in ("queued", "paused"):
                conn.execute(
                    "UPDATE rapid_jobs SET state = 'cancelled', control = '', finished_at = ? WHERE id = ?",
                    (now, jid),
                )
            elif st in ("scanning", "running", "waiting_sync", "cancelling"):
                conn.execute(
                    "UPDATE rapid_jobs SET state = 'cancelling', control = 'cancel' WHERE id = ?",
                    (jid,),
                )
        elif act == "resume":
            if st in ("paused", "failed"):
                conn.execute(
                    "UPDATE rapid_jobs SET state = 'queued', control = '', cooldown_until = 0, finished_at = NULL, error = '' WHERE id = ?",
                    (jid,),
                )
        else:
            raise ValueError(f"不支持的任务控制动作: {act!r}")
        updated = conn.execute("SELECT * FROM rapid_jobs WHERE id = ?", (jid,)).fetchone()
        assert updated is not None
        return parse_job_row(updated)


def rapid_job_recount(conn: sqlite3.Connection, job_id: int, *, in_tx: bool = False) -> dict[str, int]:
    """按明细表精确聚合回写任务统计计数，杜绝断点续跑或重试后的计数漂移。"""
    jid = int(job_id)

    def _do() -> dict[str, int]:
        rows = conn.execute(
            "SELECT state, via, COUNT(*) AS cnt, COALESCE(SUM(size), 0) AS sz, COALESCE(SUM(bytes_sent), 0) AS bsent "
            "FROM rapid_job_items WHERE job_id = ? GROUP BY state, via",
            (jid,),
        ).fetchall()
        counts: dict[str, int] = {}
        bytes_ok = 0
        bytes_up = 0
        n_uploaded = 0
        total = 0
        for r in rows:
            s = str(r["state"])
            v = str(r["via"] or "")
            c = int(r["cnt"] or 0)
            counts[s] = counts.get(s, 0) + c
            total += c
            if s == "ok":
                bytes_ok += int(r["sz"] or 0)
                if v == "upload":
                    n_uploaded += c
            bytes_up += int(r["bsent"] or 0)
        n_skipped = counts.get("skipped", 0)
        n_deferred = counts.get("quota_deferred", 0) + counts.get("need_upload", 0) + counts.get("uploading", 0)
        vals = {
            "n_total": total,
            "n_ok": counts.get("ok", 0),
            "n_uploaded": n_uploaded,
            "n_deferred": n_deferred,
            "n_exists": counts.get("exists", 0),
            "n_miss": counts.get("miss", 0),
            "n_no_sha1": counts.get("no_sha1", 0),
            "n_filtered": counts.get("filtered", 0) + n_skipped,
            "n_conflict": counts.get("conflict", 0),
            "n_failed": counts.get("failed", 0) + counts.get("too_large", 0),
            "bytes_ok": bytes_ok,
            "bytes_uploaded": bytes_up,
        }
        conn.execute(
            "UPDATE rapid_jobs SET n_total=?, n_ok=?, n_uploaded=?, n_deferred=?, n_exists=?, n_miss=?, n_no_sha1=?, "
            "n_filtered=?, n_conflict=?, n_failed=?, bytes_ok=?, bytes_uploaded=? WHERE id=?",
            (
                vals["n_total"],
                vals["n_ok"],
                vals["n_uploaded"],
                vals["n_deferred"],
                vals["n_exists"],
                vals["n_miss"],
                vals["n_no_sha1"],
                vals["n_filtered"],
                vals["n_conflict"],
                vals["n_failed"],
                vals["bytes_ok"],
                vals["bytes_uploaded"],
                jid,
            ),
        )
        return vals

    if in_tx:
        return _do()
    with transaction(conn):
        return _do()


def rapid_job_retry_items(conn: sqlite3.Connection, job_id: int, *, states: Sequence[str]) -> tuple[int, dict[str, Any]]:
    """将指定状态（如 failed+uncertain 或 miss）的明细重置为 pending 并重新入队。"""
    jid = int(job_id)
    st_list = [str(s).strip() for s in states if str(s).strip()]
    if not st_list:
        raise ValueError("重试状态列表不能为空")
    now = int(time.time())
    with transaction(conn):
        row = conn.execute("SELECT state FROM rapid_jobs WHERE id = ?", (jid,)).fetchone()
        if row is None:
            raise KeyError(f"未找到秒传任务 #{jid}")
        if str(row["state"]) in ACTIVE_JOB_STATES:
            raise RuntimeError("任务正在运行中，请先暂停或等待完成后再重试")
        ph = ",".join("?" for _ in st_list)
        changed = conn.execute(
            f"UPDATE rapid_job_items SET state = 'pending', reason = '', attempts = 0, updated_at = ? "
            f"WHERE job_id = ? AND state IN ({ph})",
            (now, jid, *st_list),
        ).rowcount
        if changed > 0:
            rapid_job_recount(conn, jid, in_tx=True)
            conn.execute(
                "UPDATE rapid_jobs SET state = 'queued', control = '', cooldown_until = 0, finished_at = NULL, error = '' WHERE id = ?",
                (jid,),
            )
        updated = conn.execute("SELECT * FROM rapid_jobs WHERE id = ?", (jid,)).fetchone()
        assert updated is not None
        return int(changed), parse_job_row(updated)


def rapid_job_delete(conn: sqlite3.Connection, job_id: int) -> bool:
    jid = int(job_id)
    with transaction(conn):
        row = conn.execute("SELECT state FROM rapid_jobs WHERE id = ?", (jid,)).fetchone()
        if row is None:
            return False
        if str(row["state"]) in ACTIVE_JOB_STATES:
            raise RuntimeError("不能删除正在运行或排队中的任务，请先终止")
        conn.execute("DELETE FROM rapid_jobs WHERE id = ?", (jid,))
        return True


def rapid_job_items_page(
    conn: sqlite3.Connection,
    job_id: int,
    *,
    state: str = "",
    q: str = "",
    offset: int = 0,
    limit: int = 100,
) -> dict[str, Any]:
    jid = int(job_id)
    lim = max(1, min(2000, int(limit or 100)))
    off = max(0, int(offset or 0))
    where = ["job_id = ?"]
    args: list[Any] = [jid]
    st = str(state or "").strip()
    if st and st != "all":
        if st == "filtered":
            where.append("state IN ('filtered','skipped')")
        elif st == "failed":
            where.append("state IN ('failed','too_large','uncertain')")
        elif st == "deferred":
            where.append("state IN ('quota_deferred','need_upload','uploading')")
        elif st == "rapid_ok":
            where.append("state = 'ok' AND COALESCE(via,'') <> 'upload'")
        elif st == "uploaded_ok":
            where.append("state = 'ok' AND via = 'upload'")
        else:
            where.append("state = ?")
            args.append(st)
    kw = str(q or "").strip()
    if kw:
        where.append("(name LIKE ? OR rel_dir LIKE ? OR reason LIKE ?)")
        pat = f"%{kw}%"
        args.extend([pat, pat, pat])
    wsql = " AND ".join(where)
    total = int(conn.execute(f"SELECT COUNT(*) FROM rapid_job_items WHERE {wsql}", args).fetchone()[0])
    rows = conn.execute(
        f"SELECT id, gd_id, rel_dir, name, size, sha1, mime, state, via, defer_until, bytes_sent, "
        f"reason, fid, pickcode, dst_cid, attempts, updated_at "
        f"FROM rapid_job_items WHERE {wsql} "
        f"ORDER BY CASE state "
        f"WHEN 'uploading' THEN 0 "
        f"WHEN 'need_upload' THEN 1 "
        f"WHEN 'quota_deferred' THEN 2 "
        f"WHEN 'failed' THEN 3 "
        f"WHEN 'too_large' THEN 3 "
        f"WHEN 'uncertain' THEN 4 "
        f"WHEN 'pending' THEN 5 "
        f"ELSE 6 END ASC, "
        f"id ASC LIMIT ? OFFSET ?",
        (*args, lim, off),
    ).fetchall()
    return {
        "job_id": jid,
        "total": total,
        "offset": off,
        "limit": lim,
        "items": [dict(r) for r in rows],
    }


def rapid_job_enrich_upload_breakdown(conn: sqlite3.Connection, jobs: Sequence[dict[str, Any]]) -> None:
    """一次聚合查询为任务列表精准拆分 n_uploading / n_need_upload / n_quota_deferred / n_uncertain。"""
    ids = [int(j["id"]) for j in jobs if isinstance(j, dict) and j.get("id")]
    if not ids:
        return
    for j in jobs:
        if isinstance(j, dict):
            j.setdefault("n_uploading", 0)
            j.setdefault("n_need_upload", 0)
            j.setdefault("n_quota_deferred", 0)
            j.setdefault("n_upload_queue", 0)
            j.setdefault("n_uncertain", 0)
    try:
        ph = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"SELECT job_id, state, COUNT(*) AS cnt FROM rapid_job_items "
            f"WHERE job_id IN ({ph}) AND state IN ('uploading','need_upload','quota_deferred','uncertain') "
            f"GROUP BY job_id, state",
            ids,
        ).fetchall()
    except sqlite3.OperationalError:
        return
    by_j: dict[int, dict[str, int]] = {}
    for r in rows:
        jid = int(r["job_id"])
        st = str(r["state"] or "")
        by_j.setdefault(jid, {})[st] = int(r["cnt"] or 0)
    for j in jobs:
        if not isinstance(j, dict) or not j.get("id"):
            continue
        m = by_j.get(int(j["id"]), {})
        n_up = int(m.get("uploading", 0))
        n_need = int(m.get("need_upload", 0))
        n_qdef = int(m.get("quota_deferred", 0))
        n_unc = int(m.get("uncertain", 0))
        j["n_uploading"] = n_up
        j["n_need_upload"] = n_need
        j["n_quota_deferred"] = n_qdef
        j["n_upload_queue"] = n_up + n_need
        j["n_uncertain"] = n_unc


def rapid_job_active_transfers(
    conn: sqlite3.Connection,
    *,
    live_snap: Optional[Mapping[str, Any]] = None,
) -> list[dict[str, Any]]:
    """查询当前处于实体上传或合并阶段的活跃会话，并融合跨进程实时双向遥测（GD 下载速率 + 115 上传速率）。"""
    live_items: dict[int, dict[str, Any]] = {}
    if isinstance(live_snap, Mapping) and isinstance(live_snap.get("items"), Mapping):
        for k, v in live_snap["items"].items():
            if isinstance(v, Mapping):
                try:
                    live_items[int(v.get("item_id") or k)] = dict(v)
                except Exception:
                    pass

    out: list[dict[str, Any]] = []
    seen_item_ids: set[int] = set()
    now = int(time.time())
    try:
        rows = conn.execute(
            "SELECT u.id AS session_id, u.job_id, u.item_id, u.size, u.bytes_done, u.part_size, "
            "u.state AS session_state, u.created_at, u.updated_at, "
            "i.name, i.rel_dir, i.state AS item_state, j.drive_name, j.dst_path, j.rule_id "
            "FROM upload_sessions u "
            "JOIN rapid_job_items i ON i.id = u.item_id "
            "JOIN rapid_jobs j ON j.id = u.job_id "
            "WHERE u.state IN ('active','completing') AND j.state IN ('running','waiting_sync') "
            "ORDER BY u.updated_at DESC LIMIT 20"
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []

    for r in rows:
        d = dict(r)
        iid = int(d["item_id"])
        seen_item_ids.add(iid)
        sz = max(1, int(d.get("size") or 0))
        ps = max(1, int(d.get("part_size") or 16 * 1024 * 1024))
        total_parts = max(1, (sz + ps - 1) // ps)
        db_done = min(sz, max(0, int(d.get("bytes_done") or 0)))
        lv = live_items.get(iid)
        if lv is not None:
            up_b = min(sz, max(db_done, int(lv.get("up_bytes") or 0)))
            dl_b = min(sz, max(up_b, int(lv.get("dl_bytes") or 0)))
            dl_bps = int(lv.get("dl_bps") or 0)
            up_bps = int(lv.get("up_bps") or 0)
            d["bytes_done"] = up_b
            d["up_bytes"] = up_b
            d["up_committed_bytes"] = min(sz, max(db_done, int(lv.get("up_committed_bytes") or db_done)))
            d["dl_bytes"] = dl_b
            d["dl_bps"] = dl_bps
            d["up_bps"] = up_bps
            d["speed_bps"] = up_bps
            d["dl_pct"] = round((dl_b / sz) * 100.0, 1)
            d["up_pct"] = round((up_b / sz) * 100.0, 1)
            d["pct"] = d["up_pct"]
            d["dl_active"] = bool(lv.get("dl_active"))
            d["dl_buffered"] = bool(lv.get("dl_buffered"))
            d["up_active"] = bool(lv.get("up_active", True))
            d["lanes"] = int(lv.get("lanes") or 1)
            d["phase"] = str(lv.get("phase") or d.get("session_state") or "transferring")
            d["total_parts"] = int(lv.get("total_parts") or total_parts)
            d["done_parts"] = int(lv.get("done_parts") or min(total_parts, db_done // ps))
            d["eta_sec"] = int(lv.get("eta_sec") or 0)
            d["src_kind"] = str(lv.get("src_kind") or "gdrive")
            d["dst_kind"] = str(lv.get("dst_kind") or "115")
            d["live"] = True
        else:
            elapsed = max(1, now - int(d.get("created_at") or now))
            bps = int(db_done / elapsed)
            rem_sec = int((sz - db_done) / bps) if bps > 1024 else 0
            pct_v = round((db_done / sz) * 100.0, 1)
            d["up_bytes"] = db_done
            d["up_committed_bytes"] = db_done
            d["dl_bytes"] = db_done
            d["dl_bps"] = 0
            d["up_bps"] = bps
            d["speed_bps"] = bps
            d["dl_pct"] = pct_v
            d["up_pct"] = pct_v
            d["pct"] = pct_v
            d["dl_active"] = False
            d["dl_buffered"] = False
            d["up_active"] = True
            d["lanes"] = 1
            d["phase"] = str(d.get("session_state") or "transferring")
            d["total_parts"] = total_parts
            d["done_parts"] = min(total_parts, db_done // ps)
            d["eta_sec"] = rem_sec
            d["src_kind"] = "gdrive"
            d["dst_kind"] = "115"
            d["live"] = False
        out.append(d)

    # 补充刚启动（小文件直传 / init / 续传前缀校验）尚未写入 upload_sessions 的遥测活跃项
    for iid, lv in live_items.items():
        if iid in seen_item_ids:
            continue
        sz = max(1, int(lv.get("size") or 0))
        up_b = min(sz, max(0, int(lv.get("up_bytes") or 0)))
        dl_b = min(sz, max(up_b, int(lv.get("dl_bytes") or 0)))
        out.append(
            {
                "session_id": 0,
                "job_id": int(lv.get("job_id") or 0),
                "item_id": iid,
                "size": int(lv.get("size") or 0),
                "bytes_done": up_b,
                "up_bytes": up_b,
                "up_committed_bytes": int(lv.get("up_committed_bytes") or 0),
                "dl_bytes": dl_b,
                "dl_bps": int(lv.get("dl_bps") or 0),
                "up_bps": int(lv.get("up_bps") or 0),
                "speed_bps": int(lv.get("up_bps") or 0),
                "dl_pct": float(lv.get("dl_pct") or 0.0),
                "up_pct": float(lv.get("up_pct") or 0.0),
                "pct": float(lv.get("up_pct") or 0.0),
                "dl_active": bool(lv.get("dl_active")),
                "dl_buffered": bool(lv.get("dl_buffered")),
                "up_active": bool(lv.get("up_active", True)),
                "part_size": int(lv.get("part_size") or 16 * 1024 * 1024),
                "total_parts": int(lv.get("total_parts") or 1),
                "done_parts": int(lv.get("done_parts") or 0),
                "lanes": int(lv.get("lanes") or 1),
                "phase": str(lv.get("phase") or "transferring"),
                "session_state": "active",
                "item_state": "uploading",
                "name": str(lv.get("name") or ""),
                "rel_dir": str(lv.get("rel_dir") or ""),
                "drive_name": str(lv.get("drive_name") or ""),
                "dst_path": str(lv.get("dst_path") or ""),
                "src_kind": str(lv.get("src_kind") or "gdrive"),
                "dst_kind": str(lv.get("dst_kind") or "115"),
                "eta_sec": int(lv.get("eta_sec") or 0),
                "created_at": int(lv.get("started_at") or now),
                "updated_at": now,
                "live": True,
            }
        )

    # 按任务与启动先后固定排序，避免每 2 秒因瞬时速率波动导致列表行上下跳动
    out.sort(key=lambda x: (int(x.get("job_id") or 0), int(x.get("created_at") or 0), int(x.get("item_id") or 0)))
    return out


def tasks_center_counts(
    conn: sqlite3.Connection,
    *,
    jobs: Sequence[dict[str, Any]],
    transfers: Sequence[dict[str, Any]],
    live_summary: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """聚合任务中心 5 张顶卡统计指标（任务队列 / GD 下载 / 115 上传 / 待传与延后 / 已完成与异常）。"""
    jobs_active = sum(1 for j in jobs if str(j.get("state") or "") in ACTIVE_JOB_STATES)
    jobs_total = len(jobs)
    sum_d = dict(live_summary or {})
    total_dl_bps = int(sum_d.get("total_dl_bps") or sum(int(t.get("dl_bps") or 0) for t in transfers))
    total_up_bps = int(sum_d.get("total_up_bps") or sum(int(t.get("up_bps") or 0) for t in transfers))
    dl_active = int(sum_d.get("active_dl_count") or sum(1 for t in transfers if t.get("dl_active")))
    up_active = int(sum_d.get("active_up_count") or len(transfers))
    active_lanes = int(sum_d.get("active_lanes") or sum(int(t.get("lanes") or 1) for t in transfers))

    uploading = need_upload = quota_deferred = done_rapid = done_uploaded = failed = 0
    try:
        rows = conn.execute(
            "SELECT state, COALESCE(via,'') AS via, COUNT(*) AS c FROM rapid_job_items "
            "WHERE state IN ('uploading','need_upload','quota_deferred','ok','failed','too_large','uncertain') "
            "GROUP BY state, COALESCE(via,'')"
        ).fetchall()
        for r in rows:
            st = str(r["state"] or "")
            via = str(r["via"] or "")
            c = int(r["c"] or 0)
            if st == "uploading":
                uploading += c
            elif st == "need_upload":
                need_upload += c
            elif st == "quota_deferred":
                quota_deferred += c
            elif st == "ok":
                if via == "upload":
                    done_uploaded += c
                else:
                    done_rapid += c
            elif st in ("failed", "too_large", "uncertain"):
                failed += c
    except sqlite3.OperationalError:
        pass

    return {
        "jobs_active": jobs_active,
        "jobs_total": jobs_total,
        "dl_active": dl_active,
        "up_active": up_active,
        "total_dl_bps": total_dl_bps,
        "total_up_bps": total_up_bps,
        "active_lanes": active_lanes,
        "uploading": uploading,
        "need_upload": need_upload,
        "quota_deferred": quota_deferred,
        "queue_total": uploading + need_upload + quota_deferred,
        "done_rapid": done_rapid,
        "done_uploaded": done_uploaded,
        "done_ok": done_rapid + done_uploaded,
        "failed": failed,
    }


def tasks_items_page(
    conn: sqlite3.Connection,
    *,
    tab: str = "all",
    job_id: int = 0,
    state: str = "",
    q: str = "",
    offset: int = 0,
    limit: int = 80,
) -> dict[str, Any]:
    """跨任务或按任务分页查询文件级明细，支持搜索过滤并自动置顶正在上传的文件。"""
    lim = max(1, min(200, int(limit or 80)))
    off = max(0, int(offset or 0))
    where: list[str] = ["1=1"]
    args: list[Any] = []
    if int(job_id or 0) > 0:
        where.append("i.job_id = ?")
        args.append(int(job_id))

    tab_n = str(tab or "all").strip().lower()
    st = str(state or "").strip().lower()
    if st and st != "all":
        if st == "filtered":
            where.append("i.state IN ('filtered','skipped')")
        elif st == "failed":
            where.append("i.state IN ('failed','too_large','uncertain')")
        elif st == "deferred":
            where.append("i.state IN ('uploading','need_upload','quota_deferred')")
        elif st == "rapid_ok":
            where.append("i.state = 'ok' AND COALESCE(i.via,'') <> 'upload'")
        elif st == "uploaded_ok":
            where.append("i.state = 'ok' AND i.via = 'upload'")
        else:
            where.append("i.state = ?")
            args.append(st)
    elif tab_n == "queue":
        where.append("i.state IN ('uploading','need_upload','quota_deferred')")
    elif tab_n == "history":
        where.append("i.state IN ('ok','failed','too_large','uncertain','miss','conflict')")

    kw = str(q or "").strip()
    if kw:
        where.append("(i.name LIKE ? OR i.rel_dir LIKE ? OR i.reason LIKE ? OR j.drive_name LIKE ? OR j.dst_path LIKE ?)")
        pat = f"%{kw}%"
        args.extend([pat, pat, pat, pat, pat])

    wsql = " AND ".join(where)
    order_sql = (
        "ORDER BY i.updated_at DESC, i.id DESC"
        if tab_n == "history"
        else (
            "ORDER BY CASE i.state "
            "WHEN 'uploading' THEN 0 "
            "WHEN 'need_upload' THEN 1 "
            "WHEN 'quota_deferred' THEN 2 "
            "WHEN 'failed' THEN 3 "
            "WHEN 'too_large' THEN 3 "
            "WHEN 'uncertain' THEN 4 "
            "ELSE 5 END ASC, "
            "i.id ASC"
        )
    )
    try:
        total = int(
            conn.execute(
                f"SELECT COUNT(*) FROM rapid_job_items i JOIN rapid_jobs j ON j.id = i.job_id WHERE {wsql}",
                args,
            ).fetchone()[0]
        )
        rows = conn.execute(
            f"SELECT i.id, i.job_id, i.gd_id, i.rel_dir, i.name, i.size, i.sha1, i.state, i.via, "
            f"i.defer_until, i.bytes_sent, i.reason, i.fid, i.pickcode, i.updated_at, "
            f"j.drive_name, j.dst_path, j.state AS job_state "
            f"FROM rapid_job_items i JOIN rapid_jobs j ON j.id = i.job_id "
            f"WHERE {wsql} {order_sql} LIMIT ? OFFSET ?",
            (*args, lim, off),
        ).fetchall()
    except sqlite3.OperationalError:
        return {"total": 0, "offset": off, "limit": lim, "items": []}
    return {"total": total, "offset": off, "limit": lim, "items": [dict(r) for r in rows]}


def _safe_csv_cell(val: Any) -> Any:
    """防止 Excel / LibreOffice 打开 CSV 时将 =/+/-/@ 开头的云端文件名当公式执行。"""
    if isinstance(val, str) and val and val[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + val
    return val


def rapid_job_export_csv(conn: sqlite3.Connection, job_id: int, *, state: str = "") -> str:
    """导出任务明细 CSV（带 UTF-8 BOM，兼容 Excel 直接打开中文不乱码并防护公式注入）。"""
    jid = int(job_id)
    where = ["job_id = ?"]
    args: list[Any] = [jid]
    st = str(state or "").strip()
    if st and st != "all":
        where.append("state = ?")
        args.append(st)
    rows = conn.execute(
        f"SELECT rel_dir, name, size, sha1, state, reason, gd_id, fid, pickcode, updated_at "
        f"FROM rapid_job_items WHERE {' AND '.join(where)} ORDER BY rel_dir ASC, name ASC",
        args,
    ).fetchall()
    buf = io.StringIO()
    buf.write("\ufeff")
    w = csv.writer(buf)
    w.writerow(["相对目录", "文件名", "大小(字节)", "SHA-1", "状态", "说明", "GD文件ID", "115文件ID", "115 Pickcode"])
    for r in rows:
        w.writerow([
            _safe_csv_cell(r["rel_dir"]),
            _safe_csv_cell(r["name"]),
            r["size"],
            r["sha1"],
            r["state"],
            _safe_csv_cell(r["reason"]),
            r["gd_id"],
            r["fid"],
            r["pickcode"],
        ])
    return buf.getvalue()


__all__ = [
    "ACTIVE_JOB_STATES",
    "TERMINAL_JOB_STATES",
    "parse_job_row",
    "rapid_job_create",
    "rapid_job_get",
    "rapid_job_list",
    "rapid_job_next_queued",
    "rapid_job_recover_crashed",
    "rapid_job_set_control",
    "rapid_job_recount",
    "rapid_job_retry_items",
    "rapid_job_delete",
    "rapid_job_items_page",
    "rapid_job_enrich_upload_breakdown",
    "rapid_job_active_transfers",
    "tasks_center_counts",
    "tasks_items_page",
    "rapid_job_export_csv",
]
