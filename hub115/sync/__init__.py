# -*- coding: utf-8 -*-
"""
hub115 Phase 1 同步子系统编排入口（run_sync）。

负责串联：
  1. SQLite 打开（dry-run 下只读或内存库，零本地 STRM/字幕/DB 业务写入；apply 下 WAL 读写）
  2. 账号锁 + P115ApiClient/P115Gate 会话（所有选定 mapping 共享同一限速与锁）
  3. 拉取各 mapping 远端目录树 -> 校验跨 mapping 云端不重叠
  4. 先对全部选定 mapping 统一快照 DB 状态并生成 SyncPlan（消除跨 mapping 迁移同 fid 的顺序依赖）
  5. 逐 mapping 执行（按 mapping 隔离 sqlite3.Error / OSError，互不拖垮）
  6. 释放 115 账号锁后执行可选 Emby 精准局部刷新
  7. 计算确定性退出码（优先级：5 > 3 > 4 > 0）
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Optional

from api115 import BatchFatalError, BudgetExceededError

from ..core.config import ConfigError, HubConfig, MappingCfg
from ..core.db import (
    connect,
    create_sync_run,
    ensure_mapping_row,
    finish_sync_run,
    load_mapping_dirs,
    load_mapping_files,
    load_mapping_row,
    mark_mapping_synced,
)
from .emby import notify_emby
from .executor import ExecResult, execute_plan, execute_subtitles
from .planner import RealDiskProbe, SyncPlan, plan_mapping
from .remote import (
    AccountLockBusyError,
    MappingAbortError,
    RemoteTree,
    SyncSession,
    build_tree_from_db,
    load_remote_tree,
    load_tree_cache,
    save_tree_cache,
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
    logger: Optional[LogFn] = None,
) -> SyncRunReport:
    """
    执行一次完整的（dry-run 或 apply）STRM 与字幕同步：
      - force_refresh=False（默认，缓存加速）：优先命中本地目录树缓存（tree_cache/*.json.gz 或 SQLite 已有索引），
        0 次 115 API 请求秒级完成 STRM 写盘；仅对从未缓存过的新映射自动联网拉取并写入缓存；
      - force_refresh=True（强制拉取云端）：强制通过 115 接口重拉所选映射目录树，并立即回写本地缓存供后续局部/全库复用。
    """
    dry_run = not bool(apply)
    selected = _select_mappings(cfg, mapping_names)

    def _effective_subs(mcfg: MappingCfg) -> bool:
        if no_subs:
            return False
        if mcfg.subtitles is not None:
            return bool(mcfg.subtitles)
        return cfg.subtitles.enabled

    def _effective_adopt(mcfg: MappingCfg) -> bool:
        if adopt_strm:
            return True
        if mcfg.adopt_existing_strm is not None:
            return bool(mcfg.adopt_existing_strm)
        return cfg.safety.adopt_existing_strm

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

    try:
        # 2. 获取各 mapping 目录树：非强刷时优先命中本地缓存（0 次 115 请求），仅对未命中/强刷映射开启 115 会话
        loaded_trees: dict[str, RemoteTree] = {}
        aborted_map: dict[str, str] = {}
        db_snapshots: dict[str, tuple[Optional[Any], dict[str, Any], dict[str, Any]]] = {}
        need_cloud_fetch: list[tuple[MappingCfg, str]] = []

        t_cache0 = time.monotonic()
        cache_hits = 0
        for mcfg in selected:
            db_m = load_mapping_row(conn, mcfg.name)
            expected_cid = db_m.cloud_cid if db_m is not None else ""
            if db_m is not None:
                db_dirs = load_mapping_dirs(conn, db_m.id)
                db_files = load_mapping_files(conn, db_m.id)
            else:
                db_dirs = {}
                db_files = {}
            db_snapshots[mcfg.name] = (db_m, db_dirs, db_files)

            if not force_refresh:
                eff_s = _effective_subs(mcfg)
                hit = load_tree_cache(cfg, mcfg, expected_cid=expected_cid, include_subtitles=eff_s, logger=logger)
                if hit is not None:
                    loaded_trees[mcfg.name] = hit[0]
                    cache_hits += 1
                    continue
                fb = build_tree_from_db(mcfg, db_m, db_dirs, db_files, cfg, include_subtitles=eff_s)
                if fb is not None:
                    loaded_trees[mcfg.name] = fb
                    cache_hits += 1
                    continue
            need_cloud_fetch.append((mcfg, expected_cid))

        if cache_hits and logger:
            tot_cached = sum(len(t.files) for t in loaded_trees.values())
            logger(
                f"[hub115-cache] 命中本地目录树缓存 {cache_hits}/{len(selected)} 个映射 "
                f"({tot_cached:,} 文件，耗时 {time.monotonic() - t_cache0:.2f}s，0 次 115 请求)"
            )

        if need_cloud_fetch:
            with SyncSession(cfg, enable_call_log=not dry_run, logger=logger) as sess:
                assert sess.api is not None and sess.gate is not None
                gate_ref = sess.gate
                for mcfg, expected_cid in need_cloud_fetch:
                    try:
                        tree = load_remote_tree(
                            sess.api,
                            mcfg,
                            cfg,
                            expected_cid=expected_cid,
                            include_subtitles=_effective_subs(mcfg),
                            type_filter=mcfg.files_type_filter,
                            logger=logger,
                        )
                        loaded_trees[mcfg.name] = tree
                        # 拉取完整即刻落盘写入本地目录树缓存，局部同步也能把最新变更同步进缓存
                        save_tree_cache(cfg, tree, logger=logger)
                    except MappingAbortError as exc:
                        aborted_map[mcfg.name] = str(exc)
                        has_tripped = True
                        if logger:
                            logger(f"[hub115] 中止 mapping '{mcfg.name}': {exc}")
                api_calls += sess.gate.call_count
                api_summary = sess.gate.summary_line()

        if len(loaded_trees) >= 2:
            validate_remote_overlaps(list(loaded_trees.values()))

        # 3. 并行预热多映射本地磁盘扫描（纯只读 os.scandir 释放 GIL），再统一生成 SyncPlan
        t_plan0 = time.monotonic()
        if logger and loaded_trees:
            logger(f"[hub115] 开始本地并行扫描与对比规划 ({len(loaded_trees)} 个映射)...")
        active_mappings = [mcfg for mcfg in selected if mcfg.name not in aborted_map]
        probes: dict[str, RealDiskProbe] = {mcfg.name: RealDiskProbe(mcfg.local_root) for mcfg in active_mappings}
        if len(probes) >= 2:
            with ThreadPoolExecutor(max_workers=min(8, len(probes))) as ex:
                list(ex.map(lambda p: p.list_strm_and_empty_dirs(), probes.values()))
        elif len(probes) == 1:
            next(iter(probes.values())).list_strm_and_empty_dirs()

        planned_items: list[tuple[MappingCfg, RemoteTree, SyncPlan, Optional[int]]] = []
        sub_budget_rem: Optional[int] = (
            cfg.subtitles.max_downloads_per_run if cfg.subtitles.max_downloads_per_run > 0 else None
        )

        for mcfg in active_mappings:
            tree = loaded_trees[mcfg.name]
            db_m, db_dirs, db_files = db_snapshots[mcfg.name]
            existing_mid: Optional[int] = db_m.id if db_m is not None else None

            probe = probes[mcfg.name]
            plan = plan_mapping(
                mcfg,
                db_dirs,
                db_files,
                tree,
                probe,
                cfg,
                include_subtitles=_effective_subs(mcfg),
                adopt_existing_strm=_effective_adopt(mcfg),
                force_delete=force_delete,
                sub_download_budget=sub_budget_rem,
            )
            if sub_budget_rem is not None:
                sub_budget_rem = max(0, sub_budget_rem - plan.sub_budget_used)
            if plan.tripped:
                has_tripped = True
            planned_items.append((mcfg, tree, plan, existing_mid))
        if logger and planned_items:
            tot_w = sum(p.stats["create"] + p.stats["rewrite"] for _, _, p, _ in planned_items)
            tot_s = sum(p.stats["sub_fetch"] for _, _, p, _ in planned_items)
            logger(
                f"[hub115] 本地规划完成 ({time.monotonic() - t_plan0:.2f}s): "
                f"待写 STRM {tot_w:,} 个 / 待拉取外挂字幕 {tot_s:,} 个"
            )

        if not dry_run:
            run_id = create_sync_run(conn, [m.name for m in selected])

        # 4A. 先对全部 mapping 并行完成本地 STRM 落盘与 SQLite 提交（秒级写完，绝不被慢速网络字幕阻塞）
        planned_by_name = {m.name: (m, t, p, mid) for m, t, p, mid in planned_items}
        pending_sub_tasks: list[tuple[MappingCfg, int, SyncPlan, ExecResult]] = []

        for mcfg in selected:
            if mcfg.name in aborted_map:
                reports.append(
                    MappingReport(name=mcfg.name, aborted=True, abort_reason=aborted_map[mcfg.name])
                )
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

            if exec_res.pending_sub_ops and not dry_run:
                pending_sub_tasks.append((mcfg, mapping_id, plan, exec_res))
            else:
                if exec_res.errors:
                    has_partial_err = True
                if not dry_run and run_id is not None:
                    mark_mapping_synced(
                        conn,
                        mapping_id,
                        run_id,
                        ok=(not plan.tripped and not exec_res.errors),
                    )
                all_emby_updates.extend(exec_res.emby_updates)
            reports.append(MappingReport(name=mcfg.name, plan=plan, result=exec_res))

        # 4B. 全部 STRM 落盘完毕后，仅在确有待下载外挂字幕时开启 115 会话统一限速补齐
        if pending_sub_tasks and not dry_run:
            tot_sub_n = sum(len(er.pending_sub_ops) for _, _, _, er in pending_sub_tasks)
            if logger:
                logger(f"[hub115-sub] 全部 STRM 已落盘完毕，开始补齐外挂字幕 (共 {tot_sub_n} 个，受 115 限速保护)...")
            with SyncSession(cfg, enable_call_log=True, logger=logger) as sess_sub:
                assert sess_sub.api is not None and sess_sub.gate is not None
                gate_ref = sess_sub.gate
                for mcfg, mapping_id, plan, exec_res in pending_sub_tasks:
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
                    all_emby_updates.extend(exec_res.emby_updates)
                api_calls += sess_sub.gate.call_count
                api_summary = sess_sub.gate.summary_line()

        if not api_summary:
            api_summary = "api_calls=0 (local cache)"

        # 5. 可选 Emby 局部刷新（释放 115 账号锁后再发 HTTP）
        if no_emby or not cfg.emby.enabled:
            emby_status = "disabled"
        elif dry_run:
            emby_status = "dry_run_preview"
        else:
            ok_emb, emby_sent, emb_detail = notify_emby(cfg.emby, all_emby_updates, logger=logger)
            emby_status = "ok" if ok_emb else f"warn:{emb_detail}"

        # 6. 确定最终退出码（优先级：5 > 3 > 4 > 0）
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
    except (AccountLockBusyError, ConfigError):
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
        conn.close()


__all__ = [
    "AccountLockBusyError",
    "MappingAbortError",
    "MappingReport",
    "SyncRunReport",
    "run_sync",
]
