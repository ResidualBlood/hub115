# -*- coding: utf-8 -*-
"""
hub115 同步子系统编排入口（run_sync / apply_trees_locked / catch_up_single_tree）。

锁与一致性铁律（全局严格顺序 L -> A -> W，绝不死锁；L 见 life_singleton_lock，落盘同步全程持有）：
  - A（账号锁）  : SyncSession（仅在确实需要联网拉树或下载外挂字幕时持有）；
  - W（本地写锁）: hub_write_lock（保护 tree_cache 读取/前滚 -> plan -> STRM 落盘 -> DB 提交 -> tree_cache 写穿）；
  - 缓存加速模式：全本地操作在 W 锁内完成，严格串行于生活事件增量，绝不回滚增量改动；
  - 强制拉取模式：先持 A 拉取远端快照（暂不覆盖旧 tree_cache），释放 A 后持 W 做前滚/规划/落盘，
    仅当未触发删除熔断（或显式 force_delete）时才落盘替换 tree_cache v2；
  - 字幕阶段：释放 W 后若存在待拉字幕，按 A -> W 顺序限速下载并入队 Emby；
  - Emby 刷新：释放 A 与 W 后通过持久化 EmbyQueue 精准提交。
"""

from __future__ import annotations

import sqlite3
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, nullcontext
from dataclasses import dataclass, field
from typing import Any, Optional

from api115 import BatchFatalError, BudgetExceededError, parse_115_target

from ..core.config import ConfigError, HubConfig, MappingCfg
from ..core.db import (
    MappingRow,
    connect,
    create_sync_run,
    ensure_mapping_row,
    finish_sync_run,
    life_get_state,
    life_load_replay,
    life_set_state,
    load_mapping_dirs,
    load_mapping_files,
    load_mapping_row,
    mapping_set_held,
    mapping_set_life_cursor,
    mapping_set_life_flag,
    mark_mapping_synced,
    pull_drop_held,
    pull_enqueue,
)
from ..core.locks import AccountLockBusyError, WriteLockBusyError, hub_write_lock, life_singleton_lock
from .emby import EmbyQueue
from .executor import ExecResult, execute_metadata, execute_plan, execute_subtitles
from .lifeapply import SNAPSHOT_SKEW_SECONDS, PullRequest, TreeIndex, row_to_life_event
from .planner import PlanScope, RealDiskProbe, SyncPlan, plan_mapping
from .remote import (
    MappingAbortError,
    RemoteTree,
    SyncSession,
    _peek_cookie_uid,
    build_tree_from_db,
    load_remote_tree,
    load_tree_cache,
    tree_cache_naming_mismatched,
    peek_tree_cache_meta,
    prune_cached_meta,
    save_tree_cache,
    tree_cache_uid_mismatched,
    validate_remote_overlaps,
)

LogFn = Callable[[str], None]


@dataclass
class MappingReport:
    name: str
    aborted: bool = False
    abort_reason: str = ""
    plan: Optional[SyncPlan] = None
    result: Optional[ExecResult] = None


@dataclass
class SyncRunReport:
    dry_run: bool
    run_id: Optional[int]
    api_summary: str
    api_calls: int
    exit_code: int
    mappings: list[MappingReport] = field(default_factory=list)
    emby_status: str = "disabled"
    emby_sent: int = 0
    emby_preview_paths: list[tuple[str, str]] = field(default_factory=list)
    fatal_error: str = ""


def _select_mappings(cfg: HubConfig, names: Optional[Sequence[str]]) -> list[MappingCfg]:
    if not names:
        # 未显式指定时仅同步启用中的 mapping（显式 -m 指定的停用 mapping 仍可单独执行）
        return [m for m in cfg.mappings if m.enabled]
    by_name = {m.name: m for m in cfg.mappings}
    out: list[MappingCfg] = []
    for n in names:
        key = str(n or "").strip()
        if key not in by_name:
            raise ConfigError(f"未在配置中找到 mapping: {key!r}（可用：{', '.join(by_name)}）")
        if by_name[key] not in out:
            out.append(by_name[key])
    return out


def _effective_subs(cfg: HubConfig, mcfg: MappingCfg, no_subs: bool) -> bool:
    if no_subs:
        return False
    if mcfg.subtitles is not None:
        return bool(mcfg.subtitles)
    return cfg.subtitles.enabled


def _effective_adopt(cfg: HubConfig, mcfg: MappingCfg, adopt_strm: bool) -> bool:
    if adopt_strm:
        return True
    if mcfg.adopt_existing_strm is not None:
        return bool(mcfg.adopt_existing_strm)
    return cfg.safety.adopt_existing_strm


def catch_up_single_tree(
    conn: sqlite3.Connection,
    tree: RemoteTree,
    cfg: HubConfig,
    target_applied_id: int,
) -> tuple[Optional[PlanScope], list[PullRequest]]:
    """
    不变量 I1：将单棵 RemoteTree 从自身 life_cursor 前滚重放至 target_applied_id。
    单棵独立重放避免已领先 mapping 重复应用事件，并保证跨 mapping 失败回放退化为外部移入补拉。
    返回 (plan_scope_or_none, new_pull_requests)。
    """
    target = int(target_applied_id or 0)
    cur = int(tree.life_cursor or 0)
    if target <= cur:
        return None, []

    rows: list[dict[str, Any]]
    if cur == 0 and int(tree.snapshot_at or 0) > 0:
        min_ts = max(0, int(tree.snapshot_at) - SNAPSHOT_SKEW_SECONDS)
        try:
            raw = conn.execute(
                "SELECT * FROM life_events WHERE id <= ? AND update_time >= ? "
                "AND state IN ('applied', 'new') ORDER BY id ASC",
                (target, min_ts),
            ).fetchall()
            rows = [dict(r) for r in raw]
        except sqlite3.OperationalError:
            rows = []
    else:
        rows = life_load_replay(conn, cur, target)

    pulls: list[PullRequest] = []
    scope: Optional[PlanScope] = None
    if rows:
        idx = TreeIndex({tree.mapping.name: tree}, cfg)
        for r in rows:
            out = idx.apply_event(row_to_life_event(r))
            if out.pulls:
                pulls.extend(out.pulls)
        scope = idx.collect_scopes().get(tree.mapping.name)
    tree.life_cursor = target
    return scope, pulls


