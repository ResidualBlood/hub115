# -*- coding: utf-8 -*-
"""
115 媒体智能整理 HTTP 接口层（/api/tidy/*，由 web/server.py 路由转发）。

所有 GET 需管理员会话；所有 POST/DELETE 需管理员会话 + X-Hub115 请求头（由 server.py 统一把关）。
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from ..core.db import connect, fs_ops_get, transaction
from .dao import (
    tidy_job_active,
    tidy_job_create,
    tidy_job_delete,
    tidy_job_get,
    tidy_job_has_active,
    tidy_job_list,
    tidy_job_request_cancel,
    tidy_preview_has_successful_apply,
)
from .engine.online_api import TMDBClient
from .engine.textnorm import ZH_BACKEND
from .guards import TidyError, inspect_tidy_scope, validate_tidy_cid
from .importer import validate_import_url
from .merge_router import (
    SERIES_CAT_SET,
    SKIP_DIR_NAMES,
    extract_tmdb_id,
    inspect_merge_scope,
    resolve_effective_merge_config,
)
from .metadb import (
    check_fts5_trigram,
    create_blank_metadb,
    delete_managed_version,
    invalidate_metadb_status_cache,
    list_metadb_candidates,
    metadb_status,
    validate_external_metadb_path,
    verify_sqlite_file,
)
from .net import mask_url_secrets, proxy_safe_info
from .settings import (
    get_job_dir,
    get_tidy_paths,
    is_safe_managed_filename,
    load_overrides_rules,
    resolve_active_metadb_path,
    save_overrides_rules,
)
from .tree_cache import stage_memory_tree_cache, write_staged_tree_cache

# 计划 JSON 内存解析缓存（按 (path, mtime_ns) 缓存最多 4 份，避免分页浏览大计划反复解析）
_PLAN_CACHE_LOCK = threading.Lock()
_PLAN_CACHE: OrderedDict[tuple[str, int], dict[str, Any]] = OrderedDict()
_PLAN_CACHE_MAX = 4


def _load_plan_cached(plan_path: Path) -> dict[str, Any]:
    if not plan_path.is_file():
        raise TidyError("未找到预览计划文件", status=404)
    st = plan_path.stat()
    key = (str(plan_path), int(st.st_mtime_ns))
    with _PLAN_CACHE_LOCK:
        hit = _PLAN_CACHE.get(key)
        if hit is not None:
            _PLAN_CACHE.move_to_end(key)
            return hit
    data = json.loads(plan_path.read_text(encoding="utf-8"))
    with _PLAN_CACHE_LOCK:
        _PLAN_CACHE[key] = data
        while len(_PLAN_CACHE) > _PLAN_CACHE_MAX:
            _PLAN_CACHE.popitem(last=False)
    return data


def _rel_display(path_s: str, root_s: str) -> str:
    if not path_s:
        return ""
    try:
        rel = os.path.relpath(os.path.abspath(path_s), os.path.abspath(root_s))
        if rel not in (".", "") and not rel.startswith(".."):
            return rel.replace("\\", "/")
    except Exception:
        pass
    return os.path.basename(path_s)


def _plan_age_hours(iso_str: str) -> float:
    if not iso_str:
        return 0.0
    try:
        dt = datetime.strptime(iso_str[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0)
    except ValueError:
        return 0.0


def _ensure_no_active_job(app: Any, *, msg: str = "当前已有媒体整理或离线库导入作业在运行，请稍候") -> None:
    conn = connect(app.cfg.db_path, readonly=True)
    try:
        if tidy_job_has_active(conn):
            raise TidyError(msg, status=409, extra={"code": "metadb_busy"})
    finally:
        conn.close()


def _master_uid(app: Any) -> str:
    st = app.master_status(live=False)
    return str(st.get("user_id") or "").strip() if isinstance(st, dict) else ""


def _ensure_master_ready(app: Any) -> str:
    st = app.master_status(live=False)
    if not isinstance(st, dict) or not st.get("configured"):
        raise TidyError("115 主账号尚未登录，请先在「账号与缓存」扫码或粘贴 Cookie 登录", status=424, extra={"need": "master_login"})
    return str(st.get("user_id") or "").strip()


# ============================================================ GET handlers

def handle_status(app: Any) -> dict[str, Any]:
    cfg = app.cfg
    td = cfg.tidy
    ok_fts, sq_ver = check_fts5_trigram()
    mdb = metadb_status(cfg)
    tmdb_ready = bool(td.tmdb_api_key and td.tmdb_api_key != "YOUR_TMDB_API_KEY_OR_V4_BEARER_TOKEN")
    douban_ready = bool(td.use_douban)
    master_st = app.master_status(live=False)
    master_ready = bool(isinstance(master_st, dict) and master_st.get("configured"))

    conn = connect(cfg.db_path, readonly=True)
    try:
        active_job = tidy_job_active(conn)
    finally:
        conn.close()

    paths = get_tidy_paths(cfg, ensure=False)
    ov_cnt = len(load_overrides_rules(cfg)) if paths.overrides_path.is_file() else 0

    return {
        "ok": True,
        "enabled": bool(td.enabled),
        "ready": bool(mdb["ready"] or tmdb_ready),
        "tmdb_ready": tmdb_ready,
        "douban_ready": douban_ready,
        "douban_key_set": bool(td.douban_api_key),
        "proxy": proxy_safe_info(td.proxy),
        "zh_backend": ZH_BACKEND,
        "sqlite_version": sq_ver,
        "fts5_trigram": ok_fts,
        "metadb": mdb,
        "overrides_count": ov_cnt,
        "defaults": {
            "wash_versions": td.defaults.wash_versions,
            "strip_movie_chinese": td.defaults.strip_movie_chinese,
            "keep_subtitles": td.defaults.keep_subtitles,
            "clean_junk": td.defaults.clean_junk,
            "use_name_size_l0": td.defaults.use_name_size_l0,
            "movie_root_name": td.defaults.movie_root_name,
            "concert_root_name": td.defaults.concert_root_name,
            "series_root_name": td.defaults.series_root_name,
        },
        "plan_ttl_hours": td.plan_ttl_hours,
        "max_ops_per_job": td.max_ops_per_job,
        "master_ready": master_ready,
        "active_job": active_job,
    }


def handle_scope(app: Any, scan_cid: str) -> dict[str, Any]:
    cid = validate_tidy_cid(scan_cid, field="scan_cid")
    _ensure_master_ready(app)
    ancestors = app.drive.get_ancestors_pairs(cid)
    info = inspect_tidy_scope(app.cfg, cid, ancestors=ancestors)
    return {"ok": True, **info}


def handle_jobs_list(
    app: Any,
    *,
    kind: str = "",
    state: str = "",
    task_mode: str = "",
    offset: int = 0,
    limit: int = 50,
) -> dict[str, Any]:
    conn = connect(app.cfg.db_path, readonly=True)
    try:
        items, total = tidy_job_list(conn, kind=kind, state=state, task_mode=task_mode, offset=offset, limit=limit)
    finally:
        conn.close()
    return {"ok": True, "items": items, "total": total}


def handle_job_detail(app: Any, job_id: int) -> dict[str, Any]:
    cfg = app.cfg
    conn = connect(cfg.db_path, readonly=True)
    linkage_info: Optional[dict[str, Any]] = None
    try:
        job = tidy_job_get(conn, int(job_id), include_summary=True)
        if job is None:
            raise TidyError("未找到对应的媒体整理作业", status=404)
        already_applied = tidy_preview_has_successful_apply(conn, int(job_id)) if job["kind"] == "preview" else False
        has_active = tidy_job_has_active(conn)
        fs_op_id = (job.get("summary") or {}).get("fs_ops_id")
        if fs_op_id:
            f_row = fs_ops_get(conn, int(fs_op_id))
            if f_row is not None:
                linkage_info = {
                    "fs_ops_id": int(f_row["id"]),
                    "local_state": str(f_row.get("local_state") or ""),
                    "local_detail": f_row.get("local_detail") or {},
                    "mappings": [x for x in str(f_row.get("mappings") or "").split(",") if x],
                    "applied_at": f_row.get("applied_at"),
                }
    finally:
        conn.close()

    job_dir = get_job_dir(cfg, int(job_id), ensure=False)
    is_merge = str((job.get("options") or {}).get("task_mode") or "") == "merge"
    plan_exists = (job_dir / ("plan_merge.json" if is_merge else "plan_115.json")).is_file()
    ops_exists = any(job_dir.glob("ops_115_*.jsonl"))
    report_exists = any(job_dir.glob("merge_115_*.txt")) if is_merge else any(job_dir.glob("tidy_115_*.txt"))

    can_apply = False
    can_undo_cloud = False
    can_undo_wb = False
    can_resume = False
    disabled_reasons: dict[str, str] = {}

    if job["kind"] == "preview":
        age_h = _plan_age_hours(str(job.get("finished_at") or job.get("created_at") or ""))
        total_ops = int((job.get("summary") or {}).get("total_ops") or 0)
        if job["state"] != "done":
            disabled_reasons["apply"] = "预览尚未完成"
        elif not plan_exists:
            disabled_reasons["apply"] = "计划文件已不存在"
        elif already_applied:
            disabled_reasons["apply"] = "该预览计划已执行过，如需再次整理请重新预览"
        elif age_h > float(cfg.tidy.plan_ttl_hours):
            disabled_reasons["apply"] = f"计划已超过 {cfg.tidy.plan_ttl_hours} 小时有效期，请重新预览"
        elif total_ops <= 0:
            disabled_reasons["apply"] = "本次预览无需要变更的文件"
        elif has_active:
            disabled_reasons["apply"] = "当前有其他整理作业进行中"
        else:
            can_apply = True

    if job["kind"] == "apply":
        if job["state"] == "interrupted" and ops_exists and not has_active:
            can_resume = True
        if job["state"] in ("done", "partial", "interrupted") and ops_exists:
            if job.get("undo_state") == "cloud_undone":
                disabled_reasons["undo_cloud"] = "已完成云端回滚"
            elif has_active:
                disabled_reasons["undo_cloud"] = "当前有其他整理作业进行中"
            else:
                can_undo_cloud = True
        else:
            disabled_reasons["undo_cloud"] = "无可用操作日志"

        summ = job.get("summary") or {}
        wb_cnt = int(summ.get("writebacks") or 0) + int(summ.get("sink_sha1") or 0) + int(summ.get("sink_live_aliases") or 0)
        if wb_cnt > 0 and job.get("run_id"):
            mdb = metadb_status(cfg)
            if job.get("wb_state") == "wb_undone":
                disabled_reasons["undo_wb"] = "已撤销本轮离线库沉淀"
            elif not mdb["ready"] or not mdb["writable"]:
                disabled_reasons["undo_wb"] = "当前离线库不可写或未启用"
            elif job.get("metadb_fp") and mdb.get("fingerprint") and job["metadb_fp"] != mdb["fingerprint"]:
                disabled_reasons["undo_wb"] = "当前生效离线库已切换（指纹与写入时不一致）"
            elif has_active:
                disabled_reasons["undo_wb"] = "当前有其他整理作业进行中"
            else:
                can_undo_wb = True
        else:
            disabled_reasons["undo_wb"] = "本轮未写入离线库沉淀"

    return {
        "ok": True,
        "job": job,
        "task_mode": "merge" if is_merge else "tidy",
        "linkage": linkage_info,
        "has_plan": plan_exists,
        "has_ops": ops_exists,
        "has_report": report_exists,
        "can_apply": can_apply,
        "can_resume": can_resume,
        "can_undo_cloud": can_undo_cloud,
        "can_undo_wb": can_undo_wb,
        "disabled_reasons": disabled_reasons,
    }


def handle_job_units(
    app: Any,
    job_id: int,
    *,
    cat: str = "all",
    q: str = "",
    offset: int = 0,
    limit: int = 80,
) -> dict[str, Any]:
    job_dir = get_job_dir(app.cfg, int(job_id), ensure=False)
    plan = _load_plan_cached(job_dir / "plan_115.json")
    scan_root = str(plan.get("scan_root") or "")
    dest_root = str(plan.get("dest_root") or scan_root)
    cat_f = str(cat or "all").strip().lower()
    q_low = str(q or "").strip().lower()

    matched: list[dict[str, Any]] = []
    for idx, uo in enumerate(plan.get("units") or []):
        ui = dict(uo.get("ui") or {})
        u_cat = str(ui.get("category") or "").lower()
        ops = uo.get("ops") or []
        has_wash = any(bool(o.get("is_wash")) for o in ops)

        if cat_f and cat_f != "all":
            if cat_f == "wash":
                if not has_wash:
                    continue
            elif cat_f == "tv":
                if not u_cat.startswith("tv:"):
                    continue
            elif cat_f.startswith("tv:"):
                if u_cat != cat_f:
                    continue
            else:
                if u_cat != cat_f:
                    continue

        label = str(uo.get("label") or "")
        folder_name = str(ui.get("folder_name") or "")
        title = str(ui.get("title") or "")
        if q_low:
            hay = f"{label} {folder_name} {title}".lower()
            if q_low not in hay:
                # 也检索 op 文件名
                if not any(q_low in (str(o.get("orig_name") or "") + " " + str(o.get("dst") or "")).lower() for o in ops):
                    continue

        view_ops = []
        for o in ops:
            view_ops.append({
                "act": o.get("act"),
                "src_rel": _rel_display(str(o.get("src") or ""), scan_root),
                "dst_rel": _rel_display(str(o.get("dst") or ""), dest_root) if o.get("dst") else "",
                "size": int(o.get("size") or 0),
                "is_video": bool(o.get("is_video")),
                "is_wash": bool(o.get("is_wash")),
                "wash_winner_name": str(o.get("wash_winner_name") or ""),
                "reason": str(o.get("reason") or ""),
            })
        matched.append({
            "idx": idx,
            "label": label,
            "tmdb_id": uo.get("tmdb_id"),
            "source_layer": str(uo.get("source_layer") or ""),
            "ui": ui,
            "has_wash": has_wash,
            "op_count": len(view_ops),
            "ops": view_ops,
        })

    total = len(matched)
    off = max(0, int(offset or 0))
    lim = max(1, min(200, int(limit or 80)))
    return {
        "ok": True,
        "total": total,
        "offset": off,
        "limit": lim,
        "items": matched[off : off + lim],
    }


def handle_job_log(app: Any, job_id: int, *, offset: int = 0) -> dict[str, Any]:
    job_dir = get_job_dir(app.cfg, int(job_id), ensure=False)
    log_path = job_dir / "job.log"
    conn = connect(app.cfg.db_path, readonly=True)
    try:
        job = tidy_job_get(conn, int(job_id), include_summary=False)
    finally:
        conn.close()
    if job is None:
        raise TidyError("未找到对应作业", status=404)
    is_active = job["state"] in ("queued", "running", "cancelling")
    if not log_path.is_file():
        return {"ok": True, "text": "", "next": 0, "eof": (not is_active), "state": job["state"], "phase": job["phase"]}
    size = log_path.stat().st_size
    off = max(0, min(int(offset or 0), size))
    max_chunk = 65536
    with open(log_path, "rb") as fp:
        fp.seek(off)
        raw = fp.read(max_chunk)
    nxt = off + len(raw)
    txt = mask_url_secrets(raw.decode("utf-8", errors="replace"))
    return {
        "ok": True,
        "text": txt,
        "next": nxt,
        "size": size,
        "eof": (not is_active) and (nxt >= size),
        "state": job["state"],
        "phase": job["phase"],
    }


def handle_job_report_bytes(app: Any, job_id: int) -> tuple[bytes, str]:
    job_dir = get_job_dir(app.cfg, int(job_id), ensure=False)
    cands = sorted(
        list(job_dir.glob("merge_115_*.txt")) + list(job_dir.glob("tidy_115_*.txt")),
        key=lambda x: x.stat().st_mtime,
        reverse=True,
    )
    if not cands:
        log_p = job_dir / "job.log"
        if not log_p.is_file():
            raise TidyError("未找到该作业的整理报告", status=404)
        txt = mask_url_secrets(log_p.read_text(encoding="utf-8", errors="replace"))
        return txt.encode("utf-8"), f"tidy_job_{job_id}.log"
    txt = mask_url_secrets(cands[0].read_text(encoding="utf-8", errors="replace"))
    return txt.encode("utf-8"), cands[0].name


def handle_metadb_candidates(app: Any) -> dict[str, Any]:
    return {"ok": True, **list_metadb_candidates(app.cfg)}


def handle_overrides_get(app: Any) -> dict[str, Any]:
    rules = load_overrides_rules(app.cfg)
    return {"ok": True, "rules": rules, "count": len(rules)}


# ============================================================ POST / DELETE handlers

def handle_preview(app: Any, body: dict[str, Any]) -> dict[str, Any]:
    cfg = app.cfg
    if not cfg.tidy.enabled:
        raise TidyError("媒体整理功能已在配置中停用", status=403)
    uid = _ensure_master_ready(app)
    _ensure_no_active_job(app, msg="当前已有媒体整理作业正在执行，请等待完成后再发起")

    scan_cid = validate_tidy_cid(body.get("scan_cid"), field="scan_cid")
    mdb = metadb_status(cfg)
    tmdb_ok = bool(cfg.tidy.tmdb_api_key and cfg.tidy.tmdb_api_key != "YOUR_TMDB_API_KEY_OR_V4_BEARER_TOKEN")
    if not mdb["ready"] and not tmdb_ok:
        raise TidyError(
            "尚未配置 TMDB API Key，且未启用离线元数据库；请先在「系统设置 -> 媒体整理」配置 TMDB Key 或新建/导入离线库",
            status=422,
            extra={"need": "tmdb_key"},
        )

    ancestors = app.drive.get_ancestors_pairs(scan_cid)
    scope_info = inspect_tidy_scope(cfg, scan_cid, ancestors=ancestors)
    if scope_info["blockers"]:
        raise TidyError("; ".join(scope_info["blockers"]), status=403)

    raw_opts = body.get("options") if isinstance(body.get("options"), dict) else {}
    only_v = str(raw_opts.get("only") or "auto").strip().lower()
    if only_v not in ("auto", "movie", "tv"):
        only_v = "auto"
    excl_raw = raw_opts.get("exclude") or []
    if isinstance(excl_raw, str):
        excl_list = [ln.strip() for ln in excl_raw.splitlines() if ln.strip()]
    elif isinstance(excl_raw, list):
        excl_list = [str(x).strip() for x in excl_raw if str(x).strip()]
    else:
        excl_list = []

    clean_opts = {
        "only": only_v,
        "wash": bool(raw_opts.get("wash", cfg.tidy.defaults.wash_versions)),
        "keep_cn": bool(raw_opts.get("keep_cn", not cfg.tidy.defaults.strip_movie_chinese)),
        "clean_junk": bool(raw_opts.get("clean_junk", cfg.tidy.defaults.clean_junk)),
        "match_name_size": bool(raw_opts.get("match_name_size", cfg.tidy.defaults.use_name_size_l0)),
        "read_nfo": bool(raw_opts.get("read_nfo", False)),
        "sink": bool(raw_opts.get("sink", cfg.tidy.metadb.writeback)),
        "exclude": excl_list[:50],
        "include_unmatched": bool(raw_opts.get("include_unmatched", False)),
        "ignore_neg_cache": bool(raw_opts.get("ignore_neg_cache", False)),
        "force_refresh": bool(raw_opts.get("force_refresh", False)),
        "scan_ancestors": [[str(c), str(n)] for c, n in ancestors],
    }

    # 若云盘面板已有覆盖 scan_cid 的未过期内存子树（含 15 分钟普通缓存与永久缓存），提前切片压缩（不持 DB 锁）
    staged_gz = (
        None
        if clean_opts["force_refresh"]
        else stage_memory_tree_cache(getattr(app, "drive", None), scan_cid, user_id=uid)
    )

    scan_path = scope_info["scan"]["path"]
    conn = connect(cfg.db_path, readonly=False)
    try:
        with transaction(conn):
            if tidy_job_has_active(conn):
                raise TidyError("当前已有媒体整理作业正在执行，请等待完成后再发起", status=409)
            jid = tidy_job_create(
                conn,
                kind="preview",
                uid=uid,
                scan_cid=scan_cid,
                scan_path=scan_path,
                out_cid=scan_cid,
                out_path=scan_path,
                options=clean_opts,
                metadb_fp=str(mdb.get("fingerprint") or ""),
            )
            if staged_gz:
                write_staged_tree_cache(get_job_dir(cfg, jid, ensure=True), staged_gz)
    finally:
        conn.close()
    app.tidy_runner.kick()
    return {"ok": True, "job_id": jid, "scope": scope_info}


def handle_apply(app: Any, body: dict[str, Any]) -> dict[str, Any]:
    cfg = app.cfg
    uid = _ensure_master_ready(app)
    _ensure_no_active_job(app)
    if app.tasks.busy:
        raise TidyError("当前正在执行 STRM 同步任务，请等待同步完成后再执行云端整理", status=409)

    try:
        preview_id = int(body.get("preview_job_id") or 0)
    except (TypeError, ValueError) as exc:
        raise TidyError("preview_job_id 非法", status=400) from exc
    if preview_id <= 0:
        raise TidyError("缺少 preview_job_id", status=400)

    conn = connect(cfg.db_path, readonly=True)
    try:
        pjob = tidy_job_get(conn, preview_id, include_summary=True)
        already = tidy_preview_has_successful_apply(conn, preview_id) if pjob else False
    finally:
        conn.close()

    if pjob is None or pjob["kind"] != "preview" or pjob["state"] != "done":
        raise TidyError("预览作业不存在或尚未完成", status=412)
    if already:
        raise TidyError("该预览计划已执行过，为避免漂移请重新生成预览计划", status=412)

    age_h = _plan_age_hours(str(pjob.get("finished_at") or pjob.get("created_at") or ""))
    if age_h > float(cfg.tidy.plan_ttl_hours):
        raise TidyError(f"预览计划已超过 {cfg.tidy.plan_ttl_hours} 小时有效期，请重新预览", status=412)

    if pjob.get("uid") and uid and str(pjob["uid"]) != uid:
        raise TidyError("当前登录的 115 主账号与预览计划所属账号不一致，已拒绝执行", status=412)

    req_sha = str(body.get("plan_sha256") or "").strip()
    if pjob.get("plan_sha256") and req_sha and req_sha != pjob["plan_sha256"]:
        raise TidyError("计划校验和不一致，请刷新预览结果后重试", status=412)

    summ = pjob.get("summary") or {}
    wash_cnt = int(summ.get("wash_del_ops") or summ.get("wash_count") or 0)
    junk_cnt = int(summ.get("junk_del_ops") or 0)
    total_del = wash_cnt + junk_cnt
    if total_del > 0 and not bool(body.get("wash_reviewed")):
        raise TidyError(
            f"本次计划包含 {total_del} 项删除操作（洗版 {wash_cnt} / 杂项 {junk_cnt}，将移入 115 回收站，云端回滚无法恢复），请先勾选确认已核对删除明细",
            status=428,
            extra={"need_wash_review": True, "wash_count": wash_cnt, "total_delete": total_del},
        )

    plan_path = get_job_dir(cfg, preview_id, ensure=False) / "plan_115.json"
    if not plan_path.is_file():
        raise TidyError("预览计划文件已丢失，请重新预览", status=412)

    p_opts = dict(pjob.get("options") or {})
    apply_opts = {
        "sink": bool(body.get("sink", p_opts.get("sink", cfg.tidy.metadb.writeback))),
    }
    conn = connect(cfg.db_path, readonly=False)
    try:
        with transaction(conn):
            if tidy_job_has_active(conn):
                raise TidyError("当前已有媒体整理或离线库导入作业在运行，请稍候", status=409)
            if tidy_preview_has_successful_apply(conn, preview_id):
                raise TidyError("该预览计划已执行过，为避免漂移请重新生成预览计划", status=412)
            jid = tidy_job_create(
                conn,
                kind="apply",
                uid=uid,
                parent_id=preview_id,
                scan_cid=str(pjob["scan_cid"]),
                scan_path=str(pjob["scan_path"]),
                out_cid=str(pjob["scan_cid"]),
                out_path=str(pjob["scan_path"]),
                options=apply_opts,
                plan_sha256=str(pjob.get("plan_sha256") or ""),
                metadb_fp=str(pjob.get("metadb_fp") or ""),
            )
    finally:
        conn.close()
    app.tidy_runner.kick()
    return {"ok": True, "job_id": jid}


def handle_cancel(app: Any, job_id: int) -> dict[str, Any]:
    conn = connect(app.cfg.db_path, readonly=False)
    try:
        with transaction(conn):
            st = tidy_job_request_cancel(conn, int(job_id))
    finally:
        conn.close()
    if st is None:
        raise TidyError("未找到对应作业", status=404)
    if st not in ("cancelled", "cancelling"):
        raise TidyError(f"当前作业状态为 {st}，无法取消", status=409)
    return {"ok": True, "state": st}


def handle_resume(app: Any, job_id: int) -> dict[str, Any]:
    uid = _ensure_master_ready(app)
    _ensure_no_active_job(app)
    if app.tasks.busy:
        raise TidyError("当前正在执行 STRM 同步任务，请稍后续跑", status=409)
    conn = connect(app.cfg.db_path, readonly=True)
    try:
        old = tidy_job_get(conn, int(job_id), include_summary=False)
    finally:
        conn.close()
    if old is None or old["kind"] != "apply" or old["state"] != "interrupted":
        raise TidyError("仅允许对中断 (interrupted) 状态的执行作业发起断点续跑", status=412)
    if not old.get("parent_id"):
        raise TidyError("缺少关联预览计划，无法续跑", status=412)

    opts = dict(old.get("options") or {})
    opts["resume_from_job_id"] = int(job_id)
    conn = connect(app.cfg.db_path, readonly=False)
    try:
        with transaction(conn):
            if tidy_job_has_active(conn):
                raise TidyError("当前已有媒体整理或合并作业在运行，请稍候", status=409)
            jid = tidy_job_create(
                conn,
                kind="apply",
                uid=uid,
                parent_id=int(old["parent_id"]),
                scan_cid=str(old["scan_cid"]),
                scan_path=str(old["scan_path"]),
                out_cid=str(old.get("out_cid") or old["scan_cid"]),
                out_path=str(old.get("out_path") or old["scan_path"]),
                options=opts,
                plan_sha256=str(old.get("plan_sha256") or ""),
                metadb_fp=str(old.get("metadb_fp") or ""),
            )
    finally:
        conn.close()
    app.tidy_runner.kick()
    return {"ok": True, "job_id": jid}


def handle_undo_cloud(app: Any, job_id: int, body: dict[str, Any]) -> dict[str, Any]:
    uid = _ensure_master_ready(app)
    _ensure_no_active_job(app)
    if app.tasks.busy:
        raise TidyError("当前正在执行 STRM 同步任务，请稍后再回滚", status=409)
    if str(body.get("confirm_text") or "").strip() != "回滚":
        raise TidyError("请输入确认词「回滚」以确认执行云端逆向恢复", status=400)

    conn = connect(app.cfg.db_path, readonly=True)
    try:
        old = tidy_job_get(conn, int(job_id), include_summary=False)
    finally:
        conn.close()
    if old is None or old["kind"] != "apply":
        raise TidyError("未找到对应的整理执行作业", status=404)
    if old.get("undo_state") == "cloud_undone":
        raise TidyError("该次执行已完成过云端回滚", status=412)

    old_tm = str((old.get("options") or {}).get("task_mode") or "")
    u_opts = {"task_mode": old_tm} if old_tm == "merge" else {}
    conn = connect(app.cfg.db_path, readonly=False)
    try:
        with transaction(conn):
            if tidy_job_has_active(conn):
                raise TidyError("当前已有媒体整理或合并作业在运行，请稍候", status=409)
            jid = tidy_job_create(
                conn,
                kind="undo_cloud",
                uid=uid,
                parent_id=int(job_id),
                scan_cid=str(old["scan_cid"]),
                scan_path=str(old["scan_path"]),
                out_cid=str(old.get("out_cid") or old["scan_cid"]),
                out_path=str(old.get("out_path") or old["scan_path"]),
                options=u_opts,
            )
    finally:
        conn.close()
    app.tidy_runner.kick()
    return {"ok": True, "job_id": jid}


def handle_undo_writeback(app: Any, job_id: int) -> dict[str, Any]:
    _ensure_no_active_job(app)
    conn = connect(app.cfg.db_path, readonly=True)
    try:
        old = tidy_job_get(conn, int(job_id), include_summary=False)
    finally:
        conn.close()
    if old is None or old["kind"] != "apply" or not old.get("run_id"):
        raise TidyError("未找到对应的执行记录或无回写批次", status=412)
    if old.get("wb_state") == "wb_undone":
        raise TidyError("该次执行的离线库沉淀已撤销", status=412)

    conn = connect(app.cfg.db_path, readonly=False)
    try:
        with transaction(conn):
            if tidy_job_has_active(conn):
                raise TidyError("当前已有媒体整理或合并作业在运行，请稍候", status=409)
            jid = tidy_job_create(
                conn,
                kind="undo_writeback",
                uid=str(old.get("uid") or ""),
                parent_id=int(job_id),
                scan_cid=str(old["scan_cid"]),
                scan_path=str(old["scan_path"]),
            )
    finally:
        conn.close()
    app.tidy_runner.kick()
    return {"ok": True, "job_id": jid}


def handle_metadb_create(app: Any) -> dict[str, Any]:
    _ensure_no_active_job(app, msg="有整理或导入作业正在运行，暂不可初始化本机叠加层")
    fname, stats = create_blank_metadb(app.cfg)
    app.reload_config_with(lambda store: store.update_tidy_metadb({"mode": "managed", "managed_file": fname, "managed_fp_file": ""}))
    invalidate_metadb_status_cache()
    return {"ok": True, "file": fname or "ctmdb_local.sqlite", "switched": True, "stats": stats, "status": metadb_status(app.cfg, force=True)}


def handle_metadb_import(app: Any, body: dict[str, Any]) -> dict[str, Any]:
    _ensure_no_active_job(app, msg="有整理或导入作业正在运行，暂不可发起新的离线库导入")
    url = str(body.get("url") or "").strip()
    use_proxy = bool(body.get("use_proxy", False))
    if use_proxy and not str(app.cfg.tidy.proxy or "").strip():
        raise TidyError("你勾选了使用代理，但尚未在上方保存代理地址", status=400)
    # 先在入口做快速 URL 与防 SSRF 校验，立即返回明确错误码（400/403）
    validate_import_url(url, allow_private=app.cfg.tidy.metadb.allow_private_urls)
    sha256 = str(body.get("sha256") or "").strip().lower()
    if sha256 and (len(sha256) != 64 or any(c not in "0123456789abcdef" for c in sha256)):
        raise TidyError("期望 SHA-256 必须为 64 位十六进制字符串", status=400)

    conn = connect(app.cfg.db_path, readonly=False)
    try:
        with transaction(conn):
            jid = tidy_job_create(
                conn,
                kind="metadb_import",
                uid=_master_uid(app),
                options={
                    "url": url,
                    "sha256": sha256,
                    "use_proxy": use_proxy,
                },
            )
    finally:
        conn.close()
    app.tidy_runner.kick()
    return {"ok": True, "job_id": jid}


def handle_metadb_adopt(app: Any, body: dict[str, Any]) -> dict[str, Any]:
    _ensure_no_active_job(app, msg="有整理或导入作业正在运行，暂不可识别启用离线库")
    name = str(body.get("name") or "").strip()
    if not is_safe_managed_filename(name):
        raise TidyError("文件名非法（仅支持 inbox 根目录下的 .sqlite / .db 文件）", status=400)
    src = get_tidy_paths(app.cfg, ensure=True).inbox_dir / name
    if not src.is_file():
        raise TidyError(f"inbox 目录中不存在文件: {name}", status=404)
    conn = connect(app.cfg.db_path, readonly=False)
    try:
        with transaction(conn):
            jid = tidy_job_create(
                conn,
                kind="metadb_adopt",
                uid=_master_uid(app),
                options={"name": name},
            )
    finally:
        conn.close()
    app.tidy_runner.kick()
    return {"ok": True, "job_id": jid}


def handle_metadb_switch(app: Any, body: dict[str, Any]) -> dict[str, Any]:
    _ensure_no_active_job(app, msg="有整理或导入作业正在运行，暂不可切换离线库")
    mode = str(body.get("mode") or "").strip().lower()
    if mode not in ("off", "external", "managed"):
        raise TidyError("mode 仅支持 off / external / managed", status=400)

    patch: dict[str, Any] = {"mode": mode}
    if mode == "external":
        ext = str(body.get("external_path") or "").strip()
        ext_p = validate_external_metadb_path(ext, app.cfg)
        verify_sqlite_file(ext_p, run_quick_check=False, require_no_triggers=True)
        patch["external_path"] = str(ext_p)
    elif mode == "managed":
        fn = str(body.get("managed_file") or "").strip()
        fp_fn = str(body.get("managed_fp_file") or "").strip()
        if fn:
            if not is_safe_managed_filename(fn):
                raise TidyError("请选择有效的托管离线库版本文件", status=400)
            p = get_tidy_paths(app.cfg, ensure=True).metadb_dir / fn
            info = verify_sqlite_file(p, run_quick_check=False, require_no_triggers=True)
            if info.get("role") == "public_fp":
                patch["managed_fp_file"] = fn
            else:
                patch["managed_file"] = fn
        if fp_fn:
            if not is_safe_managed_filename(fp_fn):
                raise TidyError("请选择有效的托管指纹包文件", status=400)
            p_fp = get_tidy_paths(app.cfg, ensure=True).metadb_dir / fp_fn
            verify_sqlite_file(p_fp, run_quick_check=False, require_no_triggers=True)
            patch["managed_fp_file"] = fp_fn
        if not fn and not fp_fn and "managed_fp_file" in body and body.get("managed_fp_file") == "":
            patch["managed_fp_file"] = ""
        elif not fn and not fp_fn and "managed_file" in body and body.get("managed_file") == "":
            patch["managed_file"] = ""
        elif not fn and not fp_fn:
            raise TidyError("请选择有效的托管离线库版本文件", status=400)

    app.reload_config_with(lambda store: store.update_tidy_metadb(patch))
    invalidate_metadb_status_cache()
    return {"ok": True, "status": metadb_status(app.cfg, force=True)}


def handle_metadb_verify(app: Any) -> dict[str, Any]:
    _ensure_no_active_job(app, msg="当前有整理或导入作业正在运行")
    mode, db_path = resolve_active_metadb_path(app.cfg)
    if mode == "off" or not db_path:
        raise TidyError("当前未启用离线元数据库", status=400)
    conn = connect(app.cfg.db_path, readonly=False)
    try:
        with transaction(conn):
            jid = tidy_job_create(conn, kind="metadb_verify", uid=_master_uid(app))
    finally:
        conn.close()
    app.tidy_runner.kick()
    return {"ok": True, "job_id": jid}


def handle_metadb_delete_version(app: Any, body: dict[str, Any]) -> dict[str, Any]:
    _ensure_no_active_job(app, msg="当前有整理或导入作业正在运行")
    fn = str(body.get("file") or "").strip()
    delete_managed_version(app.cfg, fn)
    return {"ok": True}


def handle_overrides_save(app: Any, body: dict[str, Any]) -> dict[str, Any]:
    rules = body.get("rules")
    try:
        cnt = save_overrides_rules(app.cfg, rules)
    except ValueError as exc:
        raise TidyError(str(exc), status=400) from exc
    return {"ok": True, "count": cnt}


def handle_test_tmdb(app: Any) -> dict[str, Any]:
    td = app.cfg.tidy
    if not td.tmdb_api_key or td.tmdb_api_key == "YOUR_TMDB_API_KEY_OR_V4_BEARER_TOKEN":
        raise TidyError("请先填写并保存 TMDB API Key（支持 v3 Key 或 v4 Bearer Token）", status=400)
    t0 = time.monotonic()
    client = TMDBClient(td.tmdb_api_key, language=td.tmdb_language, proxy=td.proxy)
    try:
        data = client.get("/configuration")
        ms = round((time.monotonic() - t0) * 1000.0, 1)
        if client.auth_failed:
            raise TidyError("TMDB 鉴权失败（HTTP 401/403），请检查 API Key 或 Bearer Token 是否正确", status=502)
        if not isinstance(data, dict) or "images" not in data:
            raise TidyError("无法连通 TMDB API（请检查网络或代理配置）", status=502)
        return {"ok": True, "latency_ms": ms}
    finally:
        client.close()


def handle_job_delete(app: Any, job_id: int, *, purge: bool = False) -> dict[str, Any]:
    conn = connect(app.cfg.db_path, readonly=False)
    try:
        old = tidy_job_get(conn, int(job_id), include_summary=False)
        if old is None:
            raise TidyError("未找到对应作业", status=404)
        if old["state"] in ("queued", "running", "cancelling"):
            raise TidyError("不能删除正在运行的作业，请先取消", status=409)
        with transaction(conn):
            tidy_job_delete(conn, int(job_id))
    finally:
        conn.close()
    if purge:
        jdir = get_job_dir(app.cfg, int(job_id), ensure=False)
        if jdir.is_dir():
            shutil.rmtree(jdir, ignore_errors=True)
    return {"ok": True}


# ============================================================ 115 合并入库与跨库洗版端点


def handle_merge_config_get(app: Any) -> dict[str, Any]:
    eff = resolve_effective_merge_config(app.cfg)
    mdb = metadb_status(app.cfg)
    conn = connect(app.cfg.db_path, readonly=True)
    try:
        active_job = tidy_job_active(conn)
    finally:
        conn.close()
    return {
        "ok": True,
        "config": eff,
        "metadb_writable": bool(mdb.get("ready") and mdb.get("writable")),
        "emby_enabled": bool(app.cfg.emby.enabled),
        "life_enabled": bool(app.cfg.life.enabled),
        "active_job": active_job,
    }


def handle_merge_config_save(app: Any, body: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise TidyError("请求体必须为 JSON 对象", status=400)
    patch: dict[str, Any] = {}
    if "default_mode" in body or "mode" in body:
        m = str(body.get("default_mode") or body.get("mode") or "emby").strip().lower()
        if m not in ("emby", "folder"):
            raise TidyError("mode 仅支持 emby 或 folder", status=400)
        patch["default_mode"] = m
    for sk in (
        "movie_target_mapping",
        "concert_target_mapping",
        "series_default_mapping",
        "custom_folder_cid",
        "custom_folder_path",
        "coexist_policy",
        "source_loser_action",
        "emby_delete_prune_mode",
    ):
        if sk in body:
            patch[sk] = str(body.get(sk) or "").strip()
    if patch.get("custom_folder_cid"):
        patch["custom_folder_cid"] = validate_tidy_cid(patch["custom_folder_cid"], field="custom_folder_cid")
    if "coexist_policy" in patch and patch["coexist_policy"] not in ("target", "existing"):
        raise TidyError("coexist_policy 仅支持 target 或 existing", status=400)
    if "source_loser_action" in patch and patch["source_loser_action"] not in ("trash", "skip"):
        raise TidyError("source_loser_action 仅支持 trash 或 skip", status=400)
    if "emby_delete_prune_mode" in patch and patch["emby_delete_prune_mode"] not in ("delayed", "immediate"):
        raise TidyError("emby_delete_prune_mode 仅支持 delayed 或 immediate", status=400)
    for lk in ("movie_compare_mappings", "concert_compare_mappings", "series_compare_extra_mappings"):
        if lk in body and isinstance(body[lk], list):
            patch[lk] = [str(x).strip() for x in body[lk] if str(x).strip()]
    if "series_target_mappings" in body and isinstance(body["series_target_mappings"], dict):
        patch["series_target_mappings"] = {
            str(k).strip().upper(): str(v).strip()
            for k, v in body["series_target_mappings"].items()
            if str(k).strip().upper() in SERIES_CAT_SET and str(v).strip()
        }
    for bk in (
        "clean_empty_source_dirs",
        "keep_source_category_dirs",
        "wash_versions",
        "hdr_wash_1080_web",
        "sink_metadb",
    ):
        if bk in body:
            patch[bk] = bool(body[bk])

    app.reload_config_with(lambda store: store.update_tidy_merge(patch))
    return {"ok": True, "config": resolve_effective_merge_config(app.cfg)}


def handle_merge_inspect(
    app: Any,
    scan_cid: str,
    *,
    mode: str = "",
    custom_folder_cid: str = "",
) -> dict[str, Any]:
    cid = validate_tidy_cid(scan_cid, field="scan_cid")
    _ensure_master_ready(app)
    ov: dict[str, Any] = {}
    if mode in ("emby", "folder"):
        ov["mode"] = mode
    if custom_folder_cid:
        ov["custom_folder_cid"] = validate_tidy_cid(custom_folder_cid, field="custom_folder_cid")
    eff_cfg = resolve_effective_merge_config(app.cfg, ov)
    ancestors = app.drive.get_ancestors_pairs(cid)
    custom_anc = None
    if eff_cfg["mode"] == "folder" and eff_cfg.get("custom_folder_cid"):
        try:
            custom_anc = app.drive.get_ancestors_pairs(str(eff_cfg["custom_folder_cid"]))
        except Exception:
            custom_anc = None

    scope_info = inspect_merge_scope(
        app.cfg,
        cid,
        scan_ancestors=ancestors,
        eff_cfg=eff_cfg,
        custom_target_ancestors=custom_anc,
    )

    # 快速读取当前目录直接子文件夹名称（走面板缓存，几乎 0 开销）识别入口形态
    defs = app.cfg.tidy.defaults
    scan_name = ancestors[-1][1] if ancestors else ""
    detected_hint = "mixed"
    detected_label = "已整理汇总目录"
    top_dirs: list[str] = []
    custom_batch_dirs: list[str] = []
    single_tmdb = extract_tmdb_id(scan_name)
    inferred_cat = ""
    if single_tmdb is not None:
        detected_hint = "single_work"
        detected_label = f"单部已整理作品 {{tmdb-{single_tmdb}}}"
        for _, anm in reversed(ancestors[:-1]):
            if str(anm).upper() in SERIES_CAT_SET:
                inferred_cat = str(anm).upper()
                break
    elif scan_name == (defs.movie_root_name or "电影"):
        detected_hint = "movie"
        detected_label = "电影大类目录"
    elif scan_name == (defs.concert_root_name or "演唱会"):
        detected_hint = "concert"
        detected_label = "演唱会大类目录"
    elif scan_name == (defs.series_root_name or "剧集"):
        detected_hint = "series"
        detected_label = "剧集大类目录"
    elif scan_name.upper() in SERIES_CAT_SET:
        detected_hint = "series_cat"
        inferred_cat = scan_name.upper()
        detected_label = f"剧集单分类目录 ({inferred_cat})"
    else:
        try:
            page = app.drive.list_dir(cid, offset=0, limit=50, dirs_only=True)
            std_set = {
                defs.movie_root_name or "电影",
                defs.concert_root_name or "演唱会",
                defs.series_root_name or "剧集",
                "movies",
                "movie",
                "concerts",
                "concert",
                "series",
                "tv",
            }
            for it in (page.get("items") or []):
                nm = str(it.get("name") or "").strip()
                if not nm or nm in SKIP_DIR_NAMES or nm.startswith("."):
                    continue
                top_dirs.append(nm)
                if nm not in std_set and nm.lower() not in std_set and nm.upper() not in SERIES_CAT_SET and extract_tmdb_id(nm) is None:
                    custom_batch_dirs.append(nm)
            if top_dirs and all(d.upper() in SERIES_CAT_SET for d in top_dirs):
                detected_hint = "series"
                detected_label = f"已整理剧集批次目录（含 {len(top_dirs)} 个标准分类）"
            elif custom_batch_dirs:
                detected_label = f"已整理混合目录（含 {len(custom_batch_dirs)} 个自定义批次子目录，预览时将自动穿透识别）"
        except Exception:
            pass

    return {
        "ok": True,
        **scope_info,
        "detected": {
            "entry_kind": detected_hint,
            "label": detected_label,
            "single_tmdb_id": single_tmdb,
            "inferred_cat": inferred_cat,
            "top_dirs": top_dirs[:20],
            "custom_batch_dirs": custom_batch_dirs[:10],
        },
        "config": eff_cfg,
    }


def handle_merge_preview(app: Any, body: dict[str, Any]) -> dict[str, Any]:
    cfg = app.cfg
    if not cfg.tidy.enabled:
        raise TidyError("媒体整理与合并功能已在配置中停用", status=403)
    uid = _ensure_master_ready(app)
    _ensure_no_active_job(app, msg="当前已有媒体整理或合并作业正在执行，请等待完成后再发起")

    scan_cid = validate_tidy_cid(body.get("scan_cid"), field="scan_cid")
    raw_opts = body.get("options") if isinstance(body.get("options"), dict) else {}

    ov: dict[str, Any] = {}
    if raw_opts.get("mode") in ("emby", "folder"):
        ov["mode"] = str(raw_opts["mode"])
    for sk in (
        "movie_target_mapping",
        "concert_target_mapping",
        "series_default_mapping",
        "custom_folder_cid",
        "custom_folder_path",
        "coexist_policy",
        "source_loser_action",
        "emby_delete_prune_mode",
    ):
        if sk in raw_opts:
            ov[sk] = str(raw_opts.get(sk) or "").strip()
    if ov.get("custom_folder_cid"):
        ov["custom_folder_cid"] = validate_tidy_cid(ov["custom_folder_cid"], field="custom_folder_cid")
    for lk in ("movie_compare_mappings", "concert_compare_mappings", "series_compare_extra_mappings"):
        if lk in raw_opts and isinstance(raw_opts[lk], list):
            ov[lk] = [str(x).strip() for x in raw_opts[lk] if str(x).strip()]
    if "series_target_mappings" in raw_opts and isinstance(raw_opts["series_target_mappings"], dict):
        ov["series_target_mappings"] = {
            str(k).strip().upper(): str(v).strip()
            for k, v in raw_opts["series_target_mappings"].items()
            if str(k).strip().upper() in SERIES_CAT_SET and str(v).strip()
        }
    for bk in (
        "clean_empty_source_dirs",
        "keep_source_category_dirs",
        "wash_versions",
        "hdr_wash_1080_web",
        "sink_metadb",
    ):
        if bk in raw_opts:
            ov[bk] = bool(raw_opts[bk])

    eff_cfg = resolve_effective_merge_config(cfg, ov)
    ancestors = app.drive.get_ancestors_pairs(scan_cid)
    custom_anc = None
    if eff_cfg["mode"] == "folder" and eff_cfg.get("custom_folder_cid"):
        custom_anc = app.drive.get_ancestors_pairs(str(eff_cfg["custom_folder_cid"]))
    scope_info = inspect_merge_scope(
        cfg,
        scan_cid,
        scan_ancestors=ancestors,
        eff_cfg=eff_cfg,
        custom_target_ancestors=custom_anc,
    )
    if scope_info["blockers"]:
        raise TidyError("; ".join(scope_info["blockers"]), status=403)

    job_opts = {
        "task_mode": "merge",
        "mode": eff_cfg["mode"],
        "movie_target_mapping": eff_cfg["movie_target_mapping"],
        "movie_compare_mappings": eff_cfg["movie_compare_mappings"],
        "concert_target_mapping": eff_cfg["concert_target_mapping"],
        "concert_compare_mappings": eff_cfg["concert_compare_mappings"],
        "series_target_mappings": eff_cfg["series_target_mappings"],
        "series_default_mapping": eff_cfg["series_default_mapping"],
        "series_compare_extra_mappings": eff_cfg["series_compare_extra_mappings"],
        "custom_folder_cid": eff_cfg["custom_folder_cid"],
        "custom_folder_path": eff_cfg["custom_folder_path"],
        "coexist_policy": eff_cfg["coexist_policy"],
        "source_loser_action": eff_cfg["source_loser_action"],
        "clean_empty_source_dirs": eff_cfg["clean_empty_source_dirs"],
        "keep_source_category_dirs": eff_cfg["keep_source_category_dirs"],
        "wash_versions": eff_cfg["wash_versions"],
        "hdr_wash_1080_web": eff_cfg["hdr_wash_1080_web"],
        "sink_metadb": eff_cfg["sink_metadb"],
        "emby_delete_prune_mode": eff_cfg["emby_delete_prune_mode"],
        "single_kind": str(raw_opts.get("single_kind") or "").strip().lower(),
        "single_cat": str(raw_opts.get("single_cat") or "").strip().upper(),
        "force_refresh": bool(raw_opts.get("force_refresh", False)),
        "scan_ancestors": [[str(c), str(n)] for c, n in ancestors],
    }
    out_cid = eff_cfg["custom_folder_cid"] if eff_cfg["mode"] == "folder" else ""
    out_path = eff_cfg["custom_folder_path"] if eff_cfg["mode"] == "folder" else "Emby 媒体库"

    # 若云盘面板已有覆盖 scan_cid 的未过期内存子树（含 15 分钟普通缓存与永久缓存），提前切片压缩（不持 DB 锁）
    staged_gz = (
        None
        if job_opts["force_refresh"]
        else stage_memory_tree_cache(getattr(app, "drive", None), scan_cid, user_id=uid)
    )

    conn = connect(cfg.db_path, readonly=False)
    try:
        with transaction(conn):
            if tidy_job_has_active(conn):
                raise TidyError("当前已有媒体整理或合并作业正在执行，请等待完成后再发起", status=409)
            jid = tidy_job_create(
                conn,
                kind="preview",
                uid=uid,
                scan_cid=scan_cid,
                scan_path=scope_info["scan"]["path"],
                out_cid=out_cid,
                out_path=out_path,
                options=job_opts,
            )
            if staged_gz:
                write_staged_tree_cache(get_job_dir(cfg, jid, ensure=True), staged_gz)
    finally:
        conn.close()
    app.tidy_runner.kick()
    return {"ok": True, "job_id": jid, "scope": scope_info}


def handle_merge_job_items(
    app: Any,
    job_id: int,
    *,
    group: str = "all",
    q: str = "",
    offset: int = 0,
    limit: int = 80,
) -> dict[str, Any]:
    job_dir = get_job_dir(app.cfg, int(job_id), ensure=False)
    plan = _load_plan_cached(job_dir / "plan_merge.json")
    grp_f = str(group or "all").strip().lower()
    q_low = str(q or "").strip().lower()

    if grp_f == "skipped":
        skipped = list(plan.get("skipped") or [])
        if q_low:
            skipped = [
                x for x in skipped
                if q_low in f"{x.get('name', '')} {x.get('path', '')} {x.get('reason', '')}".lower()
            ]
        tot = len(skipped)
        off = max(0, int(offset or 0))
        lim = max(1, min(200, int(limit or 80)))
        return {"ok": True, "group": "skipped", "total": tot, "offset": off, "limit": lim, "items": skipped[off : off + lim]}

    matched: list[dict[str, Any]] = []
    for it in (plan.get("items") or []):
        g = str(it.get("group") or "")
        if grp_f and grp_f != "all" and g != grp_f:
            continue
        if q_low:
            hay = f"{it.get('folder_name', '')} {it.get('dst_work_path', '')} {it.get('series_cat', '')} {it.get('tmdb_id', '')}".lower()
            if q_low not in hay:
                op_hit = any(
                    q_low in str(o.get("src_name") or o.get("name") or "").lower()
                    for o in (*(it.get("move_ops") or ()), *(it.get("old_delete_ops") or ()), *(it.get("src_delete_ops") or ()))
                )
                if not op_hit:
                    continue
        matched.append(it)

    tot = len(matched)
    off = max(0, int(offset or 0))
    lim = max(1, min(200, int(limit or 80)))
    return {"ok": True, "group": grp_f, "total": tot, "offset": off, "limit": lim, "items": matched[off : off + lim]}


def handle_merge_apply(app: Any, body: dict[str, Any]) -> dict[str, Any]:
    cfg = app.cfg
    uid = _ensure_master_ready(app)
    _ensure_no_active_job(app)
    if app.tasks.busy:
        raise TidyError("当前正在执行 STRM 同步任务，请等待同步完成后再执行合并入库", status=409)

    try:
        preview_id = int(body.get("preview_job_id") or 0)
    except (TypeError, ValueError) as exc:
        raise TidyError("preview_job_id 非法", status=400) from exc
    if preview_id <= 0:
        raise TidyError("缺少 preview_job_id", status=400)

    conn = connect(cfg.db_path, readonly=True)
    try:
        pjob = tidy_job_get(conn, preview_id, include_summary=True)
        already = tidy_preview_has_successful_apply(conn, preview_id) if pjob else False
    finally:
        conn.close()

    if pjob is None or pjob["kind"] != "preview" or pjob["state"] != "done":
        raise TidyError("合并预览作业不存在或尚未完成", status=412)
    if str((pjob.get("options") or {}).get("task_mode") or "") != "merge":
        raise TidyError("该预览作业不是合并入库任务", status=400)
    if already:
        raise TidyError("该合并预览计划已执行过，为避免漂移请重新预览", status=412)

    age_h = _plan_age_hours(str(pjob.get("finished_at") or pjob.get("created_at") or ""))
    if age_h > float(cfg.tidy.plan_ttl_hours):
        raise TidyError(f"合并预览计划已超过 {cfg.tidy.plan_ttl_hours} 小时有效期，请重新预览", status=412)
    if pjob.get("uid") and uid and str(pjob["uid"]) != uid:
        raise TidyError("当前登录的 115 主账号与预览计划所属账号不一致，已拒绝执行", status=412)

    req_sha = str(body.get("plan_sha256") or "").strip()
    if pjob.get("plan_sha256") and req_sha and req_sha != pjob["plan_sha256"]:
        raise TidyError("合并计划校验和不一致，请刷新预览结果后重试", status=412)

    summ = pjob.get("summary") or {}
    old_del = int(summ.get("old_del_ops") or 0)
    src_del = int(summ.get("src_del_ops") or 0)
    total_del = old_del + src_del
    if total_del > 0 and not bool(body.get("wash_reviewed")):
        raise TidyError(
            f"本次合并包含 {total_del} 项删除操作（旧库洗删 {old_del} / 源侧清理 {src_del}，均移入 115 回收站），请先勾选确认已核对洗版明细",
            status=428,
            extra={"need_wash_review": True, "old_del_ops": old_del, "src_del_ops": src_del, "total_delete": total_del},
        )

    plan_path = get_job_dir(cfg, preview_id, ensure=False) / "plan_merge.json"
    if not plan_path.is_file():
        raise TidyError("合并预览计划文件已丢失，请重新预览", status=412)

    p_opts = dict(pjob.get("options") or {})
    apply_opts = {
        "task_mode": "merge",
        "mode": str(p_opts.get("mode") or "emby"),
        "sink_metadb": bool(body.get("sink_metadb", p_opts.get("sink_metadb", True))),
    }
    conn = connect(cfg.db_path, readonly=False)
    try:
        with transaction(conn):
            if tidy_job_has_active(conn):
                raise TidyError("当前已有媒体整理或合并作业在运行，请稍候", status=409)
            if tidy_preview_has_successful_apply(conn, preview_id):
                raise TidyError("该合并预览计划已执行过，请重新预览", status=412)
            jid = tidy_job_create(
                conn,
                kind="apply",
                uid=uid,
                parent_id=preview_id,
                scan_cid=str(pjob["scan_cid"]),
                scan_path=str(pjob["scan_path"]),
                out_cid=str(pjob.get("out_cid") or ""),
                out_path=str(pjob.get("out_path") or ""),
                options=apply_opts,
                plan_sha256=str(pjob.get("plan_sha256") or ""),
            )
    finally:
        conn.close()
    app.tidy_runner.kick()
    return {"ok": True, "job_id": jid}


def handle_merge_resume(app: Any, job_id: int) -> dict[str, Any]:
    return handle_resume(app, job_id)


def handle_merge_undo_cloud(app: Any, job_id: int, body: dict[str, Any]) -> dict[str, Any]:
    return handle_undo_cloud(app, job_id, body)
