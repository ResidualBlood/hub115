# -*- coding: utf-8 -*-
"""
115 媒体整理子进程执行器（python -m hub115 -c CFG tidy run --job N）。

支持 7 类作业：
  - preview        : 只读拉取当前 115 目录树、刮削规划、生成 plan_115.json 与报告（不持账号锁 A）
  - apply          : 持账号锁 A，按 plan_115.json 核验执行 P0~P6、目录内洗版与四层沉淀（不跨库/不联动 STRM）
  - undo_cloud     : 持账号锁 A，按 ops_115_*.jsonl 逆向恢复移动/改名/建目录（明示 P4 删除不可恢复）
  - undo_writeback : 核对离线库指纹后撤销该轮主库回写与四层沉淀
  - metadb_import  : 防 SSRF 流式下载并校验远程离线库，迁移旧沉淀后原子切换生效
  - metadb_adopt   : 校验 inbox/ 本地投递离线库，迁移旧沉淀后移入 metadb/ 并原子切换
  - metadb_verify  : 对当前生效离线库执行 PRAGMA quick_check 与完整性安全体检
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from api115 import create_client
from api115.tree import P115TreeLoader
from api115.undo import undo_115_ops_log

from ..core.config import HubConfig
from ..core.db import connect, transaction
from ..core.locks import AccountLockBusyError, acquire_lock_with_wait
from ..web.config_store import ConfigStore
from .dao import (
    tidy_job_finish,
    tidy_job_get,
    tidy_job_heartbeat,
    tidy_job_mark_running,
    tidy_job_update_parent_undo,
    tidy_preview_has_successful_apply,
)
from .engine.metadb_schema_v2 import ROLE_PUBLIC_FP
from .engine.meta_store import MetaStore
from .engine.online_api import DoubanClient, TMDBClient
from .engine.organizer import TidyCancelledError, run_tidy
from .engine.overrides import UserOverrides
from .engine.p115_executor import apply_saved_115_plan
from .engine.p115_fs import P115FS, P115Sha1Provider
from .engine.resolver import MediaResolver
from .guards import TidyError, collect_protected_cids, inspect_tidy_scope, make_delete_guard, validate_tidy_cid
from .importer import ImportCancelledError, import_metadb_from_url
from .merge_executor import apply_saved_merge_plan
from .merge_planner import MergeCancelledError, build_merge_preview_plan
from .merge_router import inspect_merge_scope, resolve_effective_merge_config
from .metadb import adopt_inbox_file, invalidate_metadb_status_cache, metadb_status, verify_sqlite_file
from .net import mask_url_secrets
from .settings import build_engine_config, get_job_dir, get_tidy_paths, open_active_metastore, resolve_active_metadb_path
from .tree_cache import try_load_cached_tree_snapshot


def _emit(msg: str) -> None:
    print(mask_url_secrets(str(msg)), flush=True)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        while True:
            b = fp.read(262144)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _build_api(cfg: HubConfig, *, call_log: Optional[Path] = None):
    return create_client(
        cookie_path=cfg.account.cookie_path,
        auth_cookie_path=cfg.account.auth_cookie_path,
        open_token_path=cfg.account.open_token_path,
        open_app_id=cfg.account.open_app_id,
        cookie_only=cfg.account.cookie_only,
        rate=cfg.account.rate,
        call_log_path=str(call_log) if call_log else "",
        logger=_emit,
    )


def _write_touched_cids(job_dir: Path, cids: set[str]) -> None:
    p = job_dir / "touched_cids.json"
    tmp = job_dir / "touched_cids.json.tmp"
    clean = sorted({str(c) for c in cids if c and str(c) != "0"})
    tmp.write_text(json.dumps({"cids": clean, "ts": int(time.time())}, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)


def _find_ops_log_in_dir(run_dir: Path) -> Optional[Path]:
    cands = sorted(run_dir.glob("ops_115_*.jsonl"), key=lambda x: x.stat().st_mtime, reverse=True)
    return cands[0] if cands else None


def _parse_iso_age_hours(iso_str: str) -> float:
    if not iso_str:
        return 0.0
    try:
        dt = datetime.strptime(iso_str[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0)
    except ValueError:
        return 0.0


def run_tidy_job(cfg: HubConfig, job_id: int) -> int:
    """子进程执行指定 tidy_jobs.id；返回进程退出码（0 成功 / 75 锁忙 / 1 失败）。"""
    lock_dir = cfg.db_path.parent
    lock_dir.mkdir(parents=True, exist_ok=True)
    singleton = acquire_lock_with_wait(
        "hub115-tidy",
        lock_dir=lock_dir,
        wait_seconds=10.0,
        busy_exc_cls=AccountLockBusyError,
        label="媒体整理单实例锁",
        logger=_emit,
    )
    try:
        return _run_job_locked(cfg, int(job_id))
    finally:
        try:
            singleton.__exit__(None, None, None)
        except Exception:
            pass


def _run_job_locked(cfg: HubConfig, job_id: int) -> int:
    conn = connect(cfg.db_path, readonly=False)
    try:
        job = tidy_job_get(conn, job_id, include_summary=True)
        if job is None:
            _emit(f"[tidy-worker] 未找到作业 #{job_id}")
            return 1
        if job["state"] not in ("queued", "running"):
            _emit(f"[tidy-worker] 作业 #{job_id} 状态为 {job['state']}，跳过执行")
            return 0
        with transaction(conn):
            tidy_job_mark_running(conn, job_id, pid=os.getpid(), phase="init")
    finally:
        conn.close()

    kind = str(job["kind"])
    job_dir = get_job_dir(cfg, job_id, ensure=True)
    last_hb = [0.0]
    cancel_cached = [False]
    touched_accum: set[str] = set()

    def _hb(
        phase: Optional[str] = None,
        cur: int = 0,
        tot: int = 0,
        msg: str = "",
        *,
        speed: float = 0.0,
        force: bool = False,
        bump_cloud_seq: bool = False,
    ) -> bool:
        now = time.monotonic()
        if not force and not bump_cloud_seq and (now - last_hb[0]) < 0.8:
            return cancel_cached[0]
        last_hb[0] = now
        prog: Optional[dict[str, Any]] = None
        if phase is not None or msg:
            prog = {
                "phase": phase or "",
                "cur": int(cur),
                "total": int(tot),
                "speed": round(float(speed or 0.0), 1),
                "msg": str(msg or "")[:300],
            }
        c = connect(cfg.db_path, readonly=False)
        try:
            with transaction(c):
                ctrl = tidy_job_heartbeat(c, job_id, phase=phase, progress=prog, bump_cloud_seq=bump_cloud_seq)
            if ctrl == "cancel":
                cancel_cached[0] = True
        finally:
            c.close()
        return cancel_cached[0]

    def _is_cancelled() -> bool:
        if cancel_cached[0]:
            return True
        return _hb(force=False)

    def _finish(
        state: str,
        *,
        summary: Optional[dict[str, Any]] = None,
        run_id: Optional[str] = None,
        plan_sha256: Optional[str] = None,
        metadb_fp: Optional[str] = None,
        error: str = "",
        phase: str = "done",
    ) -> None:
        c = connect(cfg.db_path, readonly=False)
        try:
            with transaction(c):
                tidy_job_finish(
                    c,
                    job_id,
                    state=state,
                    summary=summary,
                    run_id=run_id,
                    plan_sha256=plan_sha256,
                    metadb_fp=metadb_fp,
                    error=error,
                    phase=phase,
                )
        finally:
            c.close()

    opts_top = dict(job.get("options") or {})
    task_mode = str(opts_top.get("task_mode") or "tidy").strip().lower()

    try:
        if kind == "preview":
            if task_mode == "merge":
                return _do_merge_preview(cfg, job, job_dir, _hb, _is_cancelled, _finish)
            return _do_preview(cfg, job, job_dir, _hb, _is_cancelled, _finish)
        if kind == "apply":
            if task_mode == "merge":
                return _do_merge_apply(cfg, job, job_dir, touched_accum, _hb, _is_cancelled, _finish)
            return _do_apply(cfg, job, job_dir, touched_accum, _hb, _is_cancelled, _finish)
        if kind == "undo_cloud":
            return _do_undo_cloud(cfg, job, job_dir, touched_accum, _hb, _finish)
        if kind == "undo_writeback":
            return _do_undo_writeback(cfg, job, _hb, _finish)
        if kind == "metadb_import":
            return _do_metadb_import(cfg, job, _hb, _is_cancelled, _finish)
        if kind == "metadb_adopt":
            return _do_metadb_adopt(cfg, job, _hb, _finish)
        if kind == "metadb_verify":
            return _do_metadb_verify(cfg, _hb, _finish)
        raise TidyError(f"不支持的作业类型: {kind}", status=400)
    except (TidyCancelledError, ImportCancelledError, MergeCancelledError) as exc:
        _emit(f"[tidy-worker] 作业 #{job_id} 已取消: {exc}")
        has_ops = bool(kind == "apply" and _find_ops_log_in_dir(job_dir))
        _finish("interrupted" if has_ops else "cancelled", error=str(exc), phase="cancelled")
        return 0
    except AccountLockBusyError as exc:
        msg = f"115 账号锁被占用（全量同步或其他云端写任务正在进行），请稍后再试: {exc}"
        _emit(f"[tidy-worker] {msg}")
        _finish("failed", error=msg, phase="failed")
        return 75
    except Exception as exc:
        msg = mask_url_secrets(str(exc))
        _emit(f"[tidy-worker] 作业 #{job_id} 失败: {msg}")
        if not isinstance(exc, TidyError):
            _emit(mask_url_secrets(traceback.format_exc().rstrip()))
        has_ops = bool(kind == "apply" and _find_ops_log_in_dir(job_dir))
        _finish("interrupted" if has_ops else "failed", error=msg, phase="failed")
        return 1


def _do_preview(cfg: HubConfig, job: dict[str, Any], job_dir: Path, _hb, _is_cancelled, _finish) -> int:
    opts = dict(job.get("options") or {})
    scan_cid = validate_tidy_cid(job.get("scan_cid"), field="scan_cid")
    eng_cfg = build_engine_config(cfg, opts, writeback_override=False)

    mdb_info = metadb_status(cfg, force=True)
    if not mdb_info["ready"] and not eng_cfg.tmdb_api_key:
        raise TidyError("既未启用可用的离线元数据库，也未配置 TMDB API Key，无法执行刮削预览", status=422)

    api, gate = _build_api(cfg, call_log=job_dir / "p115_calls.log")
    meta = MetaStore(
        eng_cfg.meta_db_path,
        writeback=False,
        trust_live_aliases=eng_cfg.trust_live_aliases,
        fp_db_path=eng_cfg.meta_fp_db_path,
        local_db_path=eng_cfg.meta_local_db_path,
        outbox_dir=eng_cfg.meta_outbox_dir,
    )
    tmdb = TMDBClient(
        eng_cfg.tmdb_api_key,
        language=eng_cfg.tmdb_language,
        proxy=eng_cfg.proxy,
        cache_db_path=eng_cfg.tidy_cache_db_path,
    )
    douban = DoubanClient(eng_cfg.douban_api_key, proxy=eng_cfg.proxy, enabled=eng_cfg.use_douban)
    overrides = UserOverrides(eng_cfg.overrides_path)

    try:
        _hb("tree", 0, 1, "正在核验目录并加载 115 目录树…", force=True)
        opt_anc = [
            (str(pair[0]), str(pair[1]))
            for pair in (opts.get("scan_ancestors") or ())
            if isinstance(pair, (list, tuple)) and len(pair) >= 2
        ]
        cached_hit = (
            None
            if opts.get("force_refresh")
            else try_load_cached_tree_snapshot(
                cfg,
                scan_cid,
                ancestors=opt_anc,
                user_id=str(getattr(api, "user_id", "") or ""),
                job_dir=job_dir,
                emit=_emit,
            )
        )
        if cached_hit is not None:
            snapshot, ancestors, _ = cached_hit
            if not ancestors:
                ancestors = opt_anc or api.get_dir_ancestors(scan_cid)
        else:
            ancestors = api.get_dir_ancestors(scan_cid)
            snapshot = None

        scope_info = inspect_tidy_scope(cfg, scan_cid, ancestors=ancestors)
        if scope_info["blockers"]:
            raise TidyError("; ".join(scope_info["blockers"]), status=403)

        if _is_cancelled():
            raise TidyCancelledError("整理预览已取消")

        # 严格原地模式：out_cid == scan_cid，load_out_index=False，仅扫描并洗版当前目录及子目录
        if snapshot is None:
            loader = P115TreeLoader(api, logger=_emit)
            snapshot = loader.load_snapshot(scan_cid=scan_cid, out_cid=scan_cid, load_out_index=False)
        snap_path = job_dir / "tree.json.gz"
        snapshot.save(str(snap_path))
        _emit(f"[115 树快照完成] 目录 {len(snapshot.dirs)} 个，文件 {len(snapshot.files)} 个")

        if _is_cancelled():
            raise TidyCancelledError("整理预览已取消")

        p115_fs = P115FS(snapshot, api_client=api, logger=_emit)
        sha1_provider = P115Sha1Provider(p115_fs) if (meta.enabled and meta.sha1_count() > 0) else None
        resolver = MediaResolver(meta, tmdb, douban, overrides=overrides, writeback_min_votes=eng_cfg.writeback_min_votes)

        out_dirs_map: dict[str, str] = {}
        out_pref = snapshot.out_path.strip("/")
        for dn in p115_fs.all_out_dirs():
            if not dn.cid:
                continue
            cp = dn.cloud_path.strip("/")
            if not out_pref:
                rel = cp
            elif cp == out_pref:
                rel = ""
            elif cp.startswith(out_pref + "/"):
                rel = cp[len(out_pref) + 1 :]
            else:
                continue
            out_dirs_map[rel] = dn.cid

        scan_dir_map: dict[str, list[str]] = {}
        scan_pref = snapshot.scan_path.strip("/")
        for dn in p115_fs.all_scan_dirs():
            if not dn.cid:
                continue
            cp = dn.cloud_path.strip("/")
            if not scan_pref:
                rel = cp
            elif cp == scan_pref:
                rel = ""
            elif cp.startswith(scan_pref + "/"):
                rel = cp[len(scan_pref) + 1 :]
            else:
                continue
            scan_dir_map[dn.cid] = [dn.parent_cid, rel]

        plan_extra = {
            "backend": "p115",
            "mode": "inplace",
            "p115": {
                "user_id": snapshot.user_id,
                "scan_cid": snapshot.scan_cid,
                "scan_path": snapshot.scan_path,
                "out_cid": snapshot.scan_cid,
                "out_path": snapshot.scan_path,
                "out_dirs_map": out_dirs_map,
                "scan_dir_map": scan_dir_map,
            },
        }

        only_raw = str(opts.get("only") or "auto").strip().lower()
        only_mode = only_raw if only_raw in ("movie", "tv") else None
        exclude_pats = [str(x).strip() for x in (opts.get("exclude") or []) if str(x).strip()]
        read_nfo = bool(opts.get("read_nfo", False))
        nfo_prefetch = (lambda ps: p115_fs.prefetch_nfos(ps, max_files=50)) if read_nfo else None

        res = run_tidy(
            cfg=eng_cfg,
            resolver=resolver,
            target_dir=p115_fs.scan_vroot,
            out_dir=p115_fs.scan_vroot,
            apply=False,
            only_mode=only_mode,
            exclude_patterns=exclude_pats,
            include_unmatched=bool(opts.get("include_unmatched", False)),
            ignore_neg_cache=bool(opts.get("ignore_neg_cache", False)),
            save_report=True,
            save_plan=True,
            sha1_provider=sha1_provider,
            fs=p115_fs,
            report_dir=str(job_dir),
            nfo_prefetch_fn=nfo_prefetch,
            plan_extra=plan_extra,
            plan_filename="plan_115.json",
            display_scan_root=f"115:///{snapshot.scan_path} (cid={snapshot.scan_cid})",
            display_dest_root=f"115:///{snapshot.scan_path} (cid={snapshot.scan_cid})",
            progress_fn=lambda ph, c, t, m: _hb(ph, c, t, m),
            cancel_fn=_is_cancelled,
        )

        total_ops = sum(int(v) for v in (res.get("ops") or {}).values())
        if total_ops > cfg.tidy.max_ops_per_job:
            raise TidyError(
                f"本次规划操作数 ({total_ops:,}) 超过单次安全上限 ({cfg.tidy.max_ops_per_job:,})，请进入更细的子目录分批整理",
                status=413,
            )

        plan_file = Path(res["plan_path"])
        plan_sha = _sha256_file(plan_file) if plan_file.is_file() else ""
        summary = {
            **res,
            "plan_file": plan_file.name if plan_file.is_file() else "",
            "scan_path": "/" + snapshot.scan_path.strip("/") if snapshot.scan_path else f"cid:{scan_cid}",
            "tree_dirs": len(snapshot.dirs),
            "tree_files": len(snapshot.files),
            "total_ops": total_ops,
            "scope": scope_info["scan"],
            "scope_warnings": scope_info["warnings"],
            "api_summary": gate.summary_line(),
        }
        _finish(
            "done",
            summary=summary,
            run_id=str(res.get("run_id") or ""),
            plan_sha256=plan_sha,
            metadb_fp=str(mdb_info.get("fingerprint") or ""),
            phase="done",
        )
        return 0
    finally:
        gate.close()
        tmdb.close()
        douban.close()
        meta.close()


def _do_apply(
    cfg: HubConfig,
    job: dict[str, Any],
    job_dir: Path,
    touched_accum: set[str],
    _hb,
    _is_cancelled,
    _finish,
) -> int:
    parent_id = job.get("parent_id")
    if not parent_id:
        raise TidyError("执行作业缺少对应的预览作业 ID", status=400)
    opts = dict(job.get("options") or {})

    conn = connect(cfg.db_path, readonly=True)
    try:
        parent = tidy_job_get(conn, int(parent_id), include_summary=True)
    finally:
        conn.close()
    if parent is None or parent["kind"] != "preview" or parent["state"] != "done":
        raise TidyError("未找到已完成的预览作业，请重新生成预览计划", status=412)

    parent_dir = get_job_dir(cfg, int(parent_id), ensure=False)
    plan_path = parent_dir / "plan_115.json"
    if not plan_path.is_file():
        raise TidyError("预览计划文件已不存在，请重新预览", status=412)

    actual_sha = _sha256_file(plan_path)
    expected_sha = str(job.get("plan_sha256") or parent.get("plan_sha256") or "").strip()
    if not expected_sha or actual_sha != expected_sha:
        raise TidyError("预览计划文件校验和缺失或已变更，已拒绝执行，请重新预览", status=412)

    resume_from_id = opts.get("resume_from_job_id")
    resume_ops_log = ""
    resume_run_id = ""
    if resume_from_id:
        r_dir = get_job_dir(cfg, int(resume_from_id), ensure=False)
        found_log = _find_ops_log_in_dir(r_dir)
        if found_log is None:
            raise TidyError(f"未找到原中断作业 #{resume_from_id} 的操作日志，无法续跑", status=412)
        # 将旧作业 ops 日志复制到当前作业目录并复用原 run_id，确保续跑后的作业可直接回滚/再续跑/统一撤销沉淀
        dst_log = job_dir / found_log.name
        shutil.copyfile(found_log, dst_log)
        resume_ops_log = str(dst_log)
        try:
            with open(dst_log, "r", encoding="utf-8") as _fp:
                first_ln = _fp.readline().strip()
                if first_ln:
                    resume_run_id = str(json.loads(first_ln).get("run_id") or "")
        except Exception:
            pass
        _emit(f"[续跑模式] 已接管中断日志 {found_log.name}（run_id={resume_run_id or 'auto'}）")
    else:
        conn_dup = connect(cfg.db_path, readonly=True)
        try:
            # 排除本作业自身：检查是否已有其他已完成的 apply
            row_dup = conn_dup.execute(
                "SELECT id FROM tidy_jobs WHERE kind='apply' AND parent_id=? AND id!=? AND state IN ('done','partial') LIMIT 1",
                (int(parent_id), int(job["id"])),
            ).fetchone()
        finally:
            conn_dup.close()
        if row_dup is not None:
            raise TidyError(f"该预览计划已被作业 #{row_dup[0]} 执行过，已拒绝重复执行", status=412)
        age_h = _parse_iso_age_hours(str(parent.get("finished_at") or parent.get("created_at") or ""))
        if age_h > float(cfg.tidy.plan_ttl_hours):
            raise TidyError(f"预览计划已超过 {cfg.tidy.plan_ttl_hours} 小时有效期，请重新预览后再执行", status=412)

    plan_data = json.loads(plan_path.read_text(encoding="utf-8"))
    p115_meta = plan_data.get("p115") or {}
    scan_cid = validate_tidy_cid(p115_meta.get("scan_cid") or parent.get("scan_cid"), field="scan_cid")
    out_cid = validate_tidy_cid(p115_meta.get("out_cid") or scan_cid, field="out_cid")
    if out_cid != scan_cid:
        raise TidyError("当前版本仅允许原地整理（输出目录必须等于源目录）", status=400)

    # 构建计划中合法的待删文件与目录白名单
    allowed_fids: set[str] = set()
    for uo in (plan_data.get("units") or []):
        for op in (uo.get("ops") or []):
            if op.get("fid"):
                allowed_fids.add(str(op["fid"]))
    allowed_dirs = {str(k) for k in (p115_meta.get("scan_dir_map") or {}).keys()}

    eng_cfg = build_engine_config(cfg, parent.get("options") or {}, writeback_override=None)
    want_sink = bool(opts.get("sink", True) and eng_cfg.meta_db_writeback)
    mdb_info = metadb_status(cfg, force=True)
    meta = MetaStore(
        eng_cfg.meta_db_path,
        writeback=bool(want_sink and mdb_info["ready"] and mdb_info["writable"]),
        trust_live_aliases=eng_cfg.trust_live_aliases,
        fp_db_path=eng_cfg.meta_fp_db_path,
        local_db_path=eng_cfg.meta_local_db_path,
        outbox_dir=eng_cfg.meta_outbox_dir,
    )
    api, gate = _build_api(cfg, call_log=job_dir / "p115_calls.log")

    try:
        ancestors = api.get_dir_ancestors(scan_cid)
        # 缓存根治：touched_accum 只保留执行器真实修改过的目录（不再并入祖先链）；
        # 祖先的便宜分页缓存由 DriveService.notify_cloud_changed 自行按祖先失效，永久子树改为原地回放 + 定点对账
        scope_info = inspect_tidy_scope(cfg, scan_cid, ancestors=ancestors)
        if scope_info["blockers"]:
            raise TidyError("; ".join(scope_info["blockers"]), status=403)

        wait_sec = max(120.0, float(cfg.account.lock_wait_seconds or 0.0))
        _hb("lock", 0, 1, "正在获取 115 账号锁…", force=True)
        acct_lock = acquire_lock_with_wait(
            api.user_id,
            wait_seconds=wait_sec,
            busy_exc_cls=AccountLockBusyError,
            label="115 账号锁",
            logger=_emit,
        )
        try:
            prot_cids = collect_protected_cids(cfg)
            guard_fn = make_delete_guard(
                scan_cid=scan_cid,
                out_cid=out_cid,
                protected_cids=prot_cids,
                allowed_file_fids=allowed_fids,
                allowed_dir_cids=allowed_dirs,
            )

            def _on_cloud_change(new_cids: set[str]) -> None:
                touched_accum.update(new_cids)
                _write_touched_cids(job_dir, touched_accum)
                _hb(bump_cloud_seq=True)

            def _sink_unit(unit_payload: dict[str, Any], rid: str) -> None:
                if not meta.writeback:
                    return
                cpath = str(job_dir / f"sink_conflicts_{rid}.jsonl")
                meta.sink_organized_unit(
                    unit_payload,
                    rid,
                    conflict_log_path=cpath,
                )

            res = apply_saved_115_plan(
                str(plan_path),
                api,
                meta_store=meta,
                sink_fn=(_sink_unit if meta.writeback else None),
                dedupe_source=False,
                verify_mode="light",
                resume_ops_log=resume_ops_log,
                report_dir=str(job_dir),
                phase_fn=lambda ph, c, t, m: _hb(ph, c, t, m, force=True),
                cancel_fn=_is_cancelled,
                guard_fn=guard_fn,
                on_cloud_change=_on_cloud_change,
                emit=_emit,
                run_id_override=resume_run_id,
            )
        finally:
            try:
                acct_lock.__exit__(None, None, None)
            except Exception:
                pass

        touched_accum.update(res.get("touched_cids") or [])
        _write_touched_cids(job_dir, touched_accum)
        _hb("done", 1, 1, "执行完成", force=True, bump_cloud_seq=True)

        wb_stats = {
            "writebacks": int(meta.stats.get("writebacks", 0)),
            "sink_sha1": int(meta.stats.get("sink_sha1", 0)),
            "sink_file_names": int(meta.stats.get("sink_file_names", 0)),
            "sink_live_aliases": int(meta.stats.get("sink_live_aliases", 0)),
        }
        did_wb = bool(meta.writeback)
        # 先关闭 MetaStore（触发 WAL 收敛）后再计算离线库稳定指纹
        meta.close()
        after_mdb = metadb_status(cfg, force=True) if did_wb else mdb_info
        final_state = "partial" if int(res.get("errors") or 0) > 0 else "done"
        summary = {
            "done": res.get("done") or {},
            "errors": int(res.get("errors") or 0),
            "empty_rm": int(res.get("empty_rm") or 0),
            "skipped_changed": int(res.get("skipped_changed") or 0),
            "guard_skipped": int(res.get("guard_skipped") or 0),
            "ops_log_file": Path(res.get("ops_log") or "").name if res.get("ops_log") else "",
            **wb_stats,
            "touched_cids": sorted(touched_accum)[:500],
            "touched_all": len(touched_accum) > 500,
            "api_summary": gate.summary_line(),
        }
        _finish(
            final_state,
            summary=summary,
            run_id=str(res.get("run_id") or ""),
            plan_sha256=actual_sha,
            metadb_fp=str(after_mdb.get("fingerprint") or ""),
            phase="done",
        )
        return 0
    finally:
        gate.close()
        meta.close()


def _do_undo_cloud(
    cfg: HubConfig,
    job: dict[str, Any],
    job_dir: Path,
    touched_accum: set[str],
    _hb,
    _finish,
) -> int:
    parent_id = job.get("parent_id")
    if not parent_id:
        raise TidyError("回滚作业缺少对应的执行作业 ID", status=400)
    parent_dir = get_job_dir(cfg, int(parent_id), ensure=False)
    ops_path = _find_ops_log_in_dir(parent_dir)
    if ops_path is None:
        raise TidyError("未找到该次执行的 ops_115 操作日志，无法云端回滚", status=412)

    api, gate = _build_api(cfg, call_log=job_dir / "p115_calls.log")
    try:
        wait_sec = max(120.0, float(cfg.account.lock_wait_seconds or 0.0))
        _hb("lock", 0, 1, "正在获取 115 账号锁…", force=True)
        acct_lock = acquire_lock_with_wait(
            api.user_id,
            wait_seconds=wait_sec,
            busy_exc_cls=AccountLockBusyError,
            label="115 账号锁",
            logger=_emit,
        )
        try:
            _hb("undo", 0, 1, "正在执行 115 云端逆向无损回滚…", force=True)
            stats = undo_115_ops_log(str(ops_path), api, log=_emit)
        finally:
            try:
                acct_lock.__exit__(None, None, None)
            except Exception:
                pass

        touched_accum.update(stats.get("touched_cids") or [])
        if job.get("scan_cid"):
            # 回滚会把条目移回扫描目录本身：仅登记该目录（不再并入其祖先链）
            touched_accum.add(str(job["scan_cid"]))
        _write_touched_cids(job_dir, touched_accum)
        _hb("done", 1, 1, "云端回滚完成", force=True, bump_cloud_seq=True)

        failed_n = int(stats.get("failed") or 0)
        # 若回滚对象为 Emby 合并作业，则同步登记 fs_ops 删除已移回源目录的 Emby STRM
        undo_fs_ops_id: Optional[int] = None
        try:
            c_chk = connect(cfg.db_path, readonly=True)
            try:
                p_rec = tidy_job_get(c_chk, int(parent_id), include_summary=True)
            finally:
                c_chk.close()
            p_opts = dict((p_rec or {}).get("options") or {})
            p_sum = dict((p_rec or {}).get("summary") or {})
            restored_fid_set = {str(x) for x in (stats.get("restored_fids") or []) if str(x)}
            if p_opts.get("task_mode") == "merge" and p_sum.get("mode") == "emby" and restored_fid_set:
                from ..core.db import fs_ops_add

                del_items: list[dict[str, Any]] = []
                seen_df: set[str] = set()
                with open(ops_path, "r", encoding="utf-8") as fp_u:
                    for raw_l in fp_u:
                        raw_l = raw_l.strip()
                        if not raw_l:
                            continue
                        try:
                            rec = json.loads(raw_l)
                        except json.JSONDecodeError:
                            continue
                        if rec.get("phase") == "move" and rec.get("fid") and rec.get("new_pid"):
                            fid_u = str(rec["fid"])
                            if fid_u in restored_fid_set and fid_u not in seen_df:
                                seen_df.add(fid_u)
                                del_items.append({
                                    "fid": fid_u,
                                    "pid": str(rec["new_pid"]),
                                    "name": str(rec.get("new_name") or ""),
                                    "is_dir": False,
                                    "kind": "delete",
                                })
                if del_items:
                    c_fs = connect(cfg.db_path, readonly=False)
                    try:
                        undo_fs_ops_id = fs_ops_add(
                            c_fs,
                            op="delete",
                            uid=str(api.user_id or ""),
                            payload={
                                "source": "merge_undo",
                                "target_mappings": list(p_sum.get("fs_ops_mappings") or []),
                                "confirm_local": len(del_items),
                                "flush_all_emby": True,
                                "items": del_items,
                            },
                            cloud_state="partial" if failed_n > 0 else "done",
                            cloud_detail={"undo_parent_id": int(parent_id), "restored": int(stats.get("restored") or 0)},
                            local_state="queued",
                        )
                    finally:
                        c_fs.close()
        except Exception as exc:
            _emit(f"  [警告] 回滚后登记 STRM 同步联动失败: {exc}")

        c = connect(cfg.db_path, readonly=False)
        try:
            with transaction(c):
                tidy_job_update_parent_undo(
                    c,
                    int(parent_id),
                    undo_state=("cloud_partial" if failed_n > 0 else "cloud_undone"),
                )
        finally:
            c.close()

        summary = {
            **stats,
            "fs_ops_id": undo_fs_ops_id,
            "touched_cids": sorted(touched_accum)[:500],
            "touched_all": len(touched_accum) > 500,
            "api_summary": gate.summary_line(),
        }
        _finish("partial" if failed_n > 0 else "done", summary=summary, phase="done")
        return 0
    finally:
        gate.close()


def _do_undo_writeback(cfg: HubConfig, job: dict[str, Any], _hb, _finish) -> int:
    parent_id = job.get("parent_id")
    if not parent_id:
        raise TidyError("缺少对应的执行作业 ID", status=400)
    conn = connect(cfg.db_path, readonly=True)
    try:
        parent = tidy_job_get(conn, int(parent_id), include_summary=False)
    finally:
        conn.close()
    if parent is None or not parent.get("run_id"):
        raise TidyError("未找到执行记录或该次整理未产生 run_id", status=412)

    mdb_info = metadb_status(cfg, force=True)
    mode, db_path = resolve_active_metadb_path(cfg)
    if mode == "off" or not mdb_info["ready"] or not db_path:
        raise TidyError("当前未启用有效的离线元数据库", status=412)
    if not mdb_info["writable"]:
        raise TidyError("当前离线元数据库为只读状态，无法撤销沉淀", status=412)
    if parent.get("metadb_fp") and mdb_info.get("fingerprint") and parent["metadb_fp"] != mdb_info["fingerprint"]:
        raise TidyError("当前生效的离线库与该次整理写入时的离线库指纹不一致，已拒绝撤销", status=412)

    _hb("undo_wb", 0, 1, f"正在按 run_id={parent['run_id']} 撤销本机叠加层回写与沉淀…", force=True)
    meta = open_active_metastore(cfg, writeback=True)
    if meta is None:
        raise TidyError("无法打开当前离线元数据库", status=500)
    try:
        st = meta.undo_writeback(str(parent["run_id"]))
    finally:
        meta.close()
    invalidate_metadb_status_cache()
    if st.get("error"):
        raise TidyError(f"撤销离线库沉淀失败: {st['error']}", status=500)
    _emit(f"[撤销离线库沉淀完成] run_id={parent['run_id']} | {st}")

    c = connect(cfg.db_path, readonly=False)
    try:
        with transaction(c):
            tidy_job_update_parent_undo(c, int(parent_id), wb_state="wb_undone")
    finally:
        c.close()

    _finish("done", summary=st, run_id=str(parent["run_id"]), phase="done")
    return 0


def _do_metadb_import(cfg: HubConfig, job: dict[str, Any], _hb, _is_cancelled, _finish) -> int:
    opts = dict(job.get("options") or {})
    url = str(opts.get("url") or "").strip()
    if not url:
        raise TidyError("缺少远程导入 URL", status=400)
    res = import_metadb_from_url(
        cfg,
        job_id=int(job["id"]),
        url=url,
        expected_sha256=str(opts.get("sha256") or ""),
        use_proxy=bool(opts.get("use_proxy", False)),
        progress_fn=lambda ph, c, t, spd, m: _hb(ph, c, t, m, speed=spd),
        cancel_fn=_is_cancelled,
        log=_emit,
    )
    store = ConfigStore(cfg.config_path)
    role = str(res.get("dataset_role") or "")
    patch: dict[str, Any] = {"mode": "managed"}
    if role == ROLE_PUBLIC_FP:
        patch["managed_fp_file"] = res["managed_file"]
    else:
        patch["managed_file"] = res["managed_file"]
    store.update_tidy_metadb(patch)
    _emit(f"[在线导入完成] 已原子切换公开数据集 ({role or 'public_meta'}) -> {res['managed_file']}")
    _finish(
        "done",
        summary={
            "managed_file": res["managed_file"],
            "dataset_role": role,
            "format": res["format"],
            "download_bytes": res["download_bytes"],
            "sha256": res["sha256"],
            "counts": (res.get("stats") or {}).get("counts") or {},
            "schema": (res.get("stats") or {}).get("schema") or "",
            "config_switched": True,
        },
        phase="done",
    )
    return 0


def _do_metadb_adopt(cfg: HubConfig, job: dict[str, Any], _hb, _finish) -> int:
    opts = dict(job.get("options") or {})
    name = str(opts.get("name") or "").strip()
    _hb("verify", 0, 1, f"正在校验并审计 inbox/{name} …", force=True)
    fname, role, stats = adopt_inbox_file(
        cfg,
        name,
        log=_emit,
    )
    store = ConfigStore(cfg.config_path)
    patch: dict[str, Any] = {"mode": "managed"}
    if role == ROLE_PUBLIC_FP:
        patch["managed_fp_file"] = fname
    else:
        patch["managed_file"] = fname
    store.update_tidy_metadb(patch)
    _emit(f"[inbox 识别完成] 已切换公开数据集 ({role}) -> {fname}")
    _finish(
        "done",
        summary={
            "managed_file": fname,
            "dataset_role": role,
            "counts": stats.get("counts") or {},
            "schema": stats.get("schema") or "",
            "config_switched": True,
        },
        phase="done",
    )
    return 0


def _do_merge_preview(cfg: HubConfig, job: dict[str, Any], job_dir: Path, _hb, _is_cancelled, _finish) -> int:
    opts = dict(job.get("options") or {})
    scan_cid = validate_tidy_cid(job.get("scan_cid"), field="scan_cid")
    eff_cfg = resolve_effective_merge_config(cfg, opts)
    api, gate = _build_api(cfg, call_log=job_dir / "p115_calls.log")
    try:
        _hb("scope", 0, 1, "正在核验源目录与目标路由防环护栏…", force=True)
        opt_anc = [
            (str(pair[0]), str(pair[1]))
            for pair in (opts.get("scan_ancestors") or ())
            if isinstance(pair, (list, tuple)) and len(pair) >= 2
        ]
        cached_hit = (
            None
            if opts.get("force_refresh")
            else try_load_cached_tree_snapshot(
                cfg,
                scan_cid,
                ancestors=opt_anc,
                user_id=str(getattr(api, "user_id", "") or ""),
                job_dir=job_dir,
                emit=_emit,
            )
        )
        if cached_hit is not None:
            preloaded_snap, ancestors, _ = cached_hit
            if not ancestors:
                ancestors = opt_anc or api.get_dir_ancestors(scan_cid)
        else:
            preloaded_snap = None
            ancestors = api.get_dir_ancestors(scan_cid)

        custom_anc = None
        if eff_cfg["mode"] == "folder" and eff_cfg.get("custom_folder_cid"):
            custom_anc = api.get_dir_ancestors(str(eff_cfg["custom_folder_cid"]))
        scope_info = inspect_merge_scope(
            cfg,
            scan_cid,
            scan_ancestors=ancestors,
            eff_cfg=eff_cfg,
            custom_target_ancestors=custom_anc,
        )
        if scope_info["blockers"]:
            raise TidyError("; ".join(scope_info["blockers"]), status=403)
        if _is_cancelled():
            raise MergeCancelledError("合并预览已取消")

        res = build_merge_preview_plan(
            cfg,
            api,
            scan_cid,
            eff_cfg,
            job_dir,
            ancestors=ancestors,
            preloaded_snapshot=preloaded_snap,
            single_kind_override=str(opts.get("single_kind") or ""),
            single_cat_override=str(opts.get("single_cat") or ""),
            progress_fn=lambda ph, c, t, m: _hb(ph, c, t, m),
            cancel_fn=_is_cancelled,
            emit=_emit,
        )
        if int(res.get("total_ops") or 0) > cfg.tidy.max_ops_per_job:
            raise TidyError(
                f"本次合并规划操作数 ({res['total_ops']:,}) 超过单次安全上限 ({cfg.tidy.max_ops_per_job:,})，请分目录分批合并",
                status=413,
            )
        summary = {
            **res,
            "scope": scope_info["scan"],
            "scope_warnings": scope_info["warnings"],
            "api_summary": gate.summary_line(),
        }
        _finish(
            "done",
            summary=summary,
            run_id=str(res.get("run_id") or ""),
            plan_sha256=str(res.get("plan_sha256") or ""),
            phase="done",
        )
        return 0
    finally:
        gate.close()


def _do_merge_apply(
    cfg: HubConfig,
    job: dict[str, Any],
    job_dir: Path,
    touched_accum: set[str],
    _hb,
    _is_cancelled,
    _finish,
) -> int:
    parent_id = job.get("parent_id")
    if not parent_id:
        raise TidyError("合并执行作业缺少对应的预览作业 ID", status=400)
    opts = dict(job.get("options") or {})

    conn = connect(cfg.db_path, readonly=True)
    try:
        parent = tidy_job_get(conn, int(parent_id), include_summary=True)
    finally:
        conn.close()
    if parent is None or parent["kind"] != "preview" or parent["state"] != "done":
        raise TidyError("未找到已完成的合并预览作业，请重新生成预览计划", status=412)

    parent_dir = get_job_dir(cfg, int(parent_id), ensure=False)
    plan_path = parent_dir / "plan_merge.json"
    if not plan_path.is_file():
        raise TidyError("合并预览计划文件已不存在，请重新预览", status=412)

    actual_sha = _sha256_file(plan_path)
    expected_sha = str(job.get("plan_sha256") or parent.get("plan_sha256") or "").strip()
    if not expected_sha or actual_sha != expected_sha:
        raise TidyError("合并预览计划文件校验和缺失或已变更，已拒绝执行，请重新预览", status=412)

    resume_from_id = opts.get("resume_from_job_id")
    resume_ops_log = ""
    resume_run_id = ""
    if resume_from_id:
        r_dir = get_job_dir(cfg, int(resume_from_id), ensure=False)
        found_log = _find_ops_log_in_dir(r_dir)
        if found_log is None:
            raise TidyError(f"未找到原中断合并作业 #{resume_from_id} 的操作日志，无法续跑", status=412)
        dst_log = job_dir / found_log.name
        shutil.copyfile(found_log, dst_log)
        resume_ops_log = str(dst_log)
        try:
            with open(dst_log, "r", encoding="utf-8") as _fp:
                first_ln = _fp.readline().strip()
                if first_ln:
                    resume_run_id = str(json.loads(first_ln).get("run_id") or "")
        except Exception:
            pass
        _emit(f"[合并续跑] 已接管中断日志 {found_log.name}（run_id={resume_run_id or 'auto'}）")
    else:
        conn_dup = connect(cfg.db_path, readonly=True)
        try:
            row_dup = conn_dup.execute(
                "SELECT id FROM tidy_jobs WHERE kind='apply' AND parent_id=? AND id!=? AND state IN ('done','partial') LIMIT 1",
                (int(parent_id), int(job["id"])),
            ).fetchone()
        finally:
            conn_dup.close()
        if row_dup is not None:
            raise TidyError(f"该合并预览计划已被作业 #{row_dup[0]} 执行过，已拒绝重复执行", status=412)
        age_h = _parse_iso_age_hours(str(parent.get("finished_at") or parent.get("created_at") or ""))
        if age_h > float(cfg.tidy.plan_ttl_hours):
            raise TidyError(f"合并预览计划已超过 {cfg.tidy.plan_ttl_hours} 小时有效期，请重新预览后再执行", status=412)

    plan_data = json.loads(plan_path.read_text(encoding="utf-8"))
    scan_cid = validate_tidy_cid(plan_data.get("scan_cid") or parent.get("scan_cid"), field="scan_cid")
    plan_opts = dict(plan_data.get("options") or {})
    eff_cfg = resolve_effective_merge_config(cfg, plan_opts)

    # 构建计划白名单（严禁删除计划外文件与受保护目录/目标根）
    allowed_fids: set[str] = set()
    allowed_dirs: set[str] = {str(k) for k in (plan_data.get("src_dir_map") or {}).keys()}
    for it in (plan_data.get("items") or []):
        for od in (it.get("old_delete_ops") or []):
            if od.get("fid"):
                allowed_fids.add(str(od["fid"]))
        for sd in (it.get("src_delete_ops") or []):
            if sd.get("fid"):
                allowed_fids.add(str(sd["fid"]))
        for pd in (it.get("old_prune_dirs") or []):
            if pd.get("cid"):
                allowed_dirs.add(str(pd["cid"]))

    target_root_cids = {
        str(v.get("cloud_cid") or "").strip()
        for v in (plan_data.get("target_roots") or {}).values()
        if str(v.get("cloud_cid") or "").strip()
    }
    prot_cids = collect_protected_cids(cfg) | target_root_cids
    allowed_dirs.discard(scan_cid)
    allowed_dirs -= prot_cids

    eng_cfg = build_engine_config(cfg, {}, writeback_override=None)
    want_sink = bool(opts.get("sink_metadb", plan_opts.get("sink_metadb", True)) and eng_cfg.meta_db_writeback)
    mdb_info = metadb_status(cfg, force=True)
    meta = MetaStore(
        eng_cfg.meta_db_path,
        writeback=bool(want_sink and mdb_info["ready"] and mdb_info["writable"]),
        trust_live_aliases=eng_cfg.trust_live_aliases,
        fp_db_path=eng_cfg.meta_fp_db_path,
        local_db_path=eng_cfg.meta_local_db_path,
        outbox_dir=eng_cfg.meta_outbox_dir,
    )
    api, gate = _build_api(cfg, call_log=job_dir / "p115_calls.log")

    try:
        ancestors = api.get_dir_ancestors(scan_cid)
        # 缓存根治：不再把源与自定义目标的祖先链并入 touched_accum，只保留执行器真实写入过的目录
        custom_anc = None
        if eff_cfg["mode"] == "folder" and eff_cfg.get("custom_folder_cid"):
            custom_anc = api.get_dir_ancestors(str(eff_cfg["custom_folder_cid"]))
        scope_info = inspect_merge_scope(
            cfg,
            scan_cid,
            scan_ancestors=ancestors,
            eff_cfg=eff_cfg,
            custom_target_ancestors=custom_anc,
        )
        if scope_info["blockers"]:
            raise TidyError("; ".join(scope_info["blockers"]), status=403)

        wait_sec = max(120.0, float(cfg.account.lock_wait_seconds or 0.0))
        _hb("lock", 0, 1, "正在获取 115 账号锁…", force=True)
        acct_lock = acquire_lock_with_wait(
            api.user_id,
            wait_seconds=wait_sec,
            busy_exc_cls=AccountLockBusyError,
            label="115 账号锁",
            logger=_emit,
        )
        try:
            guard_fn = make_delete_guard(
                scan_cid=scan_cid,
                out_cid=str(eff_cfg.get("custom_folder_cid") or scan_cid),
                protected_cids=prot_cids,
                allowed_file_fids=allowed_fids,
                allowed_dir_cids=allowed_dirs,
            )

            def _on_cloud_change(new_cids: set[str]) -> None:
                touched_accum.update(new_cids)
                _write_touched_cids(job_dir, touched_accum)
                _hb(bump_cloud_seq=True)

            res = apply_saved_merge_plan(
                cfg,
                str(plan_path),
                api,
                job_id=int(job["id"]),
                report_dir=str(job_dir),
                meta_store=meta,
                sink_metadb=bool(meta.writeback),
                resume_ops_log=resume_ops_log,
                run_id_override=resume_run_id,
                phase_fn=lambda ph, c, t, m: _hb(ph, c, t, m, force=True),
                cancel_fn=_is_cancelled,
                guard_fn=guard_fn,
                on_cloud_change=_on_cloud_change,
                emit=_emit,
            )
        finally:
            try:
                acct_lock.__exit__(None, None, None)
            except Exception:
                pass

        touched_accum.update(res.get("touched_cids") or [])
        _write_touched_cids(job_dir, touched_accum)
        _hb("done", 1, 1, "合并执行完成", force=True, bump_cloud_seq=True)

        wb_stats = {
            "writebacks": int(meta.stats.get("writebacks", 0)),
            "sink_sha1": int(meta.stats.get("sink_sha1", 0)),
            "sink_file_names": int(meta.stats.get("sink_file_names", 0)),
            "sink_live_aliases": int(meta.stats.get("sink_live_aliases", 0)),
        }
        did_wb = bool(meta.writeback)
        meta.close()
        after_mdb = metadb_status(cfg, force=True) if did_wb else mdb_info
        final_state = "partial" if int(res.get("errors") or 0) > 0 else "done"
        summary = {
            **res,
            "ops_log_file": Path(res.get("ops_log") or "").name if res.get("ops_log") else "",
            **wb_stats,
            "touched_cids": sorted(touched_accum)[:500],
            "touched_all": len(touched_accum) > 500,
            "api_summary": gate.summary_line(),
        }
        summary.pop("ops_log", None)
        _finish(
            final_state,
            summary=summary,
            run_id=str(res.get("run_id") or ""),
            plan_sha256=actual_sha,
            metadb_fp=str(after_mdb.get("fingerprint") or ""),
            phase="done",
        )
        return 0
    finally:
        gate.close()
        meta.close()


def _do_metadb_verify(cfg: HubConfig, _hb, _finish) -> int:
    mode, db_path = resolve_active_metadb_path(cfg)
    if mode == "off" or not db_path:
        raise TidyError("当前未启用离线元数据库", status=400)
    _hb("verify", 0, 1, f"正在执行 PRAGMA quick_check ({Path(db_path).name})…", force=True)
    stats = verify_sqlite_file(db_path, run_quick_check=True, require_no_triggers=True)
    invalidate_metadb_status_cache()
    _emit(f"[离线库体检通过] {stats['schema']} | 作品 {stats['counts']['master']:,} | SHA-1 {stats['counts']['sha1']:,}")
    _finish("done", summary=stats, metadb_fp=str(stats.get("fingerprint") or ""), phase="done")
    return 0