def load_candidate_trees(
    conn: sqlite3.Connection,
    cfg: HubConfig,
    candidate_names: Sequence[str],
    *,
    cur_applied_id: int,
    logger: Optional[LogFn] = None,
) -> tuple[
    dict[str, RemoteTree],
    dict[str, tuple[Optional[MappingRow], dict[str, Any], dict[str, Any]]],
    set[str],
    dict[str, PlanScope],
    list[PullRequest],
]:
    """
    公共候选目录树加载器（LifeEngine 与云盘面板 drive-apply 共用，在 W 锁内调用）：
      - 仅加载传入的已启用候选 mapping，绝不碰停用或无关大树；
      - 优先读 tree_cache v2，缺失时从 DB 回退重建并记录 rebuilt_from_db；
      - 若 life_cursor 落后于 cur_applied_id，自动执行 catch_up_single_tree 并收集脏范围与补拉请求。
    """
    enabled_by_name = {m.name: m for m in cfg.mappings if m.enabled}
    loaded_trees: dict[str, RemoteTree] = {}
    db_snapshots: dict[str, tuple[Optional[MappingRow], dict[str, Any], dict[str, Any]]] = {}
    rebuilt_from_db: set[str] = set()
    catchup_scopes: dict[str, PlanScope] = {}
    catchup_pulls: list[PullRequest] = []

    for nm in sorted(set(candidate_names)):
        mcfg = enabled_by_name.get(nm)
        if mcfg is None:
            continue
        db_m = load_mapping_row(conn, nm)
        if db_m is not None:
            db_dirs = load_mapping_dirs(conn, db_m.id)
            db_files = load_mapping_files(conn, db_m.id)
        else:
            db_dirs = {}
            db_files = {}
        db_snapshots[nm] = (db_m, db_dirs, db_files)
        eff_s = cfg.subtitles.enabled if mcfg.subtitles is None else bool(mcfg.subtitles)
        hit = None if (db_m is not None and db_m.life_flag in ("cache_stale", "held")) else load_tree_cache(
            cfg,
            mcfg,
            expected_cid=db_m.cloud_cid if db_m is not None else "",
            include_subtitles=eff_s,
            logger=logger,
        )
        tree: Optional[RemoteTree] = None
        if hit is not None:
            tree = hit[0]
            if db_m is not None and db_m.tree_life_id > 0 and tree.life_cursor == 0:
                tree.life_cursor = db_m.tree_life_id
        elif not _account_uid_mismatched(conn, cfg, nm):
            tree = build_tree_from_db(mcfg, db_m, db_dirs, db_files, cfg, include_subtitles=eff_s)
            if tree is not None:
                if db_m is not None:
                    tree.life_cursor = db_m.tree_life_id
                tree.snapshot_at = 0
                rebuilt_from_db.add(nm)
        if tree is None:
            continue
        # 冻结映射不重放：冻结期间的事件并不完整，解冻以全量对账为准
        if cur_applied_id > tree.life_cursor and not (db_m is not None and db_m.life_flag == "held"):
            cu_sc, pls = catch_up_single_tree(conn, tree, cfg, cur_applied_id)
            if pls:
                catchup_pulls.extend(pls)
            if cu_sc is not None:
                catchup_scopes[nm] = cu_sc
        loaded_trees[nm] = tree

    return loaded_trees, db_snapshots, rebuilt_from_db, catchup_scopes, catchup_pulls


def _run_metadata_tasks(
    conn: sqlite3.Connection,
    cfg: HubConfig,
    pending_tasks: Sequence[tuple[MappingCfg, int, SyncPlan, ExecResult, int]],
    api: Any,
    emby_q: Optional[EmbyQueue],
    logger: Optional[LogFn],
) -> list[tuple[str, str]]:
    """字幕全部完成后下载元数据（须持 A、W）；返回新增的 Emby 预览路径。"""
    tasks = [t for t in pending_tasks if t[3].pending_meta_ops]
    if not tasks:
        return []
    marks = [(len(t[3].emby_items), len(t[3].emby_updates)) for t in tasks]
    updates: list[tuple[str, str]] = []
    try:
        execute_metadata(
            [(mcfg, mapping_id, plan.scan_cid, res) for mcfg, mapping_id, plan, res, _ in tasks],
            conn=conn,
            api=api,
            cfg=cfg,
            logger=logger,
        )
    finally:  # 中途熔断时，已写入的文件也要入队
        for (mcfg, mapping_id, _, res, _), (n_items, n_updates) in zip(tasks, marks):
            if emby_q is not None and len(res.emby_items) > n_items:
                emby_q.enqueue_rel_items(
                    conn,
                    res.emby_items[n_items:],
                    mapping_id=mapping_id,
                    local_root=mcfg.local_root,
                    emby_root=mcfg.emby_root,
                )
            updates.extend(res.emby_updates[n_updates:])
    return updates


