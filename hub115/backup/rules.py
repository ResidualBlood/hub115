# -*- coding: utf-8 -*-
"""
持久化备份计划规则 DAO（backup_rules）与阿里云 OSS 孤儿分片会话清理（rules.py）。
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any, Optional

from api115 import OssMultipartClient, create_client

from ..core.config import HubConfig
from ..core.cronexpr import CronError, parse_cron
from ..core.db import connect, transaction
from .endpoints import extract_rule_endpoints, normalize_endpoint, validate_endpoint_pair
from .filters import BackupFileFilter, normalize_filter_spec

LogFn = Callable[[str], None]
_MAX_JOBS_PER_RULE = 10
# P0-1 & P1-4: 规则占用态包含 paused（重启恢复/风控暂停均不可被重复触发或被历史清理误删）
_OCCUPIED_RULE_STATES: tuple[str, ...] = ("queued", "scanning", "running", "waiting_sync", "cancelling", "paused")
_TERMINAL_JOB_STATES: tuple[str, ...] = ("done", "cancelled", "failed")


def _parse_job(row: sqlite3.Row) -> dict[str, Any]:
    from ..rapid.dao import parse_job_row

    return parse_job_row(row)


class BackupRuleError(RuntimeError):
    status: int = 400

    def __init__(self, msg: str, *, status: int = 400):
        super().__init__(msg)
        self.status = int(status)


def compute_next_run(schedule_kind: str, cron_expr: str = "", interval_min: int = 60, *, now: Optional[int] = None) -> int:
    sk = str(schedule_kind or "manual").strip().lower()
    t = int(now if now is not None else time.time())
    if sk == "manual":
        return 0
    if sk == "interval":
        mins = max(5, min(10080, int(interval_min or 60)))
        return t + mins * 60
    if sk == "cron":
        ce = parse_cron(str(cron_expr or "").strip())
        nxt = ce.next_after(datetime.fromtimestamp(t))
        return int(nxt.timestamp()) if nxt is not None else 0
    raise BackupRuleError(f"不支持的调度模式: {sk!r}")


def _parse_rule_row(row: sqlite3.Row | Mapping[str, Any], active_job: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    d = dict(row)
    for k, out_k, default in (
        ("src_json", "src", []),
        ("filter_json", "filters", {}),
        ("last_result_json", "last_result", {}),
        ("options_json", "options", {}),
    ):
        raw = d.pop(k, None)
        if isinstance(raw, str):
            try:
                d[out_k] = json.loads(raw)
            except Exception:
                d[out_k] = default
        elif raw is None:
            d[out_k] = default
        else:
            d[out_k] = raw
    d["enabled"] = bool(d.get("enabled"))
    d["active_job"] = active_job
    src_ep, dst_ep = extract_rule_endpoints(d)
    d["src_endpoint"] = src_ep
    d["dst_endpoint"] = dst_ep
    try:
        flt = BackupFileFilter(d.get("filters") if isinstance(d.get("filters"), Mapping) else {})
        d["filters"] = flt.spec
        d["filter_tags"] = flt.summary_tags()
    except Exception:
        d["filter_tags"] = []
    return d


def backup_rule_list(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    try:
        rows = conn.execute("SELECT * FROM backup_rules ORDER BY id ASC").fetchall()
    except sqlite3.OperationalError:
        return []
    ph = ",".join("?" for _ in _OCCUPIED_RULE_STATES)
    active_by_rule: dict[int, dict[str, Any]] = {}
    try:
        jrows = conn.execute(
            f"SELECT * FROM rapid_jobs WHERE rule_id IS NOT NULL AND state IN ({ph}) ORDER BY id DESC",
            _OCCUPIED_RULE_STATES,
        ).fetchall()
        for jr in jrows:
            rid = int(jr["rule_id"])
            if rid not in active_by_rule:
                active_by_rule[rid] = _parse_job(jr)
    except sqlite3.OperationalError:
        pass
    return [_parse_rule_row(r, active_by_rule.get(int(r["id"]))) for r in rows]


def backup_rule_get(conn: sqlite3.Connection, rule_id: int) -> Optional[dict[str, Any]]:
    try:
        row = conn.execute("SELECT * FROM backup_rules WHERE id = ?", (int(rule_id),)).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None:
        return None
    ph = ",".join("?" for _ in _OCCUPIED_RULE_STATES)
    jr = conn.execute(
        f"SELECT * FROM rapid_jobs WHERE rule_id = ? AND state IN ({ph}) ORDER BY id DESC LIMIT 1",
        (int(rule_id), *_OCCUPIED_RULE_STATES),
    ).fetchone()
    return _parse_rule_row(row, _parse_job(jr) if jr is not None else None)


def _validate_rule_fields(payload: Mapping[str, Any], *, existing: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    name = str(payload.get("name") if "name" in payload else (existing["name"] if existing else "")).strip()
    if not name:
        raise BackupRuleError("备份计划名称不能为空")
    if len(name) > 80:
        raise BackupRuleError("备份计划名称不能超过 80 字符")

    ex_src_ep, ex_dst_ep = extract_rule_endpoints(existing) if existing else (None, None)

    # 1) 统一解析源端点（支持新版 src_endpoint 及旧版 drive_id + src + src_path 兼容）
    if isinstance(payload.get("src_endpoint"), Mapping):
        try:
            src_ep = normalize_endpoint(payload["src_endpoint"], role="src")
        except ValueError as exc:
            raise BackupRuleError(str(exc)) from exc
    elif ex_src_ep is not None and "drive_id" not in payload and "src" not in payload:
        src_ep = dict(ex_src_ep)
    else:
        drive_id_raw = payload.get("drive_id") if "drive_id" in payload else (existing["drive_id"] if existing else None)
        if not drive_id_raw:
            raise BackupRuleError("请选择源存储与源目录")
        src_in = payload.get("src") if "src" in payload else (existing["src"] if existing else [])
        first = src_in[0] if (isinstance(src_in, list) and src_in and isinstance(src_in[0], Mapping)) else {}
        try:
            src_ep = normalize_endpoint(
                {
                    "kind": "gdrive",
                    "drive_id": int(drive_id_raw),
                    "drive_name": str(payload.get("drive_name") if "drive_name" in payload else (existing["drive_name"] if existing else "")),
                    "id": str(first.get("id") or "root"),
                    "path": str(payload.get("src_path") if "src_path" in payload else (existing["src_path"] if existing else "")),
                },
                role="src",
            )
        except ValueError as exc:
            raise BackupRuleError(str(exc)) from exc

    # 2) 统一解析目标端点（支持新版 dst_endpoint 及旧版 dst_cid + dst_path 兼容）
    if isinstance(payload.get("dst_endpoint"), Mapping):
        try:
            dst_ep = normalize_endpoint(payload["dst_endpoint"], role="dst", default_kind="115")
        except ValueError as exc:
            raise BackupRuleError(str(exc)) from exc
    elif ex_dst_ep is not None and "dst_cid" not in payload and "dst_path" not in payload:
        dst_ep = dict(ex_dst_ep)
    else:
        dst_cid_v = str(payload.get("dst_cid") if "dst_cid" in payload else (existing["dst_cid"] if existing else "0")).strip() or "0"
        dst_path_v = str(payload.get("dst_path") if "dst_path" in payload else (existing["dst_path"] if existing else "/")).strip() or "/"
        try:
            dst_ep = normalize_endpoint({"kind": "115", "id": dst_cid_v, "path": dst_path_v}, role="dst", default_kind="115")
        except ValueError as exc:
            raise BackupRuleError(str(exc)) from exc

    try:
        validate_endpoint_pair(src_ep, dst_ep)
    except ValueError as exc:
        raise BackupRuleError(str(exc)) from exc

    # 兼容旧列填充（drive_id 允许 NULL 供非 GD 源使用）
    if src_ep["kind"] == "gdrive":
        drive_id: Optional[int] = int(src_ep["drive_id"])
    elif dst_ep["kind"] == "gdrive":
        drive_id = int(dst_ep["drive_id"])
    else:
        drive_id = None
    drive_name = str(src_ep.get("drive_name") or "")
    src_path = str(src_ep.get("path") or "/")
    src_clean = [
        {
            "id": str(src_ep["id"]),
            "name": (src_path.rstrip("/\\").split("/")[-1].split("\\")[-1] or src_ep["id"]),
            "is_dir": True,
            "kind": src_ep["kind"],
            "corpus": src_ep.get("corpus") or "",
            "shared_drive_id": src_ep.get("shared_drive_id") or "",
        }
    ]
    dst_cid = str(dst_ep["id"])
    dst_path = str(dst_ep.get("path") or "/")

    transfer_mode = str(
        payload.get("transfer_mode") if "transfer_mode" in payload else (existing["transfer_mode"] if existing else "rapid_then_upload")
    ).strip().lower()
    if dst_ep["kind"] != "115" or transfer_mode not in ("rapid_only", "rapid_then_upload"):
        transfer_mode = "rapid_then_upload"

    default_mode = str(existing["sync_mode"]) if existing else "copy"
    sync_mode = str(payload.get("sync_mode") or default_mode).strip().lower()
    if sync_mode not in ("copy", "sync"):
        sync_mode = default_mode
    if sync_mode == "sync":
        if dst_ep["kind"] == "115" and dst_cid == "0":
            raise BackupRuleError("安全拦截：镜像同步 (sync) 禁止指向 115 根目录，请选择具体的子目录")
        if dst_ep["kind"] == "gdrive" and dst_ep.get("id") == "root" and dst_ep.get("corpus") != "shared_drive":
            raise BackupRuleError("安全拦截：镜像同步 (sync) 禁止直接指向「我的云端硬盘」根目录，请选择具体子目录")
        dst_is_mount = dst_ep["kind"] in ("smb", "sftp") or (dst_ep["kind"] == "local" and int(dst_ep.get("mount_id") or 0) > 0)
        if dst_is_mount and not str(dst_ep.get("id") or "").strip("/"):
            raise BackupRuleError("安全拦截：镜像同步 (sync) 禁止直接指向挂载存储的根目录，请选择或新建一个具体子目录")

    conflict = str(
        payload.get("conflict") if "conflict" in payload else (existing["conflict"] if existing else "replace")
    ).strip().lower()
    if conflict not in ("replace", "skip", "rename"):
        conflict = "replace"

    dir_mode = str(
        payload.get("dir_mode") if "dir_mode" in payload else (existing["dir_mode"] if existing else "contents")
    ).strip().lower()
    if dir_mode not in ("contents", "keep_root", "flatten"):
        dir_mode = "contents"

    filters_raw = payload.get("filters") if isinstance(payload.get("filters"), Mapping) else (existing["filters"] if existing else {})
    try:
        filters_clean = normalize_filter_spec(filters_raw)
    except ValueError as exc:
        raise BackupRuleError(str(exc)) from exc

    schedule_kind = str(
        payload.get("schedule_kind") if "schedule_kind" in payload else (existing["schedule_kind"] if existing else "manual")
    ).strip().lower()
    if schedule_kind not in ("manual", "cron", "interval"):
        schedule_kind = "manual"
    cron_expr = str(payload.get("cron") if "cron" in payload else (existing["cron"] if existing else "")).strip()
    interval_min = max(5, min(10080, int(payload.get("interval_min") if "interval_min" in payload else (existing["interval_min"] if existing else 60))))
    if schedule_kind == "cron":
        try:
            cron_expr = parse_cron(cron_expr).expr
        except CronError as exc:
            raise BackupRuleError(f"Cron 表达式非法: {exc}") from exc

    enabled = bool(payload.get("enabled") if "enabled" in payload else (existing["enabled"] if existing else True))
    opts_in = payload.get("options") if isinstance(payload.get("options"), Mapping) else (existing["options"] if existing else {})
    options_clean = {
        "clean_empty_dirs": bool(opts_in.get("clean_empty_dirs", True)),
        "concurrency": max(1, min(10, int(opts_in.get("concurrency") or 4))),
        "skip_if_running": bool(opts_in.get("skip_if_running", True)),
        "src_endpoint": src_ep,
        "dst_endpoint": dst_ep,
    }
    next_run = compute_next_run(schedule_kind, cron_expr, interval_min) if enabled else 0

    return {
        "name": name,
        "enabled": 1 if enabled else 0,
        "drive_id": drive_id,
        "drive_name": drive_name,
        "src_json": json.dumps(src_clean, ensure_ascii=False),
        "src_path": src_path,
        "dst_cid": dst_cid,
        "dst_path": dst_path,
        "transfer_mode": transfer_mode,
        "sync_mode": sync_mode,
        "conflict": conflict,
        "dir_mode": dir_mode,
        "filter_json": json.dumps(filters_clean, ensure_ascii=False),
        "schedule_kind": schedule_kind,
        "cron": cron_expr,
        "interval_min": interval_min,
        "next_run_at": next_run,
        "options_json": json.dumps(options_clean, ensure_ascii=False),
    }


def _insert_rule_row(
    conn: sqlite3.Connection,
    payload: Mapping[str, Any],
    *,
    rule_id: Optional[int] = None,
    now: Optional[int] = None,
) -> int:
    """无自启事务的单行插入，供 backup_rule_create 与配置迁移单事务导入共用。"""
    f = _validate_rule_fields(payload)
    ts = int(now if now is not None else time.time())
    try:
        if rule_id is not None and int(rule_id) > 0:
            cur = conn.execute(
                "INSERT INTO backup_rules("
                "id, name, enabled, drive_id, drive_name, src_json, src_path, dst_cid, dst_path, "
                "transfer_mode, sync_mode, conflict, dir_mode, filter_json, schedule_kind, cron, "
                "interval_min, next_run_at, options_json, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    int(rule_id), f["name"], f["enabled"], f["drive_id"], f["drive_name"], f["src_json"], f["src_path"],
                    f["dst_cid"], f["dst_path"], f["transfer_mode"], f["sync_mode"], f["conflict"],
                    f["dir_mode"], f["filter_json"], f["schedule_kind"], f["cron"], f["interval_min"],
                    f["next_run_at"], f["options_json"], ts, ts,
                ),
            )
            return int(rule_id)
        cur = conn.execute(
            "INSERT INTO backup_rules("
            "name, enabled, drive_id, drive_name, src_json, src_path, dst_cid, dst_path, "
            "transfer_mode, sync_mode, conflict, dir_mode, filter_json, schedule_kind, cron, "
            "interval_min, next_run_at, options_json, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                f["name"], f["enabled"], f["drive_id"], f["drive_name"], f["src_json"], f["src_path"],
                f["dst_cid"], f["dst_path"], f["transfer_mode"], f["sync_mode"], f["conflict"],
                f["dir_mode"], f["filter_json"], f["schedule_kind"], f["cron"], f["interval_min"],
                f["next_run_at"], f["options_json"], ts, ts,
            ),
        )
        return int(cur.lastrowid)
    except sqlite3.IntegrityError as exc:
        raise BackupRuleError(f"备份计划名称 {f['name']!r} 已存在，请更换名称", status=409) from exc


def _update_rule_row(
    conn: sqlite3.Connection,
    rule_id: int,
    payload: Mapping[str, Any],
    *,
    existing: Optional[Mapping[str, Any]] = None,
    now: Optional[int] = None,
) -> None:
    """无自启事务的单行更新，供 backup_rule_update 与配置迁移单事务覆盖共用。"""
    ex = existing if existing is not None else backup_rule_get(conn, rule_id)
    if ex is None:
        raise BackupRuleError(f"未找到备份计划 #{rule_id}", status=404)
    f = _validate_rule_fields(payload, existing=ex)
    ts = int(now if now is not None else time.time())
    try:
        conn.execute(
            "UPDATE backup_rules SET "
            "name=?, enabled=?, drive_id=?, drive_name=?, src_json=?, src_path=?, dst_cid=?, dst_path=?, "
            "transfer_mode=?, sync_mode=?, conflict=?, dir_mode=?, filter_json=?, schedule_kind=?, cron=?, "
            "interval_min=?, next_run_at=?, options_json=?, updated_at=? WHERE id=?",
            (
                f["name"], f["enabled"], f["drive_id"], f["drive_name"], f["src_json"], f["src_path"],
                f["dst_cid"], f["dst_path"], f["transfer_mode"], f["sync_mode"], f["conflict"],
                f["dir_mode"], f["filter_json"], f["schedule_kind"], f["cron"], f["interval_min"],
                f["next_run_at"], f["options_json"], ts, int(rule_id),
            ),
        )
    except sqlite3.IntegrityError as exc:
        raise BackupRuleError(f"备份计划名称 {f['name']!r} 已被占用", status=409) from exc


def backup_rule_create(conn: sqlite3.Connection, payload: Mapping[str, Any]) -> dict[str, Any]:
    with transaction(conn):
        rid = _insert_rule_row(conn, payload)
    out = backup_rule_get(conn, rid)
    assert out is not None
    return out


def backup_rule_update(conn: sqlite3.Connection, rule_id: int, payload: Mapping[str, Any]) -> dict[str, Any]:
    existing = backup_rule_get(conn, rule_id)
    if existing is None:
        raise BackupRuleError(f"未找到备份计划 #{rule_id}", status=404)
    with transaction(conn):
        _update_rule_row(conn, rule_id, payload, existing=existing)
    out = backup_rule_get(conn, rule_id)
    assert out is not None
    return out


def backup_rule_toggle(conn: sqlite3.Connection, rule_id: int, enabled: bool) -> dict[str, Any]:
    existing = backup_rule_get(conn, rule_id)
    if existing is None:
        raise BackupRuleError(f"未找到备份计划 #{rule_id}", status=404)
    en_i = 1 if enabled else 0
    nxt = compute_next_run(existing["schedule_kind"], existing["cron"], existing["interval_min"]) if enabled else 0
    with transaction(conn):
        conn.execute(
            "UPDATE backup_rules SET enabled = ?, next_run_at = ?, updated_at = ? WHERE id = ?",
            (en_i, nxt, int(time.time()), int(rule_id)),
        )
    out = backup_rule_get(conn, rule_id)
    assert out is not None
    return out


def backup_rule_has_active_job(conn: sqlite3.Connection, rule_id: int) -> Optional[int]:
    ph = ",".join("?" for _ in _OCCUPIED_RULE_STATES)
    row = conn.execute(
        f"SELECT id FROM rapid_jobs WHERE rule_id = ? AND state IN ({ph}) ORDER BY id DESC LIMIT 1",
        (int(rule_id), *_OCCUPIED_RULE_STATES),
    ).fetchone()
    return int(row["id"]) if row is not None else None


def backup_rule_delete(conn: sqlite3.Connection, rule_id: int) -> bool:
    rid = int(rule_id)
    act = backup_rule_has_active_job(conn, rid)
    if act is not None:
        raise BackupRuleError(f"该备份计划有正在运行/等待配额的任务 (#{act})，请先终止后再移除", status=409)
    with transaction(conn):
        cur = conn.execute("DELETE FROM backup_rules WHERE id = ?", (rid,))
        return (cur.rowcount or 0) > 0


def backup_rule_mark_triggered(conn: sqlite3.Connection, rule_id: int, job_id: int, next_run_at: int) -> None:
    now = int(time.time())
    with transaction(conn):
        conn.execute(
            "UPDATE backup_rules SET last_job_id = ?, last_run_at = ?, next_run_at = ?, updated_at = ? WHERE id = ?",
            (int(job_id), now, int(next_run_at), now, int(rule_id)),
        )


def backup_rule_record_result(conn: sqlite3.Connection, rule_id: int, job: Mapping[str, Any]) -> None:
    """任务结束或进入配额等待时回写规则摘要，并清理超出最近 10 次的历史已完成任务。"""
    rid = int(rule_id)
    st_ts = int(job.get("started_at") or job.get("created_at") or 0)
    fi_ts = int(job.get("finished_at") or 0)
    summary = {
        "job_id": int(job.get("id") or 0),
        "state": str(job.get("state") or ""),
        "wait_reason": str(job.get("wait_reason") or ""),
        "cooldown_until": int(job.get("cooldown_until") or 0),
        "started_at": st_ts,
        "finished_at": fi_ts,
        "duration_sec": max(0, fi_ts - st_ts) if (st_ts > 0 and fi_ts >= st_ts) else 0,
        "n_total": int(job.get("n_total") or 0),
        "n_ok": int(job.get("n_ok") or 0),
        "n_uploaded": int(job.get("n_uploaded") or 0),
        "n_exists": int(job.get("n_exists") or 0),
        "n_miss": int(job.get("n_miss") or 0),
        "n_deferred": int(job.get("n_deferred") or 0),
        "n_failed": int(job.get("n_failed") or 0),
        "n_uncertain": conn.execute(
            "SELECT COUNT(*) FROM rapid_job_items WHERE job_id = ? AND state = 'uncertain'", (int(job.get("id") or 0),)
        ).fetchone()[0],
        "bytes_ok": int(job.get("bytes_ok") or 0),
        "bytes_uploaded": int(job.get("bytes_uploaded") or 0),
        "sync_stats": dict(job.get("sync_stats") or {}),
        "error": str(job.get("error") or ""),
        "updated_at": int(time.time()),
    }
    ph_term = ",".join("?" for _ in _TERMINAL_JOB_STATES)
    with transaction(conn):
        conn.execute(
            "UPDATE backup_rules SET last_job_id = ?, last_result_json = ?, updated_at = ? WHERE id = ?",
            (summary["job_id"], json.dumps(summary, ensure_ascii=False), int(time.time()), rid),
        )
        # P1-4 & P1-7: 仅清理终态 (done/cancelled/failed) 且已无未关闭 OSS 会话的历史任务，绝不级联破坏 paused 或孤儿会话
        conn.execute(
            f"DELETE FROM rapid_jobs WHERE rule_id = ? AND state IN ({ph_term}) "
            f"AND NOT EXISTS ("
            f"  SELECT 1 FROM upload_sessions u WHERE u.job_id = rapid_jobs.id AND u.state IN ('active','completing','orphan')"
            f") AND id NOT IN ("
            f"  SELECT id FROM rapid_jobs WHERE rule_id = ? ORDER BY id DESC LIMIT ?"
            f")",
            (rid, *_TERMINAL_JOB_STATES, rid, _MAX_JOBS_PER_RULE),
        )


def count_open_upload_sessions(conn: sqlite3.Connection, job_id: int) -> int:
    """统计该任务尚未成功清理的 OSS 分片会话数（active/completing/orphan）。"""
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM upload_sessions WHERE job_id = ? AND state IN ('active','completing','orphan')",
            (int(job_id),),
        ).fetchone()
        return int(row[0] or 0) if row else 0
    except sqlite3.OperationalError:
        return 0


def abort_job_upload_sessions(cfg: HubConfig, job_id: int, *, logger: Optional[LogFn] = None) -> int:
    """在删除/终止任务前中止该任务所有未关闭 OSS 分片会话，防 OSS 产生长期残留碎片。"""
    if not cfg.db_path.is_file():
        return 0
    conn = connect(cfg.db_path, readonly=False)
    try:
        rows = conn.execute(
            "SELECT id, bucket, object, upload_id FROM upload_sessions "
            "WHERE job_id = ? AND state IN ('active','completing','orphan')",
            (int(job_id),),
        ).fetchall()
        if not rows:
            return 0
        aborted = 0
        remote_rows = [r for r in rows if str(r["upload_id"] or "").strip()]
        empty_ids = [int(r["id"]) for r in rows if not str(r["upload_id"] or "").strip()]
        if empty_ids:
            now_e = int(time.time())
            with transaction(conn):
                for sid in empty_ids:
                    conn.execute("UPDATE upload_sessions SET state = 'aborted', updated_at = ? WHERE id = ?", (now_e, sid))
            aborted += len(empty_ids)
        if not remote_rows:
            return aborted
        api, gate = create_client(
            cookie_path=cfg.account.cookie_path,
            auth_cookie_path=cfg.account.auth_cookie_path,
            open_token_path=cfg.account.open_token_path,
            open_app_id=cfg.account.open_app_id,
            cookie_only=cfg.account.cookie_only,
            rate=cfg.account.rate,
            retries=1,
            timeout=15.0,
            logger=logger,
        )
        oss = OssMultipartClient(lambda force: api.get_upload_token(force_refresh=force), timeout=30.0)
        try:
            for r in remote_rows:
                sid = int(r["id"])
                uid_oss = str(r["upload_id"] or "").strip()
                ok = oss.abort(str(r["bucket"]), str(r["object"]), uid_oss)
                with transaction(conn):
                    conn.execute(
                        "UPDATE upload_sessions SET state = ?, updated_at = ? WHERE id = ?",
                        ("aborted" if ok else "orphan", int(time.time()), sid),
                    )
                if ok:
                    aborted += 1
        finally:
            oss.close()
            gate.close()
        return aborted
    finally:
        conn.close()


def gc_orphan_upload_sessions(cfg: HubConfig, *, max_age_hours: int = 48, logger: Optional[LogFn] = None) -> int:
    """
    回收已终止/失败/完成任务或非活跃超期的残留 OSS 分片会话（P1-7 & P1-8）：
      - 绝不误杀处于 running / scanning / waiting_sync / queued(等配额) / paused 任务的合法断点会话；
      - 强制最小超期阈值 >= 24 小时，并跳过空 upload_id。
    """
    if not cfg.db_path.is_file():
        return 0
    eff_hours = max(24, int(max_age_hours or 48))
    cutoff = int(time.time()) - eff_hours * 3600
    conn = connect(cfg.db_path, readonly=False)
    try:
        rows = conn.execute(
            "SELECT u.id, u.bucket, u.object, u.upload_id "
            "FROM upload_sessions u LEFT JOIN rapid_jobs j ON j.id = u.job_id "
            "WHERE u.state IN ('active','completing','orphan') AND ("
            "  j.id IS NULL OR j.state IN ('cancelled','failed','done') "
            "  OR (u.updated_at < ? AND j.state NOT IN ('running','scanning','waiting_sync','queued','paused'))"
            ")",
            (cutoff,),
        ).fetchall()
        if not rows:
            return 0
        cleaned = 0
        remote_rows = [r for r in rows if str(r["upload_id"] or "").strip()]
        empty_ids = [int(r["id"]) for r in rows if not str(r["upload_id"] or "").strip()]
        if empty_ids:
            now_e = int(time.time())
            with transaction(conn):
                for sid in empty_ids:
                    conn.execute("UPDATE upload_sessions SET state = 'aborted', updated_at = ? WHERE id = ?", (now_e, sid))
            cleaned += len(empty_ids)
        if not remote_rows:
            return cleaned
        api, gate = create_client(
            cookie_path=cfg.account.cookie_path,
            auth_cookie_path=cfg.account.auth_cookie_path,
            open_token_path=cfg.account.open_token_path,
            open_app_id=cfg.account.open_app_id,
            cookie_only=cfg.account.cookie_only,
            rate=cfg.account.rate,
            retries=1,
            timeout=15.0,
            logger=logger,
        )
        oss = OssMultipartClient(lambda force: api.get_upload_token(force_refresh=force), timeout=30.0)
        try:
            for r in remote_rows:
                sid = int(r["id"])
                uid_oss = str(r["upload_id"] or "").strip()
                ok = oss.abort(str(r["bucket"]), str(r["object"]), uid_oss)
                with transaction(conn):
                    conn.execute(
                        "UPDATE upload_sessions SET state = ?, updated_at = ? WHERE id = ?",
                        ("aborted" if ok else "orphan", int(time.time()), sid),
                    )
                if ok:
                    cleaned += 1
        finally:
            oss.close()
            gate.close()
        return cleaned
    finally:
        conn.close()


__all__ = [
    "BackupRuleError",
    "compute_next_run",
    "backup_rule_list",
    "backup_rule_get",
    "backup_rule_create",
    "backup_rule_update",
    "backup_rule_toggle",
    "backup_rule_delete",
    "backup_rule_has_active_job",
    "backup_rule_mark_triggered",
    "backup_rule_record_result",
    "count_open_upload_sessions",
    "abort_job_upload_sessions",
    "gc_orphan_upload_sessions",
]
