# -*- coding: utf-8 -*-
"""
云盘面板写操作 → 本地目录树 / STRM / Emby 实时闭环联动引擎（运行在独立短生命周期子进程 `hub115 drive-apply`）。

关键设计：
  - 将面板的 rename / move / delete / mkdir 操作合成为等价 LifeEvent（update_time=now 避免被 _skip_by_snapshot 跳过），
    直接复用 TreeIndex + apply_trees_locked(scopes) + save_tree_cache，零重复代码、与 115 生活事件 100% 天然幂等；
  - 严格遵守全局锁序 A -> W：本模块先持 W 锁落盘本地 STRM 与 tree_cache（不改动 life_cursor），释放 W 后按 A -> W 补拉字幕，
    最后无锁立即 flush EmbyQueue；
  - 删除类操作先 dry_run 核对计划删除数 <= 用户确认数 + 5%（含容差 10），超限自动 held 保护防误删；
  - 从外部非 Emby 目录移入目录时自动登记 life_pending_pull(subtree) 交由 LifeEngine 补拉子树。
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Optional

from api115.life import LifeEvent

from ..core.config import HubConfig
from ..core.db import (
    connect,
    finish_sync_run,
    fs_ops_cleanup,
    fs_ops_finish,
    fs_ops_list_pending,
    fs_ops_mark_applying,
    life_get_state,
    life_set_state,
    lookup_master_owners,
    pull_enqueue,
)
from ..core.locks import WriteLockBusyError, hub_write_lock
from ..sync import apply_trees_locked, load_candidate_trees, run_subtitle_stage
from ..sync.emby import EmbyQueue
from ..sync.lifeapply import PullRequest, TreeIndex
from ..sync.planner import PlanScope
from ..sync.remote import peek_tree_cache_meta, save_tree_cache

LogFn = Callable[[str], None]


def _synthesize_events(op_kind: str, payload: Mapping[str, Any], now_ts: int) -> list[LifeEvent]:
    """将 fs_ops 单条持久化载荷合成为等价 LifeEvent 序列（id=0，update_time=now_ts）。"""
    items = payload.get("items") or []
    out: list[LifeEvent] = []
    for it in items:
        if not isinstance(it, Mapping):
            continue
        fid = str(it.get("fid") or "").strip()
        if not fid:
            continue
        is_dir = bool(it.get("is_dir"))
        pid = str(it.get("pid") or "0").strip() or "0"
        new_pid = str(it.get("new_pid") or pid or "0").strip() or "0"
        name = str(it.get("name") or "")
        new_name = str(it.get("new_name") or name)
        sha1 = str(it.get("sha1") or "").strip().upper()
        size = max(0, int(it.get("size") or 0))
        pc = str(it.get("pickcode") or "").strip()

        if op_kind == "rename":
            et = 20 if is_dir else 24
            out.append(
                LifeEvent(
                    id=0, type=et, file_id=fid, parent_id=pid,
                    name=new_name, sha1=sha1, size=size, pickcode=pc,
                    update_time=now_ts, is_dir_hint=is_dir,
                )
            )
        elif op_kind == "move":
            out.append(
                LifeEvent(
                    id=0, type=6, file_id=fid, parent_id=new_pid,
                    name=name, sha1=sha1, size=size, pickcode=pc,
                    update_time=now_ts, is_dir_hint=is_dir,
                )
            )
        elif op_kind == "delete":
            out.append(
                LifeEvent(
                    id=0, type=22, file_id=fid, parent_id=pid,
                    name=name, sha1=sha1, size=size, pickcode=pc,
                    update_time=now_ts, is_dir_hint=is_dir,
                )
            )
        elif op_kind == "mkdir":
            out.append(
                LifeEvent(
                    id=0, type=17, file_id=fid, parent_id=new_pid,
                    name=new_name, sha1="", size=0, pickcode=pc,
                    update_time=now_ts, is_dir_hint=True,
                )
            )
        elif op_kind == "upload":
            kind = str(it.get("kind") or ("dir" if is_dir else "file")).strip().lower()
            if kind == "delete":
                out.append(
                    LifeEvent(
                        id=0, type=22, file_id=fid, parent_id=pid,
                        name=name, sha1=sha1, size=size, pickcode=pc,
                        update_time=now_ts, is_dir_hint=is_dir,
                    )
                )
            elif kind == "dir":
                out.append(
                    LifeEvent(
                        id=0, type=17, file_id=fid, parent_id=new_pid,
                        name=new_name, sha1="", size=0, pickcode=pc,
                        update_time=now_ts, is_dir_hint=True,
                    )
                )
            else:
                out.append(
                    LifeEvent(
                        id=0, type=2, file_id=fid, parent_id=new_pid,
                        name=new_name, sha1=sha1, size=size, pickcode=pc,
                        update_time=now_ts, is_dir_hint=False,
                    )
                )
    return out


def _collect_candidate_mappings(
    conn: sqlite3.Connection,
    cfg: HubConfig,
    payload: Mapping[str, Any],
) -> tuple[set[str], list[str]]:
    """
    结合面板写操作记录的 target_mappings 与 SQLite 主键反查，找出所有可能受影响的已启用映射。
    返回 (candidate_mapping_names, missing_baseline_mappings)。
    """
    enabled_by_name = {m.name: m for m in cfg.mappings if m.enabled}
    cand: set[str] = set()
    for nm in (payload.get("target_mappings") or []):
        if str(nm) in enabled_by_name:
            cand.add(str(nm))

    fids: list[str] = []
    cids: set[str] = set()
    dst_top = str(payload.get("dst_cid") or "").strip()
    if dst_top and dst_top != "0":
        cids.add(dst_top)
    for it in (payload.get("items") or []):
        if not isinstance(it, Mapping):
            continue
        fid = str(it.get("fid") or "").strip()
        pid = str(it.get("pid") or "").strip()
        npid = str(it.get("new_pid") or "").strip()
        if fid:
            fids.append(fid)
            if it.get("is_dir") or str(it.get("kind") or "").strip().lower() == "dir":
                cids.add(fid)
        if pid and pid != "0":
            cids.add(pid)
        if npid and npid != "0":
            cids.add(npid)

    fid_owners, cid_owners = lookup_master_owners(conn, fids=fids, cids=sorted(cids))
    for nm in (*fid_owners.values(), *cid_owners.values()):
        if nm in enabled_by_name:
            cand.add(nm)

    # 校验候选映射是否已建立本地基线（tree_cache 或 master_files）
    ready: set[str] = set()
    no_base: list[str] = []
    for nm in sorted(cand):
        meta = peek_tree_cache_meta(cfg, nm)
        if meta is not None and meta.get("scan_cid"):
            ready.add(nm)
            continue
        row = conn.execute(
            "SELECT m.id FROM mappings m JOIN master_files f ON f.mapping_id = m.id WHERE m.name = ? LIMIT 1",
            (nm,),
        ).fetchone()
        if row is not None:
            ready.add(nm)
        else:
            no_base.append(nm)
    return ready, no_base


def apply_pending_fs_ops(cfg: HubConfig, *, logger: Optional[LogFn] = None) -> dict[str, Any]:
    """
    消费 fs_ops 表中所有 queued / applying 记录，完成本地 STRM 落盘、tree_cache 写穿与 Emby 立即刷新。
    返回统计摘要 {processed, applied, held, needs_sync, failed, emby_sent, exit_code}。
    """
    summary: dict[str, Any] = {
        "processed": 0,
        "applied": 0,
        "held": 0,
        "needs_sync": 0,
        "failed": 0,
        "emby_sent": 0,
        "exit_code": 0,
    }
    if not cfg.db_path.is_file():
        return summary

    conn = connect(cfg.db_path, readonly=False)
    all_pending_subs: list[tuple[int, list[tuple[Any, int, Any, Any, int]]]] = []
    any_emby_enqueued = False
    try:
        try:
            with hub_write_lock(cfg, wait_seconds=30.0, logger=logger):
                pending_ops = fs_ops_list_pending(conn, limit=50)
                if not pending_ops:
                    return summary
                st = life_get_state(conn)
                cur_applied_id = int(st.get("applied_id") or 0)
                enabled_by_name = {m.name: m for m in cfg.mappings if m.enabled}

                for op_row in pending_ops:
                    op_id = int(op_row["id"])
                    op_kind = str(op_row["op"])
                    payload = op_row["payload"] if isinstance(op_row["payload"], Mapping) else {}
                    summary["processed"] += 1
                    if int(op_row.get("attempts") or 0) >= 3:
                        fs_ops_finish(
                            conn,
                            op_id,
                            local_state="failed",
                            local_detail={"error": "连续 3 次联动未完成（可能进程中断），已交由夜间全量对账兜底"},
                        )
                        summary["failed"] += 1
                        continue
                    fs_ops_mark_applying(conn, op_id)

                    try:
                        cand_names, no_base = _collect_candidate_mappings(conn, cfg, payload)
                        if not cand_names:
                            if no_base:
                                fs_ops_finish(
                                    conn,
                                    op_id,
                                    local_state="needs_sync",
                                    local_detail={"message": f"映射 {', '.join(no_base)} 尚未完成首次同步，请先执行同步"},
                                    mappings=no_base,
                                )
                                summary["needs_sync"] += 1
                            else:
                                fs_ops_finish(
                                    conn,
                                    op_id,
                                    local_state="skipped_outside",
                                    local_detail={"message": "操作不在已启用 Emby 映射范围内"},
                                )
                            continue

                        # 115 batch_copy 不返回新文件 ID：受控目标目录转为 life_pending_pull 排队补拉，未开 life 则提示手动同步
                        if op_kind == "copy":
                            dst_c = str(payload.get("dst_cid") or "").strip()
                            has_dirs = bool(payload.get("has_dirs"))
                            if dst_c and cfg.life.enabled:
                                pull_kind = "subtree" if has_dirs else "relist"
                                pull_enqueue(conn, dst_c, kind=pull_kind, reason="panel_copy", event_id=0, delay_sec=5)
                                fs_ops_finish(
                                    conn,
                                    op_id,
                                    local_state="applied",
                                    local_detail={"pulls": 1, "dst_cid": dst_c, "kind": pull_kind},
                                    mappings=sorted(cand_names),
                                )
                                summary["applied"] += 1
                                if logger:
                                    logger(
                                        f"[hub115-drive] op#{op_id} (copy) 已登记受控目录 {dst_c} ({pull_kind}) 补拉联动"
                                    )
                            else:
                                fs_ops_finish(
                                    conn,
                                    op_id,
                                    local_state="needs_sync",
                                    local_detail={
                                        "message": "云端复制已受理；因未启用生活事件实时增量，请手动触发同步或等待夜间全量对账"
                                    },
                                    mappings=sorted(cand_names),
                                )
                                summary["needs_sync"] += 1
                            continue

                        loaded_trees, db_snapshots, rebuilt_from_db, catchup_scopes, catchup_pulls = load_candidate_trees(
                            conn,
                            cfg,
                            sorted(cand_names),
                            cur_applied_id=cur_applied_id,
                            logger=logger,
                        )
                        if not loaded_trees:
                            fs_ops_finish(
                                conn,
                                op_id,
                                local_state="needs_sync",
                                local_detail={"message": "无法加载本地目录树基线，请先执行一次全量同步"},
                                mappings=sorted(cand_names),
                            )
                            summary["needs_sync"] += 1
                            continue

                        now_ts = int(time.time())
                        events = _synthesize_events(op_kind, payload, now_ts)
                        idx = TreeIndex(loaded_trees, cfg)
                        new_pulls: list[PullRequest] = list(catchup_pulls)
                        for ev in events:
                            out = idx.apply_event(ev)
                            if out.pulls:
                                new_pulls.extend(out.pulls)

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
                        detail_counts = {"create": 0, "rewrite": 0, "move": 0, "delete": 0, "pulls": 0}
                        any_held = False
                        any_err = False
                        failed_maps: set[str] = set()

                        if touched_names:
                            touched_mcfgs = [enabled_by_name[nm] for nm in touched_names if nm in enabled_by_name]
                            # 涉及删除时先 dry-run 核对计划删除数是否符合用户确认上限，防意外大删
                            confirm_local = max(0, int(payload.get("confirm_local") or 0))
                            eff_force_delete = False
                            if op_kind in ("delete", "move") and confirm_local > 0:
                                _, dry_reps, _, _, _, _ = apply_trees_locked(
                                    cfg,
                                    conn,
                                    touched_mcfgs,
                                    loaded_trees,
                                    scopes=scopes,
                                    db_snapshots=db_snapshots,
                                    dry_run=True,
                                    force_delete=True,
                                    trigger="panel",
                                    logger=None,
                                )
                                planned_del = sum(
                                    int(r.result.stats.get("delete", 0))
                                    for r in dry_reps
                                    if r.result is not None
                                )
                                allowed_max = max(confirm_local + 10, int(confirm_local * 1.05))
                                if planned_del <= allowed_max:
                                    eff_force_delete = True
                                elif logger:
                                    logger(
                                        f"[hub115-drive] op#{op_id} 计划删除 {planned_del} 个 STRM 超出用户确认数 "
                                        f"{confirm_local}（允许上限 {allowed_max}），已回退熔断保护"
                                    )

                            run_id, reps, sub_tasks, _, tripped_now, partial_now = apply_trees_locked(
                                cfg,
                                conn,
                                touched_mcfgs,
                                loaded_trees,
                                scopes=scopes,
                                db_snapshots=db_snapshots,
                                dry_run=False,
                                force_delete=eff_force_delete,
                                trigger="panel",
                                logger=logger,
                            )
                            any_emby_enqueued = True
                            stats_summary: dict[str, Any] = {}
                            for r in reps:
                                if r.aborted or r.result is None or r.result.errors:
                                    failed_maps.add(r.name)
                                    any_err = True
                                    stats_summary[r.name] = {"errors": r.result.errors if r.result else [r.abort_reason]}
                                    continue
                                st_c = r.result.stats
                                detail_counts["create"] += int(st_c.get("create", 0))
                                detail_counts["rewrite"] += int(st_c.get("rewrite", 0))
                                detail_counts["move"] += int(st_c.get("move", 0)) + int(st_c.get("move_dir", 0))
                                detail_counts["delete"] += int(st_c.get("delete", 0))
                                stats_summary[r.name] = dict(st_c)
                                if r.plan is not None and r.plan.delete_held:
                                    any_held = True

                            if sub_tasks:
                                all_pending_subs.append((run_id or 0, sub_tasks))
                            elif run_id is not None:
                                finish_sync_run(
                                    conn,
                                    run_id,
                                    status="tripped" if tripped_now else ("partial" if partial_now else "ok"),
                                    stats=stats_summary,
                                    api_calls=0,
                                )

                        # 写穿 tree_cache v2（不推进 life_cursor / tree_life_id，保证生活事件游标完全不受干扰）
                        for nm, tree in loaded_trees.items():
                            if nm in failed_maps:
                                continue
                            if nm in scopes or nm in rebuilt_from_db:
                                if not save_tree_cache(cfg, tree, logger=logger):
                                    any_err = True

                        # 登记新补拉请求（例如从外部移入受控目录的子树）
                        dedup_pulls: dict[str, PullRequest] = {}
                        for pr in new_pulls:
                            prev = dedup_pulls.get(pr.cid)
                            if prev is None or (prev.kind == "relist" and pr.kind == "subtree"):
                                dedup_pulls[pr.cid] = pr
                        for pr in dedup_pulls.values():
                            pull_enqueue(conn, pr.cid, kind=pr.kind, reason=pr.reason, event_id=0, delay_sec=pr.delay_sec)
                        detail_counts["pulls"] = len(dedup_pulls)

                        if rebuilt_from_db and cfg.life.enabled:
                            life_set_state(conn, needs_full=1)

                        if any_err:
                            fs_ops_finish(conn, op_id, local_state="failed", local_detail=detail_counts, mappings=touched_names)
                            summary["failed"] += 1
                            summary["exit_code"] = max(summary["exit_code"], 4)
                        elif any_held:
                            fs_ops_finish(conn, op_id, local_state="held", local_detail=detail_counts, mappings=touched_names)
                            summary["held"] += 1
                            summary["exit_code"] = max(summary["exit_code"], 3)
                        else:
                            fs_ops_finish(conn, op_id, local_state="applied", local_detail=detail_counts, mappings=touched_names)
                            summary["applied"] += 1
                            if logger:
                                logger(
                                    f"[hub115-drive] op#{op_id} ({op_kind}) 本地联动完成: "
                                    f"STRM(+{detail_counts['create']}/~{detail_counts['rewrite']}/->{detail_counts['move']}/-{detail_counts['delete']}) "
                                    f"pulls={detail_counts['pulls']}"
                                )
                    except Exception as exc:
                        if logger:
                            logger(f"[hub115-drive] op#{op_id} ({op_kind}) 联动失败: {type(exc).__name__}: {exc}")
                        fs_ops_finish(
                            conn,
                            op_id,
                            local_state="failed",
                            local_detail={"error": f"{type(exc).__name__}: {exc}"[:400]},
                        )
                        summary["failed"] += 1
                        summary["exit_code"] = max(summary["exit_code"], 4)

                fs_ops_cleanup(conn, keep_days=30)
        except WriteLockBusyError as exc:
            if logger:
                logger(f"[hub115-drive] 本地写锁被占用，稍后重试: {exc}")
            summary["exit_code"] = 75
            return summary

        # W 锁释放后，若有待拉外挂字幕按 A -> W 补齐
        for run_id_s, sub_tasks in all_pending_subs:
            run_subtitle_stage(
                conn,
                cfg,
                sub_tasks,
                run_id=run_id_s,
                wait_seconds=5.0,
                max_calls=cfg.life.budget_per_tick,
                log_prefix="[hub115-drive]",
                logger=logger,
            )

        # W 与 A 均释放后，用户主动面板操作立即刷新 Emby
        if any_emby_enqueued and cfg.emby.enabled:
            emby_q = EmbyQueue(
                cfg.emby,
                delay_seconds=cfg.life.emby_delay,
                max_items=cfg.life.emby_max_items,
                logger=logger,
            )
            _, sent, _ = emby_q.flush(conn, force=True, single_batch=True)
            summary["emby_sent"] = sent

        return summary
    finally:
        conn.close()


__all__ = ["apply_pending_fs_ops"]