def run_subtitle_stage(
    conn: sqlite3.Connection,
    cfg: HubConfig,
    pending_sub_tasks: Sequence[tuple[MappingCfg, int, SyncPlan, ExecResult, int]],
    *,
    run_id: int = 0,
    wait_seconds: float = 0.0,
    max_calls: Optional[int] = None,
    log_prefix: str = "[hub115-life]",
    logger: Optional[LogFn] = None,
) -> int:
    """
    公共外挂字幕与元数据补齐阶段（LifeEngine Stage S 与 drive-apply 共用，严格遵守 A -> W 锁序）：
      - 非阻塞/限时尝试 A -> W，下载字幕并入队 Emby；
      - 锁忙或失败时自动为未完成字幕的父目录登记 relist 延迟重试，绝不丢字幕。
    返回消耗的 API 调用数。
    """
    if not pending_sub_tasks:
        return 0
    emby_q = EmbyQueue(
        cfg.emby,
        delay_seconds=cfg.life.emby_delay,
        max_items=cfg.life.emby_max_items,
        logger=logger,
    )
    api_calls = 0
    try:
        with SyncSession(
            cfg,
            enable_call_log=True,
            wait_seconds=wait_seconds,
            max_calls=cfg.life.budget_per_tick if max_calls is None else int(max_calls),
            rate=3.0,
            cookie_only=cfg.account.cookie_only,
            logger=logger,
        ) as sess_sub:
            assert sess_sub.api is not None and sess_sub.gate is not None
            with hub_write_lock(cfg, wait_seconds=30.0, logger=logger):
                stats_summary: dict[str, Any] = {}
                any_err = False
                any_trip = False
                for mcfg, mapping_id, plan, exec_res, prev_cnt in pending_sub_tasks:
                    execute_subtitles(
                        exec_res.pending_sub_ops,
                        mapping_cfg=mcfg,
                        mapping_id=mapping_id,
                        run_id=run_id,
                        conn=conn,
                        api=sess_sub.api,
                        cfg=cfg,
                        res=exec_res,
                        logger=logger,
                    )
                    exec_res.pending_sub_ops.clear()
                    if exec_res.errors:
                        any_err = True
                    if plan.tripped:
                        any_trip = True
                    if run_id > 0:
                        mark_mapping_synced(
                            conn,
                            mapping_id,
                            run_id,
                            ok=(not plan.tripped and not exec_res.errors),
                        )
                    if cfg.emby.enabled and len(exec_res.emby_items) > prev_cnt:
                        emby_q.enqueue_rel_items(
                            conn,
                            exec_res.emby_items[prev_cnt:],
                            mapping_id=mapping_id,
                            local_root=mcfg.local_root,
                            emby_root=mcfg.emby_root,
                        )
                _run_metadata_tasks(
                    conn, cfg, pending_sub_tasks, sess_sub.api, emby_q if cfg.emby.enabled else None, logger
                )
                for mcfg, _, _, exec_res, _ in pending_sub_tasks:
                    stats_summary[mcfg.name] = dict(exec_res.stats)
                api_calls += sess_sub.gate.call_count
                if run_id > 0:
                    finish_sync_run(
                        conn,
                        run_id,
                        status="tripped" if any_trip else ("partial" if any_err else "ok"),
                        stats=stats_summary,
                        api_calls=api_calls,
                    )
    except (AccountLockBusyError, WriteLockBusyError, Exception) as exc:
        if logger:
            logger(f"{log_prefix} 字幕补齐暂缓，已转入延迟重列重试: {exc}")
        retry_pids: set[str] = set()
        for _, _, _, exec_res, _ in pending_sub_tasks:
            for op in exec_res.pending_sub_ops:
                if op.remote_file is not None and op.remote_file.pid:
                    retry_pids.add(op.remote_file.pid)
        for pid in retry_pids:
            pull_enqueue(conn, pid, kind="relist", reason="subs_retry", delay_sec=60)
        if run_id > 0:
            # 仅元数据待办且只是锁忙时 STRM 已完整落盘，不把本次运行记为部分失败
            busy_only = isinstance(exc, (AccountLockBusyError, WriteLockBusyError)) and not any(
                t[3].pending_sub_ops for t in pending_sub_tasks
            )
            status = "ok" if busy_only else "partial"
            finish_sync_run(conn, run_id, status=status, stats={}, api_calls=api_calls, error=str(exc)[:300])
    return api_calls


def apply_trees_locked(
    cfg: HubConfig,
    conn: sqlite3.Connection,
    selected: Sequence[MappingCfg],
    loaded_trees: Mapping[str, RemoteTree],
    *,
    scopes: Optional[Mapping[str, PlanScope]] = None,
    aborted_map: Optional[Mapping[str, str]] = None,
    db_snapshots: Optional[Mapping[str, tuple[Optional[MappingRow], dict[str, Any], dict[str, Any]]]] = None,
    dry_run: bool = False,
    no_subs: bool = False,
    no_emby: bool = False,
    adopt_strm: bool = False,
    force_delete: bool = False,
    defer_empty_dir_prune: bool = False,
    trigger: str = "sync",
    logger: Optional[LogFn] = None,
) -> tuple[
    Optional[int],
    list[MappingReport],
    list[tuple[MappingCfg, int, SyncPlan, ExecResult, int]],
    list[tuple[str, str]],
    bool,
    bool,
]:
    """
    在已持有 W 锁（或 dry-run 只读）的前提下，统一完成：
      1. 统一 DB 快照 -> 本地磁盘探测（scoped 跳过全盘 scandir） -> 全部 mapping 生成 SyncPlan；
      2. 创建 sync_runs 记录；
      3. 逐 mapping 隔离执行 STRM 落盘与 SQLite 提交（字幕延迟至 Phase 4B / Stage S）；
      4. 将本批精细变更项写入持久化 EmbyQueue（不发网络）。
    返回 (run_id, reports, pending_sub_tasks, all_emby_updates, has_tripped, has_partial_err)。
    """
    aborted = dict(aborted_map or {})
    active_mappings = [mcfg for mcfg in selected if mcfg.name not in aborted and mcfg.name in loaded_trees]
    snaps: dict[str, tuple[Optional[MappingRow], dict[str, Any], dict[str, Any]]] = dict(db_snapshots or {})
    for mcfg in active_mappings:
        if mcfg.name not in snaps:
            db_m = load_mapping_row(conn, mcfg.name)
            if db_m is not None:
                snaps[mcfg.name] = (db_m, load_mapping_dirs(conn, db_m.id), load_mapping_files(conn, db_m.id))
            else:
                snaps[mcfg.name] = (None, {}, {})

    is_scoped = scopes is not None
    t_plan0 = time.monotonic()
    if logger and active_mappings and not is_scoped:
        logger(f"[hub115] 开始本地并行扫描与对比规划 ({len(active_mappings)} 个映射)...")

    probes: dict[str, RealDiskProbe] = {mcfg.name: RealDiskProbe(mcfg.local_root) for mcfg in active_mappings}
    if not is_scoped:
        if len(probes) >= 2:
            with ThreadPoolExecutor(max_workers=min(8, len(probes))) as ex:
                list(ex.map(lambda p: p.list_strm_and_empty_dirs(), probes.values()))
        elif len(probes) == 1:
            next(iter(probes.values())).list_strm_and_empty_dirs()

    planned_items: list[tuple[MappingCfg, RemoteTree, SyncPlan, Optional[int]]] = []
    sub_budget_rem: Optional[int] = (
        cfg.subtitles.max_downloads_per_run if cfg.subtitles.max_downloads_per_run > 0 else None
    )
    has_tripped = bool(aborted)
    has_partial_err = False

    for mcfg in active_mappings:
        tree = loaded_trees[mcfg.name]
        db_m, db_dirs, db_files = snaps[mcfg.name]
        existing_mid: Optional[int] = db_m.id if db_m is not None else None
        plan = plan_mapping(
            mcfg,
            db_dirs,
            db_files,
            tree,
            probes[mcfg.name],
            cfg,
            include_subtitles=_effective_subs(cfg, mcfg, no_subs),
            adopt_existing_strm=_effective_adopt(cfg, mcfg, adopt_strm),
            force_delete=force_delete,
            sub_download_budget=sub_budget_rem,
            scope=scopes.get(mcfg.name) if scopes is not None else None,
        )
        if sub_budget_rem is not None:
            sub_budget_rem = max(0, sub_budget_rem - plan.sub_budget_used)
        if plan.tripped:
            has_tripped = True
        planned_items.append((mcfg, tree, plan, existing_mid))

    if logger and planned_items and not is_scoped:
        tot_w = sum(p.stats["create"] + p.stats["rewrite"] for _, _, p, _ in planned_items)
        tot_s = sum(p.stats["sub_fetch"] for _, _, p, _ in planned_items)
        logger(
            f"[hub115] 本地规划完成 ({time.monotonic() - t_plan0:.2f}s): "
            f"待写 STRM {tot_w:,} 个 / 待拉取外挂字幕 {tot_s:,} 个"
        )

    run_id: Optional[int] = None
    if not dry_run and selected:
        run_id = create_sync_run(conn, [m.name for m in selected], trigger=trigger)

    emby_q = EmbyQueue(
        cfg.emby,
        delay_seconds=cfg.life.emby_delay,
        max_items=cfg.life.emby_max_items,
        logger=logger,
    )
    planned_by_name = {m.name: (m, t, p, mid) for m, t, p, mid in planned_items}
    reports: list[MappingReport] = []
    pending_sub_tasks: list[tuple[MappingCfg, int, SyncPlan, ExecResult, int]] = []
    all_emby_updates: list[tuple[str, str]] = []

    for mcfg in selected:
        if mcfg.name in aborted:
            reports.append(MappingReport(name=mcfg.name, aborted=True, abort_reason=aborted[mcfg.name]))
            continue
        if mcfg.name not in planned_by_name:
            continue

        _, tree, plan, existing_mid = planned_by_name[mcfg.name]
        try:
            mapping_id = existing_mid or 0
            if not dry_run:
                ensured = ensure_mapping_row(
                    conn,
                    name=mcfg.name,
                    cloud_cid=tree.scan_cid,
                    cloud_path=tree.scan_path,
                    local_root=str(mcfg.local_root),
                    emby_root=mcfg.emby_root,
                )
                mapping_id = ensured.id

            exec_res = execute_plan(
                plan,
                mapping_id=mapping_id,
                run_id=run_id or 0,
                conn=None if dry_run else conn,
                api=None,
                cfg=cfg,
                dry_run=dry_run,
                logger=logger,
                defer_subtitles=not dry_run,
                defer_empty_dir_prune=(defer_empty_dir_prune and not dry_run),
            )
        except (sqlite3.Error, OSError) as exc:
            has_partial_err = True
            err_msg = f"执行异常（已隔离，不影响其他 mapping）: {type(exc).__name__}: {exc}"
            if logger:
                logger(f"[hub115] {mcfg.name} {err_msg}")
            exec_res = ExecResult(
                mapping_name=mcfg.name,
                dry_run=dry_run,
                stats=plan.stats.copy(),
                errors=[err_msg],
                warnings=list(plan.warnings),
                tripped=list(plan.tripped),
            )
            reports.append(MappingReport(name=mcfg.name, plan=plan, result=exec_res))
            continue

        if not dry_run and not no_emby and cfg.emby.enabled and exec_res.emby_items:
            emby_q.enqueue_rel_items(
                conn,
                exec_res.emby_items,
                mapping_id=mapping_id,
                local_root=mcfg.local_root,
                emby_root=mcfg.emby_root,
            )

        if exec_res.errors:
            has_partial_err = True
        if (exec_res.pending_sub_ops or exec_res.pending_meta_ops) and not dry_run:
            pending_sub_tasks.append((mcfg, mapping_id, plan, exec_res, len(exec_res.emby_items)))
        if dry_run or not exec_res.pending_sub_ops:
            if not dry_run and run_id is not None:
                mark_mapping_synced(
                    conn,
                    mapping_id,
                    run_id,
                    ok=(not plan.tripped and not exec_res.errors),
                )
            all_emby_updates.extend(exec_res.emby_updates)
        reports.append(MappingReport(name=mcfg.name, plan=plan, result=exec_res))

    return run_id, reports, pending_sub_tasks, all_emby_updates, has_tripped, has_partial_err


def _account_uid_mismatched(conn: sqlite3.Connection, cfg: HubConfig, mapping_name: str) -> bool:
    if tree_cache_uid_mismatched(cfg, mapping_name):
        return True
    st_uid = str(life_get_state(conn).get("uid") or "").strip()
    cur_uid = _peek_cookie_uid(cfg.account.cookie_path)
    return bool(st_uid and cur_uid and st_uid != cur_uid)


def _mapping_has_local_baseline(conn: sqlite3.Connection, cfg: HubConfig, mcfg: MappingCfg) -> bool:
    """只读快速判断某 mapping 是否已有同账号本地缓存或 SQLite 历史索引（无需持 W 或 A）。"""
    if _account_uid_mismatched(conn, cfg, mcfg.name):
        return False
    db_m = load_mapping_row(conn, mcfg.name)
    if db_m is not None and db_m.life_flag in ("cache_stale", "held"):
        return False
    expected_cid = db_m.cloud_cid if db_m is not None else ""
    cfg_cid, _ = parse_115_target(mcfg.cloud, min_cid_digits=1, allow_slash_path=True)
    if cfg_cid and expected_cid and cfg_cid != expected_cid:
        return False
    eff_cid = expected_cid or cfg_cid
    meta = peek_tree_cache_meta(cfg, mcfg.name)
    if meta is not None and meta.get("scan_cid"):
        if not eff_cid or meta["scan_cid"] == eff_cid:
            return True
    if cfg.safety.naming_mode == "portable" and not tree_cache_naming_mismatched(cfg, mcfg.name) and db_m is not None and db_m.cloud_cid:
        row = conn.execute("SELECT 1 FROM master_files WHERE mapping_id = ? LIMIT 1", (db_m.id,)).fetchone()
        if row is not None:
            return True
    return False


def _settle_held(
    conn: sqlite3.Connection, cfg: HubConfig, held: dict[str, bool], reports: Sequence[MappingReport],
    since_ts: int, error: str, logger: Optional[LogFn],
) -> bool:
    """冻结映射唯一的解冻出口（须持 L）：逐映射判定，完整对账才解冻，否则保持冻结并写明原因；返回是否仍有冻结。"""
    names, by_name, left = dict(held), {r.name: r for r in reports}, False
    held.clear()
    with hub_write_lock(cfg, wait_seconds=300.0, logger=logger):
        # drive-apply 不持 L：期间若有面板操作联动过本地（含中断未完成），对账结果可能已过期
        touched = conn.execute(
            "SELECT 1 FROM fs_ops WHERE local_state = 'applying' OR (applied_at >= ? AND local_state != 'skipped_outside')",
            (since_ts,),
        ).fetchone()
        for nm, saved in names.items():
            r = by_name.get(nm)
            own = [r.abort_reason] if r and r.aborted else [*r.plan.tripped, *r.result.errors[:3]] if r else []
            done = saved and not own and not r.result.pending_sub_ops
            if done and not touched:
                life_set_state(conn, needs_full=1)  # 先标记再解冻：其他映射可能残留已移入本映射的旧 STRM
                mapping_set_life_flag(conn, nm, "")
                continue
            left = True
            why = "；".join(own) or ("对账期间有面板操作联动，请重新对账" if done else error or "目录树缓存未更新（写入失败或使用了 --no-subs）")
            mapping_set_held(conn, nm, why)
            if logger:
                logger(f"[hub115] 映射 {nm} 仍冻结：{why}")
    return left


def run_sync(
    cfg: HubConfig,
    *,
    apply: bool = False,
    mapping_names: Optional[Sequence[str]] = None,
    no_emby: bool = False,
    no_subs: bool = False,
    adopt_strm: bool = False,
    force_delete: bool = False,
    force_refresh: bool = False,
    trigger: str = "sync",
    logger: Optional[LogFn] = None,
) -> SyncRunReport:
    """
    执行一次完整的（dry-run 或 apply）STRM 与字幕同步：
      - force_refresh=False（默认，缓存加速）：持 W 锁读取本地 tree_cache v2（或 DB 回退）并前滚未应用的
        生活事件日志，0 次 115 API 请求秒级完成 STRM 写盘，绝不回滚实时增量改动；
      - force_refresh=True（强制拉取云端）：先持 A 拉取所选映射最新目录树，释放 A 后持 W 做前滚/规划/落盘，
        仅当规划未触发删除熔断（或带 force_delete）时原子替换 tree_cache v2。
    """
    dry_run = not bool(apply)
    selected = _select_mappings(cfg, mapping_names)

    # 1. 打开 SQLite（dry-run 只读或内存库，绝不修改业务数据）
    if dry_run:
        conn = connect(cfg.db_path if cfg.db_path.is_file() else None, readonly=cfg.db_path.is_file())
    else:
        conn = connect(cfg.db_path, readonly=False)

    run_id: Optional[int] = None
    reports: list[MappingReport] = []
    api_calls = 0
    api_summary = ""
    fatal_error = ""
    has_tripped = False
    has_partial_err = False
    all_emby_updates: list[tuple[str, str]] = []
    emby_status = "disabled"
    emby_sent = 0
    gate_ref: Any = None
    locks = ExitStack()
    held: dict[str, bool] = {}  # 进入时已冻结的映射 -> STRM 与缓存是否已对账完成
    held_since = 0

    try:
        if not dry_run:
            # 落盘同步全程持 L（L -> A -> W），与 Life tick 互斥：对账期间的事件留到结束后再拉取
            locks.enter_context(life_singleton_lock(cfg, wait_seconds=300.0, logger=logger))
            held = {m.name: False for m in selected if (r := load_mapping_row(conn, m.name)) and r.life_flag == "held"}
            for nm in held:  # 收尾会改写；进程被终止或收尾等锁超时则保留
                mapping_set_held(conn, nm, "上次全量对账未收尾（进行中、被中断或等锁超时），请重新对账")
        # 2A. 预判哪些映射需要联网拉树（在进入 W 锁前完成全部 115 拉树，严格保证 A -> W 锁序）
        need_cloud_fetch: list[tuple[MappingCfg, str]] = []
        for mcfg in selected:
            db_m = load_mapping_row(conn, mcfg.name)
            expected_cid = db_m.cloud_cid if db_m is not None else ""
            if force_refresh or not _mapping_has_local_baseline(conn, cfg, mcfg):
                need_cloud_fetch.append((mcfg, expected_cid))

        fresh_trees: dict[str, RemoteTree] = {}
        aborted_map: dict[str, str] = {}
        pre_life_id = 0
        pre_life_time = 0

        if need_cloud_fetch:
            with SyncSession(cfg, enable_call_log=not dry_run, logger=logger) as sess:
                assert sess.api is not None and sess.gate is not None
                gate_ref = sess.gate
                if held:
                    held_since = int(time.time())
                    pull_drop_held(conn, requeue_ready=True)
                life_st_pre = life_get_state(conn)
                if (
                    cfg.life.enabled
                    or int(life_st_pre.get("poll_id") or 0) > 0
                    or str(life_st_pre.get("status") or "") == "flood"
                ):
                    try:
                        pre_life_id, pre_life_time = sess.api.latest_life_event(
                            channel=cfg.life.channel,
                            app=cfg.life.app,
                        )
                    except (BatchFatalError, BudgetExceededError):
                        raise
                    except Exception as exc:
                        if logger:
                            logger(f"[hub115] 拉树前获取生活事件水位失败（回退 snapshot_at）: {exc}")
                if pre_life_id < int(life_st_pre.get("poll_id") or 0) and life_st_pre.get("uid") == _peek_cookie_uid(cfg.account.cookie_path):
                    # 冻结期间的事件已被清除，水位不可靠时不能靠重放补齐
                    aborted_map.update(dict.fromkeys(held, "未取得最新生活事件水位，请稍后重试"))
                for mcfg, expected_cid in need_cloud_fetch:
                    if mcfg.name in aborted_map:
                        continue
                    try:
                        tree = load_remote_tree(
                            sess.api,
                            mcfg,
                            cfg,
                            expected_cid=expected_cid,
                            include_subtitles=_effective_subs(cfg, mcfg, no_subs),
                            type_filter=mcfg.files_type_filter,
                            life_cursor=pre_life_id,
                            logger=logger,
                        )
                        fresh_trees[mcfg.name] = tree
                    except MappingAbortError as exc:
                        aborted_map[mcfg.name] = str(exc)
                        has_tripped = True
                        if logger:
                            logger(f"[hub115] 中止 mapping '{mcfg.name}': {exc}")
                api_calls += sess.gate.call_count
                api_summary = sess.gate.summary_line()

        # 2B. 持 W 锁（apply 模式）读取缓存、前滚增量、规划、STRM 落盘与安全保存 tree_cache v2
        write_ctx = nullcontext() if dry_run else hub_write_lock(cfg, wait_seconds=300.0, logger=logger)
        pending_sub_tasks: list[tuple[MappingCfg, int, SyncPlan, ExecResult, int]] = []
        all_caches_saved = False
        uid_switched = False

        with write_ctx:
            loaded_trees: dict[str, RemoteTree] = {}
            db_snapshots: dict[str, tuple[Optional[MappingRow], dict[str, Any], dict[str, Any]]] = {}
            rebuilt_from_db: set[str] = set()
            caught_up_names: set[str] = set()
            catchup_pulls: list[PullRequest] = []
            life_st = life_get_state(conn)
            cur_uid = _peek_cookie_uid(cfg.account.cookie_path)
            st_uid = str(life_st.get("uid") or "").strip()
            uid_switched = bool(st_uid and cur_uid and st_uid != cur_uid)
            target_applied_id = 0 if uid_switched else int(life_st.get("applied_id") or 0)

            t_cache0 = time.monotonic()
            cache_hits = 0
            for mcfg in selected:
                if mcfg.name in aborted_map:
                    continue
                db_m = load_mapping_row(conn, mcfg.name)
                expected_cid = db_m.cloud_cid if db_m is not None else ""
                if db_m is not None:
                    db_dirs = load_mapping_dirs(conn, db_m.id)
                    db_files = load_mapping_files(conn, db_m.id)
                else:
                    db_dirs = {}
                    db_files = {}
                db_snapshots[mcfg.name] = (db_m, db_dirs, db_files)

                if mcfg.name in fresh_trees:
                    tree = fresh_trees[mcfg.name]
                    if target_applied_id > 0:
                        cu_sc, pls = catch_up_single_tree(conn, tree, cfg, target_applied_id)
                        if pls:
                            catchup_pulls.extend(pls)
                        if cu_sc is not None:
                            caught_up_names.add(mcfg.name)
                    loaded_trees[mcfg.name] = tree
                    continue

                if db_m is not None and db_m.life_flag in ("cache_stale", "held"):
                    aborted_map[mcfg.name] = "本地目录树缓存已陈旧或处于删除熔断保护，请勾选「强制拉取云端」重新同步"
                    has_tripped = True
                    continue

                eff_s = _effective_subs(cfg, mcfg, no_subs)
                hit = load_tree_cache(cfg, mcfg, expected_cid=expected_cid, include_subtitles=eff_s, logger=logger)
                if hit is not None:
                    tree = hit[0]
                    if db_m is not None and db_m.tree_life_id > 0 and tree.life_cursor == 0:
                        tree.life_cursor = db_m.tree_life_id
                    if target_applied_id > tree.life_cursor:
                        cu_sc, pls = catch_up_single_tree(conn, tree, cfg, target_applied_id)
                        if pls:
                            catchup_pulls.extend(pls)
                        if cu_sc is not None or target_applied_id > 0:
                            caught_up_names.add(mcfg.name)
                    loaded_trees[mcfg.name] = tree
                    cache_hits += 1
                    continue

                fb = (
                    None
                    if _account_uid_mismatched(conn, cfg, mcfg.name)
                    else build_tree_from_db(mcfg, db_m, db_dirs, db_files, cfg, include_subtitles=eff_s)
                )
                if fb is not None:
                    if db_m is not None:
                        fb.life_cursor = db_m.tree_life_id
                    fb.snapshot_at = 0
                    if target_applied_id > fb.life_cursor:
                        _, pls = catch_up_single_tree(conn, fb, cfg, target_applied_id)
                        if pls:
                            catchup_pulls.extend(pls)
                    loaded_trees[mcfg.name] = fb
                    rebuilt_from_db.add(mcfg.name)
                    cache_hits += 1
                    continue

                aborted_map[mcfg.name] = "本地目录树缓存缺失或已损坏，请勾选「强制拉取云端」重新同步"
                has_tripped = True

            if cache_hits and logger:
                tot_cached = sum(len(loaded_trees[m.name].files) for m in selected if m.name in loaded_trees and m.name not in fresh_trees)
                logger(
                    f"[hub115-cache] 命中本地目录树缓存 {cache_hits}/{len(selected)} 个映射 "
                    f"({tot_cached:,} 文件，耗时 {time.monotonic() - t_cache0:.2f}s，0 次 115 请求)"
                )

            if len(loaded_trees) >= 2:
                validate_remote_overlaps(list(loaded_trees.values()))

            run_id, reports, pending_sub_tasks, all_emby_updates, tripped_now, partial_now = apply_trees_locked(
                cfg,
                conn,
                selected,
                loaded_trees,
                scopes=None,
                aborted_map=aborted_map,
                db_snapshots=db_snapshots,
                dry_run=dry_run,
                no_subs=no_subs,
                no_emby=no_emby,
                adopt_strm=adopt_strm,
                force_delete=force_delete,
                trigger=trigger,
                logger=logger,
            )
            has_tripped = has_tripped or tripped_now
            has_partial_err = has_partial_err or partial_now

            # 规划并执行完毕后，仅对未触发删除熔断（或显式 force_delete）的映射落盘替换 tree_cache v2
            if not dry_run:
                for pr in catchup_pulls:
                    pull_enqueue(conn, pr.cid, kind=pr.kind, reason=pr.reason, event_id=pr.event_id, delay_sec=pr.delay_sec)

                report_by_name = {r.name: r for r in reports}
                any_cache_stale = False
                all_caches_saved = True
                for mcfg in selected:
                    rep = report_by_name.get(mcfg.name)
                    if rep is None or rep.aborted or rep.plan is None or rep.result is None:
                        all_caches_saved = False
                        continue
                    tree = loaded_trees.get(mcfg.name)
                    if tree is None:
                        all_caches_saved = False
                        continue
                    is_fresh = mcfg.name in fresh_trees
                    need_save = is_fresh or mcfg.name in caught_up_names or mcfg.name in rebuilt_from_db or tree.meta_stale
                    mapping_subs_on = _effective_subs(cfg, mcfg, no_subs=False)
                    skip_cache_for_no_subs = bool(no_subs and mapping_subs_on)
                    if skip_cache_for_no_subs:
                        tree.subs_complete = False
                    if rep.plan.delete_held and not force_delete:
                        if logger and is_fresh:
                            logger(f"[hub115-cache] {mcfg.name} 触发删除熔断，保留旧 tree_cache 不覆盖")
                        # 仅写 life_flag='held'，绝不篡改旧 tree_cache 对应的 tree_life_id
                        mapping_set_held(conn, mcfg.name, "；".join(rep.plan.tripped))
                        all_caches_saved = False
                        if is_fresh:
                            any_cache_stale = True
                        continue
                    cache_saved = False
                    cache_ok = True
                    if need_save:
                        if rep.result.errors:
                            cache_ok = False
                        elif skip_cache_for_no_subs and peek_tree_cache_meta(cfg, mcfg.name) is not None:
                            if tree.meta_stale:
                                prune_cached_meta(cfg, mcfg, logger=logger)
                            if logger:
                                logger(f"[hub115-cache] {mcfg.name} 本次使用 --no-subs，保留已有 tree_cache 不覆盖")
                            cache_ok = False
                        else:
                            cache_ok = save_tree_cache(cfg, tree, logger=logger)
                            cache_saved = cache_ok
                            if not cache_ok:
                                has_partial_err = True
                    if is_fresh and (skip_cache_for_no_subs or not cache_saved):
                        any_cache_stale = True
                        if mcfg.name not in held:
                            mapping_set_life_flag(conn, mcfg.name, "cache_stale")
                    if not cache_ok:
                        all_caches_saved = False
                    elif not rep.plan.tripped and not rep.result.errors and not (is_fresh and skip_cache_for_no_subs):
                        if mcfg.name in held:
                            held[mcfg.name] = True
                        mapping_set_life_cursor(conn, mcfg.name, tree.life_cursor, life_flag=None if mcfg.name in held else "")

                if any_cache_stale or (rebuilt_from_db and cfg.life.enabled):
                    life_set_state(conn, needs_full=1)

        # 3. 全部 STRM 落盘完毕后，按 A -> W 顺序补齐外挂字幕
        if pending_sub_tasks and not dry_run:
            tot_sub_n = sum(len(er.pending_sub_ops) for _, _, _, er, _ in pending_sub_tasks)
            if logger and tot_sub_n:
                logger(f"[hub115-sub] 全部 STRM 已落盘完毕，开始补齐外挂字幕 (共 {tot_sub_n} 个，受 115 限速保护)...")
            emby_q_sub = EmbyQueue(
                cfg.emby,
                delay_seconds=cfg.life.emby_delay,
                max_items=cfg.life.emby_max_items,
                logger=logger,
            )
            sub_tasks = [t for t in pending_sub_tasks if t[3].pending_sub_ops]
            tot_meta_n = sum(len(t[3].pending_meta_ops) for t in pending_sub_tasks)
            try:
                with SyncSession(cfg, enable_call_log=True, logger=logger) as sess_sub:
                    assert sess_sub.api is not None and sess_sub.gate is not None
                    gate_ref = sess_sub.gate
                    with hub_write_lock(cfg, wait_seconds=300.0, logger=logger):
                        if sub_tasks:
                            from .progress import StageProgress, make_pause_left_fn

                            sub_per_map = [(t[0].name, len(t[3].pending_sub_ops)) for t in sub_tasks]
                            with StageProgress(
                                "subtitles",
                                sub_per_map,
                                limit=None,
                                logger=None,
                                pause_left=make_pause_left_fn(sess_sub.api),
                                log=False,
                            ) as sub_prog:
                                for sub_idx, (mcfg, mapping_id, plan, exec_res, prev_item_cnt) in enumerate(sub_tasks):
                                    execute_subtitles(
                                        exec_res.pending_sub_ops,
                                        mapping_cfg=mcfg,
                                        mapping_id=mapping_id,
                                        run_id=run_id or 0,
                                        conn=conn,
                                        api=sess_sub.api,
                                        cfg=cfg,
                                        res=exec_res,
                                        logger=logger,
                                        progress=sub_prog,
                                        progress_map_idx=sub_idx,
                                    )
                                    exec_res.pending_sub_ops.clear()
                                    if exec_res.errors:
                                        has_partial_err = True
                                    if run_id is not None:
                                        mark_mapping_synced(
                                            conn,
                                            mapping_id,
                                            run_id,
                                            ok=(not plan.tripped and not exec_res.errors),
                                        )
                                    if not no_emby and cfg.emby.enabled and len(exec_res.emby_items) > prev_item_cnt:
                                        emby_q_sub.enqueue_rel_items(
                                            conn,
                                            exec_res.emby_items[prev_item_cnt:],
                                            mapping_id=mapping_id,
                                            local_root=mcfg.local_root,
                                            emby_root=mcfg.emby_root,
                                        )
                                    all_emby_updates.extend(exec_res.emby_updates)
                        if logger and tot_meta_n:
                            logger(f"[hub115-meta] 本地缺少 {tot_meta_n} 个元数据文件，开始下载...")
                        all_emby_updates.extend(
                            _run_metadata_tasks(
                                conn,
                                cfg,
                                pending_sub_tasks,
                                sess_sub.api,
                                emby_q_sub if not no_emby and cfg.emby.enabled else None,
                                logger,
                            )
                        )
                    api_calls += sess_sub.gate.call_count
                    api_summary = sess_sub.gate.summary_line()
            except (AccountLockBusyError, WriteLockBusyError) as exc:
                if sub_tasks:
                    raise
                if logger:
                    logger(f"[hub115-meta] 锁忙，元数据留到下次同步: {exc}")

        if not api_summary:
            api_summary = "api_calls=0 (local cache)"

        if held:
            has_tripped = _settle_held(conn, cfg, held, reports, held_since, "", logger) or has_tripped

        # 全部映射（含延迟字幕阶段）均无熔断/错误且缓存落盘成功时，才清除 needs_full / 解除同账号洪峰
        if not dry_run and force_refresh and not has_tripped and not has_partial_err and all_caches_saved and not any_cache_stale and not uid_switched:
            enabled_names = {m.name for m in cfg.mappings if m.enabled}
            sel_names = {m.name for m in selected}
            if enabled_names and enabled_names.issubset(sel_names):
                life_st_cur = life_get_state(conn)
                is_flood_st = life_st_cur.get("status") == "flood"
                if not (is_flood_st and pre_life_id <= 0):
                    upd: dict[str, Any] = {"needs_full": 0}
                    if is_flood_st:
                        upd["status"] = "idle"
                        upd["last_error"] = ""
                        if int(life_st_cur.get("poll_id") or 0) < pre_life_id:
                            upd["poll_id"] = pre_life_id
                        if int(life_st_cur.get("applied_id") or 0) < pre_life_id:
                            upd["applied_id"] = pre_life_id
                        if pre_life_time > int(life_st_cur.get("poll_time") or 0):
                            upd["poll_time"] = pre_life_time
                        if pre_life_time > int(life_st_cur.get("last_event_time") or 0):
                            upd["last_event_time"] = pre_life_time
                    life_set_state(conn, **upd)

        # 4. 可选 Emby 局部刷新（释放 A 与 W 后经持久化 EmbyQueue 立即提交）
        if no_emby or not cfg.emby.enabled:
            emby_status = "disabled"
        elif dry_run:
            emby_status = "dry_run_preview"
        else:
            emby_q = EmbyQueue(
                cfg.emby,
                delay_seconds=cfg.life.emby_delay,
                max_items=cfg.life.emby_max_items,
                logger=logger,
            )
            ok_emb, emby_sent, emb_detail = emby_q.flush(conn, force=True, single_batch=False)
            emby_status = "ok" if ok_emb else f"warn:{emb_detail}"

        # 5. 确定最终退出码（优先级：5 > 3 > 4 > 0）
        if has_tripped:
            exit_code = 3
            run_status = "tripped"
        elif has_partial_err:
            exit_code = 4
            run_status = "partial"
        else:
            exit_code = 0
            run_status = "ok"

        if not dry_run and run_id is not None:
            stats_summary: dict[str, Any] = {}
            for r in reports:
                if r.aborted:
                    stats_summary[r.name] = {"aborted": r.abort_reason}
                elif r.result is not None:
                    stats_summary[r.name] = dict(r.result.stats)
            finish_sync_run(
                conn,
                run_id,
                status=run_status,
                stats=stats_summary,
                api_calls=api_calls,
            )

        return SyncRunReport(
            dry_run=dry_run,
            run_id=run_id,
            api_summary=api_summary,
            api_calls=api_calls,
            exit_code=exit_code,
            mappings=reports,
            emby_status=emby_status,
            emby_sent=emby_sent,
            emby_preview_paths=all_emby_updates,
        )

    except (BatchFatalError, BudgetExceededError) as exc:
        fatal_error = str(exc)
        if gate_ref is not None:
            api_calls = int(gate_ref.call_count)
            api_summary = str(gate_ref.summary_line())
        if not dry_run and run_id is not None:
            try:
                finish_sync_run(conn, run_id, status="failed", stats={}, api_calls=api_calls, error=fatal_error)
            except Exception:
                pass
        return SyncRunReport(
            dry_run=dry_run,
            run_id=run_id,
            api_summary=api_summary,
            api_calls=api_calls,
            exit_code=5,
            mappings=reports,
            fatal_error=fatal_error,
        )
    except KeyboardInterrupt:
        if gate_ref is not None:
            api_calls = int(gate_ref.call_count)
        if not dry_run and run_id is not None:
            try:
                finish_sync_run(conn, run_id, status="failed", stats={}, api_calls=api_calls, error="interrupted")
            except Exception:
                pass
        raise
    except (AccountLockBusyError, WriteLockBusyError, ConfigError):
        if not dry_run and run_id is not None:
            try:
                finish_sync_run(conn, run_id, status="failed", stats={}, api_calls=api_calls, error="aborted_before_sync")
            except Exception:
                pass
        raise
    except Exception as exc:
        if gate_ref is not None:
            api_calls = int(gate_ref.call_count)
        if not dry_run and run_id is not None:
            try:
                finish_sync_run(conn, run_id, status="failed", stats={}, api_calls=api_calls, error=str(exc))
            except Exception:
                pass
        raise
    finally:
        with locks, closing(conn):
            if held:
                error = f"全量对账未完成（{fatal_error or repr(sys.exc_info()[1])}）"
                _settle_held(conn, cfg, held, reports, held_since, error, logger)


__all__ = [
    "AccountLockBusyError",
    "WriteLockBusyError",
    "MappingAbortError",
    "MappingReport",
    "SyncRunReport",
    "catch_up_single_tree",
    "load_candidate_trees",
    "run_subtitle_stage",
    "apply_trees_locked",
    "run_sync",
]
