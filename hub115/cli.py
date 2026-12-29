# -*- coding: utf-8 -*-
"""
hub115 极简命令行入口：
  python3 -m hub115 [-c CONFIG] sync   [--apply] [-m NAME ...] [--no-emby] [--no-subs] [--force-delete] [-v]
  python3 -m hub115 [-c CONFIG] status [-m NAME ...] [--json]
  python3 -m hub115 [-c CONFIG] serve  [--host H] [--port P] [--allow-master-temp]
  python3 -m hub115 [-c CONFIG] proxy  [--host H] [--port P]
  python3 -m hub115 [-c CONFIG] web    [--host H] [--port P] [--reset-password]
  python3 -m hub115 [-c CONFIG] life   {status|once|run|anchor|resume|pause}
  python3 -m hub115 [-c CONFIG] drive-apply [--once] [-v]
  python3 -m hub115 [-c CONFIG] recycle-pin {status|unlock|reset}

退出码约定（多状态并存按严重度：5 > 3 > 4 > 0）：
  0  成功（含 dry-run 存在待执行变更）
  1  未预期异常
  2  配置 / 参数错误或 mapping 重叠
  3  熔断触发（列举不完整、删除超阈值或根目录中止）
  4  部分失败（单文件写盘或字幕拉取错误）
  5  115 鉴权致命错误（BatchFatalError）或 API 调用预算耗尽（BudgetExceededError）
  75 账号进程锁被占用且等待超时（供 cron 安静重试）
"""

from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import os
import shlex
import sys
from pathlib import Path
from typing import Any, Optional

from . import __version__
from .core.config import ConfigError, HubConfig, load_config
from .core.db import connect, get_status_summary
from .core.locks import AccountLockBusyError, LifeSingletonBusyError, WriteLockBusyError
from .gateway import serve_gateway
from .sync import MappingReport, SyncRunReport, run_sync
from .sync.life import LifeEngine, get_life_status_snapshot
from .sync.planner import OpKind


def _fmt_size(n: int) -> str:
    v = float(max(0, int(n)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if v < 1024.0 or unit == "TB":
            return f"{v:.1f}{unit}" if unit != "B" else f"{int(v)}B"
        v /= 1024.0
    return f"{n}B"


def _setup_logger(
    cfg: HubConfig,
    *,
    enable_file: bool,
    verbose: bool,
    file_name: str = "hub115.log",
) -> logging.Logger:
    log = logging.getLogger("hub115")
    log.setLevel(logging.DEBUG if verbose else logging.INFO)
    log.propagate = False
    for h in list(log.handlers):
        try:
            h.close()
        except Exception:
            pass
        log.removeHandler(h)

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    sh = logging.StreamHandler(sys.stderr)
    sh.setLevel(logging.DEBUG if verbose else logging.INFO)
    sh.setFormatter(fmt)
    log.addHandler(sh)

    if enable_file:
        cfg.log_dir.mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(
            cfg.log_dir / file_name,
            maxBytes=5 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        fh.setLevel(logging.DEBUG if verbose else logging.INFO)
        fh.setFormatter(fmt)
        log.addHandler(fh)
    return log


def _render_sync_report(report: SyncRunReport, *, verbose: bool) -> None:
    mode_tag = "DRY-RUN" if report.dry_run else "APPLY"
    run_lbl = "—" if report.run_id is None else str(report.run_id)
    names_lbl = ",".join(m.name for m in report.mappings) or "-"
    print(f"\n[hub115] {mode_tag}  run={run_lbl}  mappings={names_lbl}   {report.api_summary}")

    if report.fatal_error:
        print(f"! 致命中止 (exit=5): {report.fatal_error}")

    header = (
        f"{'mapping':<15} {'listed/count':<15} {'comp':<5} "
        f"{'create':>6} {'legacy':>7} {'mv_dir':>6} {'move':>6} {'rewrt':>6} {'delete':>8} "
        f"{'noop':>7} {'defer':>5} {'subs(+/=/!)':>13}"
    )
    print(header)
    print("-" * len(header))

    sample_limit = None if verbose else 20

    for mr in report.mappings:
        if mr.aborted:
            print(f"{mr.name:<15} {'ABORTED':<15} {'NO':<5} {mr.abort_reason}")
            continue
        assert mr.plan is not None and mr.result is not None
        p = mr.plan
        st = mr.result.stats
        cnt_lbl = f"{p.listed_count}/{p.reported_count if p.reported_count > 0 else '?'}"
        comp_lbl = "yes" if p.complete else "NO"
        del_lbl = f"(held:{st['delete_held']})" if p.delete_held else str(st["delete"])
        sub_plus = st["sub_fetch"] if report.dry_run else st["sub_ok"]
        sub_eq = st["sub_noop"]
        sub_err = (st["sub_conflict"] + st["sub_skip"]) if report.dry_run else (st["sub_error"] + st["sub_conflict"])
        subs_lbl = f"{sub_plus}/{sub_eq}/{sub_err}"
        print(
            f"{mr.name:<15} {cnt_lbl:<15} {comp_lbl:<5} "
            f"{st['create']:>6} {st['legacy']:>7} {st['move_dir']:>6} {st['move']:>6} {st['rewrite']:>6} {del_lbl:>8} "
            f"{st['noop']:>7} {st['defer']:>5} {subs_lbl:>13}"
        )

    # 详情、熔断、告警与错误
    for mr in report.mappings:
        if mr.aborted:
            print(f"! {mr.name}: {mr.abort_reason}")
            continue
        assert mr.plan is not None and mr.result is not None
        for t in mr.result.tripped:
            print(f"! {mr.name} [熔断]: {t}")
        st = mr.result.stats
        if st["meta_fetch"] or st["meta_skip"]:
            done = "" if report.dry_run else f" 成功={st['meta_ok']} 失败={st['meta_error']} 顺延={st['meta_defer']}"
            print(f"  {mr.name} [元数据] 本地缺少={st['meta_fetch']}{done} 跳过(超限或空文件)={st['meta_skip']}")
        for w in mr.result.warnings[: (None if verbose else 20)]:
            print(f"! {w}")
        if not verbose and len(mr.result.warnings) > 20:
            print(f"  ... 其余 {len(mr.result.warnings) - 20} 条告警已省略（加 -v 查看全部）")
        for e in mr.result.errors[: (None if verbose else 20)]:
            print(f"x {mr.name} [错误]: {e}")
        if not verbose and len(mr.result.errors) > 20:
            print(f"  ... 其余 {len(mr.result.errors) - 20} 条错误已省略（加 -v 查看全部）")

        # 操作样例展示（dry-run 默认展示每类前 20 条，-v 展示全部）
        if report.dry_run or verbose:
            _print_op_samples(mr, sample_limit=sample_limit)

    if report.emby_status == "dry_run_preview" and report.emby_preview_paths:
        n_emb = len(report.emby_preview_paths)
        print(f"[emby 预览] 预计精准刷新 {n_emb} 个目录：")
        for ep, ut in report.emby_preview_paths[: (None if verbose else 10)]:
            print(f"  - [{ut}] {ep}")
        if not verbose and n_emb > 10:
            print(f"  ... 其余 {n_emb - 10} 个目录已省略")
    elif report.emby_status != "disabled":
        print(f"[emby] status={report.emby_status} sent={report.emby_sent}")

    if report.dry_run:
        print("-> 当前为只读预览（未写盘、未改库），确认无误后加 --apply 落盘。")


def _print_op_samples(mr: MappingReport, *, sample_limit: Optional[int]) -> None:
    assert mr.plan is not None
    by_kind: dict[OpKind, list[str]] = {}
    for op in mr.plan.ops:
        if op.kind in (OpKind.MOVE_DIR, OpKind.MOVE):
            desc = f"{op.src_rel} -> {op.dst_rel} ({op.reason})"
        elif op.kind == OpKind.DELETE:
            desc = f"{op.src_rel} ({op.reason})"
        elif op.kind in (OpKind.CREATE, OpKind.REWRITE) and op.content:
            url_preview = op.content.decode("ascii", errors="replace").strip()
            desc = f"{op.dst_rel}  ==>  {url_preview}"
        else:
            desc = f"{op.dst_rel or op.fid} ({op.reason})"
        by_kind.setdefault(op.kind, []).append(desc)

    for kind in (
        OpKind.DELETE,
        OpKind.MOVE_DIR,
        OpKind.MOVE,
        OpKind.REWRITE,
        OpKind.CREATE,
        OpKind.SUB_FETCH,
        OpKind.SUB_ADOPT,
        OpKind.META_FETCH,
        OpKind.CONFLICT,
        OpKind.DEFER,
        OpKind.SKIP,
    ):
        items = by_kind.get(kind)
        if not items:
            continue
        shown = items if sample_limit is None else items[:sample_limit]
        print(f"  [{mr.name}:{kind.value}] 共 {len(items)} 项:")
        for line in shown:
            print(f"    - {line}")
        if sample_limit is not None and len(items) > sample_limit:
            print(f"    ... 其余 {len(items) - sample_limit} 项已省略（加 -v 查看全部）")


def _cmd_sync(args: argparse.Namespace) -> int:
    import signal

    cfg = load_config(args.config)
    log = _setup_logger(cfg, enable_file=bool(args.apply), verbose=bool(args.verbose))
    for w in cfg.warnings:
        log.warning(w)

    # 决策 2A：将 SIGTERM 与 Windows SIGBREAK 转为 KeyboardInterrupt，确保优雅输出进度汇总并标记同步中断
    prev_handlers: dict[int, Any] = {}

    def _raise_interrupt(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt()

    for sig_name in ("SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _raise_interrupt)
            except (OSError, ValueError, RuntimeError):
                pass

    try:
        report = run_sync(
            cfg,
            apply=bool(args.apply),
            mapping_names=args.mapping or None,
            no_emby=bool(args.no_emby),
            no_subs=bool(args.no_subs),
            adopt_strm=bool(args.adopt_strm),
            force_delete=bool(args.force_delete),
            force_refresh=bool(args.force_refresh),
            logger=log.info,
        )
    finally:
        for sig, prev in prev_handlers.items():
            try:
                signal.signal(sig, prev)
            except (OSError, ValueError, RuntimeError, TypeError):
                pass
    _render_sync_report(report, verbose=bool(args.verbose))
    if args.json_report:
        _write_json_report(Path(args.json_report), report)
    return int(report.exit_code)


def build_report_dict(report: SyncRunReport) -> dict[str, Any]:
    """将 SyncRunReport 转换为可 JSON 序列化的精简摘要（供管理面板任务历史使用）。"""
    totals: dict[str, int] = {}
    maps_out: list[dict[str, Any]] = []
    for mr in report.mappings:
        item: dict[str, Any] = {"name": mr.name, "aborted": mr.aborted, "abort_reason": mr.abort_reason}
        if mr.plan is not None and mr.result is not None:
            stats = {k: int(v) for k, v in mr.result.stats.items() if isinstance(v, int)}
            for k, v in stats.items():
                totals[k] = totals.get(k, 0) + v
            item.update(
                {
                    "listed": mr.plan.listed_count,
                    "reported": mr.plan.reported_count,
                    "complete": bool(mr.plan.complete),
                    "delete_held": bool(mr.plan.delete_held),
                    "stats": stats,
                    "tripped": list(mr.result.tripped),
                    "errors": len(mr.result.errors),
                    "warnings": len(mr.result.warnings),
                    "error_samples": list(mr.result.errors[:10]),
                }
            )
            totals["listed"] = totals.get("listed", 0) + int(mr.plan.listed_count)
        maps_out.append(item)
    return {
        "dry_run": report.dry_run,
        "run_id": report.run_id,
        "api_calls": report.api_calls,
        "api_summary": report.api_summary,
        "exit_code": report.exit_code,
        "fatal_error": report.fatal_error,
        "emby_status": report.emby_status,
        "emby_sent": report.emby_sent,
        "totals": totals,
        "mappings": maps_out,
    }


def _write_json_report(path: Path, report: SyncRunReport) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(build_report_dict(report), ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        print(f"[hub115] 写入 JSON 报告失败: {exc}", file=sys.stderr)


def _cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    if not cfg.db_path.is_file():
        payload = {
            "version": __version__,
            "db_path": str(cfg.db_path),
            "db_exists": False,
            "message": "索引数据库尚未初始化，请先运行 python3 -m hub115 sync --apply",
        }
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"[hub115 status] {payload['message']} ({cfg.db_path})")
        return 0

    conn = connect(cfg.db_path, readonly=True)
    try:
        summary = get_status_summary(conn, mapping_names=args.mapping or None)
    finally:
        conn.close()

    summary["version"] = __version__
    summary["db_path"] = str(cfg.db_path)
    summary["base_url"] = cfg.base_url

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    print(f"[hub115 v{__version__}] DB={cfg.db_path} (schema v{summary['schema_version']})  base_url={cfg.base_url}")
    if not summary["mappings"]:
        print("  尚无已同步的 mapping 记录。")
    else:
        for m in summary["mappings"]:
            v = m["videos"]
            s = m["subtitles"]
            print(
                f"  - {m['name']} (cid={m['cloud_cid']} | /{m['cloud_path']}) -> {m['local_root']}\n"
                f"      目录 {m['dirs']:,} | 视频 {v['total']:,} ({_fmt_size(v['bytes'])}, {v['by_state']}) | "
                f"字幕 {s['total']:,} ({_fmt_size(s['bytes'])}, {s['by_state']}) | 上次成功: {m['last_ok_at'] or '—'}"
            )
    if summary["recent_runs"]:
        print("  最近同步记录:")
        for r in summary["recent_runs"]:
            err_s = f" err={r['error']}" if r.get("error") else ""
            print(
                f"    #{r['id']} [{r['status']}] {r['started_at']} -> {r['finished_at'] or 'running'} "
                f"api={r['api_calls']} mappings={r['mappings']}{err_s}"
            )
    p2 = summary["phase2_pool"]
    print(
        f"  Phase 2 预留池: worker_accounts={p2['worker_accounts']} | "
        f"worker_files={p2['worker_files']} | cleanup_pending={p2['cleanup_pending_jobs']}"
    )
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    log = _setup_logger(cfg, enable_file=True, verbose=bool(args.verbose), file_name="gateway.log")
    for w in cfg.warnings:
        log.warning(w)
    return serve_gateway(
        cfg,
        host=args.host or None,
        port=args.port or None,
        allow_master_temp=bool(args.allow_master_temp),
        logger=log.info,
    )


def _cmd_proxy(args: argparse.Namespace) -> int:
    from .proxy import serve_proxy

    cfg = load_config(args.config)
    log = _setup_logger(cfg, enable_file=True, verbose=bool(args.verbose), file_name="proxy.log")
    for w in cfg.warnings:
        log.warning(w)
    return serve_proxy(cfg, host=args.host or None, port=args.port or None, logger=log)


def _cmd_web(args: argparse.Namespace) -> int:
    from .web import reset_admin_password, serve_web

    cfg = load_config(args.config)
    if args.reset_password:
        new_pwd = reset_admin_password(cfg)
        print(f"[hub115-web] 管理员密码已重置为: {new_pwd}")
        print("[hub115-web] 登录后请尽快在「系统设置」中修改。（已登录会话全部失效）")
        return 0
    log = _setup_logger(cfg, enable_file=True, verbose=bool(args.verbose), file_name="web.log")
    for w in cfg.warnings:
        log.warning(w)
    return serve_web(cfg, host=args.host or None, port=args.port or None, logger=log)


def _parse_since_ts(raw: str) -> int:
    s = str(raw or "").strip()
    if not s:
        return 0
    if s.isdigit():
        return int(s)
    from datetime import datetime

    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return int(datetime.strptime(s, fmt).timestamp())
        except ValueError:
            continue
    raise ConfigError(f"无法解析 --since 时间格式: {s!r}（支持 Unix 秒或 YYYY-MM-DD HH:MM）")


def _print_held(snap: dict[str, Any]) -> None:
    for nm, why in snap.get("held_reasons", {}).items():
        print(f"  已冻结映射: {nm}（{why}）\n    解冻: 调高 safety.max_delete_count / max_delete_ratio 后运行 hub115 sync --apply --force-refresh {shlex.quote(f'--mapping={nm}')}")


def _cmd_life(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    action = str(getattr(args, "life_action", "") or "status").strip().lower()
    if action == "status":
        snap = get_life_status_snapshot(cfg, recent_limit=int(getattr(args, "limit", 20) or 20))
        if getattr(args, "json", False):
            print(json.dumps(snap, ensure_ascii=False, indent=2))
            return 0
        st = snap["state"]
        pulls = snap["pulls"]
        print(
            f"[hub115 life] enabled={snap['enabled']} status={st.get('status')} paused={st.get('paused')} "
            f"channel={st.get('channel_eff') or cfg.life.channel} needs_full={st.get('needs_full')}"
        )
        print(
            f"  游标: poll_id=#{st.get('poll_id', 0)} applied_id=#{st.get('applied_id', 0)} | "
            f"待补拉: queued={pulls['queued']} ready={pulls['ready']} dead={pulls['dead']} | "
            f"Emby 队列: {snap['emby_pending']} | 今日命中: {snap['today_applied']}"
        )
        print(f"  监控范围（仅已启用 Emby 目录）: {', '.join(snap['monitored_mappings']) or '(无)'}")
        if snap["mapping_flags"]:
            print(f"  目录告警标记: {snap['mapping_flags']}")
        _print_held(snap)
        if st.get("last_error"):
            print(f"  最近错误: {st['last_error']}")
        if snap["recent_events"]:
            print(f"  最近 {len(snap['recent_events'])} 条受控目录事件:")
            for ev in snap["recent_events"]:
                print(
                    f"    #{ev['id']} type={ev['type']} act={ev['action']} "
                    f"map={ev['mapping_ids'] or '-'} name={ev['name']}"
                )
        return 0

    verbose = bool(getattr(args, "verbose", False))
    log = _setup_logger(cfg, enable_file=(action != "once" or not getattr(args, "dry_run", False)), verbose=verbose, file_name="life.log")
    eng = LifeEngine(cfg, logger=log.info)

    if action == "anchor":
        mode = "auto"
        since_ts = 0
        if getattr(args, "now", False):
            mode = "now"
        elif getattr(args, "since", ""):
            mode = "since"
            since_ts = _parse_since_ts(args.since)
        res = eng.anchor(mode=mode, since_ts=since_ts)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if action == "resume":
        st = eng.resume()
        print(f"[hub115 life] 已恢复监听 (status={st.get('status')}, paused={st.get('paused')})")
        _print_held(get_life_status_snapshot(cfg, recent_limit=0))
        return 0

    if action == "pause":
        st = eng.pause()
        print(f"[hub115 life] 已暂停监听 (status={st.get('status')}, paused={st.get('paused')})")
        return 0

    if action == "run":
        return eng.run_forever()

    # action == "once"
    rep = eng.tick(force=bool(getattr(args, "force", False)), dry_run=bool(getattr(args, "dry_run", False)))
    print(
        f"[hub115 life once] status={rep.status} ch={rep.channel or cfg.life.channel} "
        f"polled={rep.polled_new}/{rep.polled_raw} applied={rep.applied_events} "
        f"outside_purged={rep.outside_purged} pulls={rep.pulls_fetched}/{rep.pulls_merged} "
        f"strm(+{rep.strm_create}/~{rep.strm_rewrite}/->{rep.strm_move}/-{rep.strm_delete}) "
        f"emby={rep.emby_sent} api={rep.api_calls} ({rep.duration_sec:.2f}s)"
    )
    if rep.error:
        print(f"  detail: {rep.error}", file=sys.stderr)
    jpath = getattr(args, "json_report", "")
    if jpath:
        p = Path(jpath)
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(p.name + ".tmp")
            tmp.write_text(json.dumps(rep.to_dict(), ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, p)
        except OSError as exc:
            print(f"[hub115 life] 写入 JSON 报告失败: {exc}", file=sys.stderr)
    return int(rep.exit_code)


def _cmd_drive_apply(args: argparse.Namespace) -> int:
    from .drive.linkage import apply_pending_fs_ops

    cfg = load_config(args.config)
    log = _setup_logger(cfg, enable_file=True, verbose=bool(getattr(args, "verbose", False)), file_name="life.log")
    res = apply_pending_fs_ops(cfg, logger=log.info)
    if res.get("processed", 0) > 0:
        print(
            f"[hub115 drive-apply] processed={res['processed']} applied={res['applied']} "
            f"held={res['held']} needs_sync={res['needs_sync']} failed={res['failed']} emby={res['emby_sent']}"
        )
    return int(res.get("exit_code") or 0)


def _cmd_gd_rapid(args: argparse.Namespace) -> int:
    from .rapid import RapidEngine, rapid_job_list

    cfg = load_config(args.config)
    action = str(getattr(args, "rapid_action", "") or "list").strip().lower()
    if action == "run":
        jid = int(getattr(args, "job", 0) or 0)
        if jid <= 0:
            raise ConfigError("请指定有效的 --job 任务 ID")
        log = _setup_logger(cfg, enable_file=True, verbose=bool(getattr(args, "verbose", False)), file_name="rapid.log")
        # 根据任务的源/目标端点智能路由：仅 GD -> 115 主账号（account_id==0）沿用原生高速 RapidEngine，其余全组合（含 115 副号）走 UniversalTransferEngine
        src_kind, dst_kind, dst_aid = "gdrive", "115", 0
        if cfg.db_path.is_file():
            conn_r = connect(cfg.db_path, readonly=True)
            try:
                from .rapid import rapid_job_get
                jrow = rapid_job_get(conn_r, jid)
                if jrow is not None:
                    src_kind = str(jrow.get("src_kind") or "gdrive")
                    dst_kind = str(jrow.get("dst_kind") or "115")
                    dst_ep_r = jrow.get("dst_endpoint") if isinstance(jrow.get("dst_endpoint"), dict) else {}
                    dst_aid = int(dst_ep_r.get("account_id") or 0)
            finally:
                conn_r.close()
        if src_kind == "gdrive" and dst_kind == "115" and dst_aid == 0:
            return RapidEngine(cfg, jid, logger=log.info).run()
        from .backup.transfer_engine import UniversalTransferEngine

        return UniversalTransferEngine(cfg, jid, logger=log.info).run()

    # list
    if not cfg.db_path.is_file():
        print("[]" if getattr(args, "json", False) else "[hub115 gd-rapid] 数据库尚未初始化")
        return 0
    conn = connect(cfg.db_path, readonly=True)
    try:
        jobs = rapid_job_list(conn, active_only=bool(getattr(args, "active", False)), limit=50)
    finally:
        conn.close()
    if getattr(args, "json", False):
        print(json.dumps(jobs, ensure_ascii=False, indent=2))
        return 0
    if not jobs:
        print("[hub115 gd-rapid] 暂无秒传任务")
        return 0
    for j in jobs:
        print(
            f"  #{j['id']} [{j['state']}] {j.get('drive_name') or j.get('drive_id')} -> {j.get('dst_path') or j.get('dst_cid')} | "
            f"{j['n_done']}/{j['n_total']} (ok={j['n_ok']} exists={j['n_exists']} miss={j['n_miss']} fail={j['n_failed']})"
        )
    return 0


def _cmd_gd(args: argparse.Namespace) -> int:
    from .clouds.gdrive import GDriveBrowseService
    from .clouds.registry import CloudRegistry

    cfg = load_config(args.config)
    action = str(getattr(args, "gd_action", "") or "test").strip().lower()
    if action == "test":
        did = int(getattr(args, "drive", 0) or 0)
        if did <= 0:
            raise ConfigError("请通过 --drive 指定要测试的 Google Drive ID")
        reg = CloudRegistry(lambda: cfg)
        svc = GDriveBrowseService(reg)
        try:
            res = svc.test_connection({"id": did})
        finally:
            svc.close()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    return 0


def _cmd_meta_upload(args: argparse.Namespace) -> int:
    from .sync.meta_upload import run_meta_upload

    cfg = load_config(args.config)
    run_meta_upload(cfg, logger=_setup_logger(cfg, enable_file=True, verbose=False).info)
    return 0


def _cmd_backup(args: argparse.Namespace) -> int:
    from .backup import gc_orphan_upload_sessions
    from .rapid.quota import QuotaLedger, resolve_master_uid

    cfg = load_config(args.config)
    action = str(getattr(args, "backup_action", "") or "quota").strip().lower()
    uid = resolve_master_uid(cfg)
    ledger = QuotaLedger(
        daily_limit_bytes=cfg.backup.daily_limit_bytes,
        window_slack_min=cfg.backup.window_slack_min,
    )
    if action == "gc":
        log = _setup_logger(cfg, enable_file=False, verbose=bool(getattr(args, "verbose", False)))
        raw_h = int(getattr(args, "max_age_hours", 48) or 48)
        eff_h = max(24, raw_h)
        n_oss = gc_orphan_upload_sessions(cfg, max_age_hours=eff_h, logger=log.info)
        n_res = 0
        if cfg.db_path.is_file():
            conn = connect(cfg.db_path, readonly=False)
            try:
                n_res = ledger.gc_stale(conn)
            finally:
                conn.close()
        print(f"[hub115 backup gc] 已清理残留 OSS 分片会话: {n_oss} 个 | 回收失效配额预占: {n_res} 条")
        return 0

    # quota
    if not cfg.db_path.is_file():
        print("{}" if getattr(args, "json", False) else "[hub115 backup quota] 数据库尚未初始化")
        return 0
    conn = connect(cfg.db_path, readonly=True)
    try:
        snap = ledger.get_snapshot(conn, uid)
    finally:
        conn.close()
    if getattr(args, "json", False):
        print(json.dumps(snap, ensure_ascii=False, indent=2))
        return 0
    used_gb = snap["used_bytes"] / 1e9
    res_gb = snap["reserved_bytes"] / 1e9
    lim_gb = snap["limit_bytes"] / 1e9
    rem_gb = snap["remaining_bytes"] / 1e9
    print(
        f"[hub115 backup quota] uid={snap['uid']} | 24h 非秒传实体上传配额: "
        f"已用 {used_gb:.2f} GB + 预占 {res_gb:.2f} GB / 上限 {lim_gb:.0f} GB (剩余 {rem_gb:.2f} GB, {snap['pct']}%)"
    )
    if snap.get("next_release_at"):
        from datetime import datetime

        rel_str = datetime.fromtimestamp(int(snap["next_release_at"])).strftime("%Y-%m-%d %H:%M:%S")
        print(f"  最早释放窗口: {rel_str} (释放约 {snap['next_release_bytes'] / 1e9:.2f} GB)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="python3 -m hub115",
        description=f"hub115 v{__version__} — 开源零依赖 115 多云备份、STRM 同步与 Emby 302 播放中枢（纯 Python 标准库）",
    )
    ap.add_argument(
        "-c",
        "--config",
        default="",
        help="配置文件路径（默认读取 $HUB115_CONFIG 或 hub115/config.json）",
    )
    sub = ap.add_subparsers(dest="cmd")

    p_sync = sub.add_parser("sync", help="执行目录树拉取与本地差量 STRM/字幕同步（默认只读 dry-run）")
    p_sync.add_argument("--apply", action="store_true", help="真正写盘与更新 SQLite 索引（默认仅只读预览）")
    p_sync.add_argument("-m", "--mapping", action="append", default=[], help="仅同步指定 mapping 名称（可重复传入）")
    p_sync.add_argument("--no-emby", action="store_true", help="本次跳过 Emby 局部刷新")
    p_sync.add_argument("--no-subs", action="store_true", help="本次跳过外挂字幕同步（保留已同步字幕不删除）")
    p_sync.add_argument("--adopt-strm", action="store_true", help="本次强制接管/升级已有旧 STRM 为最新 SHA-1 格式（默认保留原 mtime 防 Emby 重扫）")
    p_sync.add_argument("--force-delete", action="store_true", help="覆盖删除比例/数量熔断（列举不完整时依然禁止删除）")
    p_sync.add_argument("-f", "--force-refresh", action="store_true", help="强制从 115 云端重新拉取目录树并更新本地缓存（默认优先复用缓存极速写 STRM）")
    p_sync.add_argument("-v", "--verbose", action="store_true", help="打印全部变更明细与调试日志")
    p_sync.add_argument("--json-report", default="", help="同步结束后将精简 JSON 摘要写入指定文件（供管理面板使用）")
    p_sync.set_defaults(func=_cmd_sync)

    p_up = sub.add_parser("meta-upload", help="把 STRM 目录里新生成的 .nfo / 图片补传到 115（需在配置中开启；单轮执行）")
    p_up.set_defaults(func=_cmd_meta_upload)

    p_st = sub.add_parser("status", help="只读查看本地 SQLite 索引统计与最近运行记录（不联网、不加锁）")
    p_st.add_argument("-m", "--mapping", action="append", default=[], help="仅查看指定 mapping 名称（可重复传入）")
    p_st.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_st.set_defaults(func=_cmd_status)

    p_srv = sub.add_parser("serve", help="启动轻量 302 直链网关（支持 Emby ffprobe 扫 MediaInfo 与播放器 302）")
    p_srv.add_argument("--host", default="", help="覆盖配置中的监听地址（默认 127.0.0.1）")
    p_srv.add_argument("--port", type=int, default=0, help="覆盖配置中的监听端口（默认 8098）")
    p_srv.add_argument(
        "--allow-master-temp",
        action="store_true",
        help="允许使用大号 Cookie 临时服务本机 302（供 Emby MediaInfo 扫描验证）",
    )
    p_srv.add_argument("-v", "--verbose", action="store_true", help="打印详细请求日志")
    p_srv.set_defaults(func=_cmd_serve)

    p_px = sub.add_parser("proxy", help="启动 Phase 2 Emby 反向代理、小号 302 播放路由与 /hub/ 用户中心")
    p_px.add_argument("--host", default="", help="覆盖配置中的监听地址（默认 0.0.0.0）")
    p_px.add_argument("--port", type=int, default=0, help="覆盖配置中的监听端口（默认 8116）")
    p_px.add_argument("-v", "--verbose", action="store_true", help="打印详细请求日志")
    p_px.set_defaults(func=_cmd_proxy)

    p_web = sub.add_parser("web", help="启动 Web 管理面板（同步控制、映射管理、定时计划、日志与播放网关监控）")
    p_web.add_argument("--host", default="", help="覆盖配置中的监听地址（默认 0.0.0.0）")
    p_web.add_argument("--port", type=int, default=0, help="覆盖配置中的监听端口（默认 8115）")
    p_web.add_argument("--reset-password", action="store_true", help="重置管理员密码为随机密码并打印后退出")
    p_web.add_argument("-v", "--verbose", action="store_true", help="打印详细请求日志")
    p_web.set_defaults(func=_cmd_web)

    p_life = sub.add_parser("life", help="115 生活事件实时增量同步（仅监控已启用 Emby 目录，配合全量兜底）")
    life_sub = p_life.add_subparsers(dest="life_action")

    p_ls = life_sub.add_parser("status", help="只读查看生活事件游标、待补拉队列与最近命中事件")
    p_ls.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_ls.add_argument("--limit", type=int, default=20, help="显示最近受控目录事件条数（默认 20）")
    p_ls.set_defaults(func=_cmd_life)

    p_lo = life_sub.add_parser("once", help="执行单轮生活事件增量同步并退出")
    p_lo.add_argument("--dry-run", action="store_true", help="只读试跑，不写库不写盘")
    p_lo.add_argument("--force", action="store_true", help="忽略退避倒计时立即拉取")
    p_lo.add_argument("--json-report", default="", help="将本轮 JSON 报告写入指定文件")
    p_lo.add_argument("-v", "--verbose", action="store_true", help="打印详细日志")
    p_lo.set_defaults(func=_cmd_life)

    p_lr = life_sub.add_parser("run", help="前台常驻生活事件增量守护（适用于无 Web 面板部署）")
    p_lr.add_argument("-v", "--verbose", action="store_true", help="打印详细日志")
    p_lr.set_defaults(func=_cmd_life)

    p_la = life_sub.add_parser("anchor", help="锚定生活事件游标（默认 auto，零重拉平滑接入现有库）")
    la_grp = p_la.add_mutually_exclusive_group()
    la_grp.add_argument("--auto", action="store_true", help="自动检测 tree_cache 缺口决定回补或锚定当前")
    la_grp.add_argument("--now", action="store_true", help="直接锚定至当前最新事件并由夜间全量兜底")
    la_grp.add_argument("--since", default="", help="从指定时间起回放（Unix 秒或 'YYYY-MM-DD HH:MM'）")
    p_la.add_argument("-v", "--verbose", action="store_true", help="打印详细日志")
    p_la.set_defaults(func=_cmd_life)

    p_lres = life_sub.add_parser("resume", help="清除暂停或熔断状态，恢复实时增量监听")
    p_lres.set_defaults(func=_cmd_life)

    p_lp = life_sub.add_parser("pause", help="手动暂停生活事件监听")
    p_lp.set_defaults(func=_cmd_life)

    p_life.set_defaults(func=_cmd_life, life_action="status", json=False, limit=20)

    p_da = sub.add_parser("drive-apply", help="将云盘面板写操作持久化台账（fs_ops）实时联动至本地 STRM 与 Emby")
    p_da.add_argument("--once", action="store_true", help="消费当前全部待处理操作后立即退出（默认行为）")
    p_da.add_argument("-v", "--verbose", action="store_true", help="打印详细日志")
    p_da.set_defaults(func=_cmd_drive_apply)

    p_gr = sub.add_parser("gd-rapid", help="Google Drive -> 115 纯 4.0 秒传任务执行与查询")
    gr_sub = p_gr.add_subparsers(dest="rapid_action")
    p_gr_run = gr_sub.add_parser("run", help="执行指定 ID 的跨云秒传任务")
    p_gr_run.add_argument("--job", type=int, required=True, help="秒传任务 ID")
    p_gr_run.add_argument("-v", "--verbose", action="store_true", help="打印详细日志")
    p_gr_run.set_defaults(func=_cmd_gd_rapid)
    p_gr_ls = gr_sub.add_parser("list", help="列出历史与活跃的跨云秒传任务")
    p_gr_ls.add_argument("--active", action="store_true", help="仅显示活跃任务")
    p_gr_ls.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_gr_ls.set_defaults(func=_cmd_gd_rapid)
    p_gr.set_defaults(func=_cmd_gd_rapid, rapid_action="list", active=False, json=False)

    p_gd = sub.add_parser("gd", help="Google Drive 连通性诊断工具")
    gd_sub = p_gd.add_subparsers(dest="gd_action")
    p_gd_t = gd_sub.add_parser("test", help="分阶段测试指定 Google Drive 连接与代理延迟")
    p_gd_t.add_argument("--drive", type=int, required=True, help="cloud_drives 表中的云盘 ID")
    p_gd_t.set_defaults(func=_cmd_gd)
    p_gd.set_defaults(func=_cmd_gd, gd_action="test", drive=0)

    p_bk = sub.add_parser("backup", help="GD -> 115 备份 24h 实体上传配额查看与 OSS 孤儿分片回收")
    bk_sub = p_bk.add_subparsers(dest="backup_action")
    p_bk_q = bk_sub.add_parser("quota", help="查看当前滚动 24 小时非秒传实体上传配额与释放预测")
    p_bk_q.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_bk_q.set_defaults(func=_cmd_backup)
    p_bk_gc = bk_sub.add_parser("gc", help="清理已终止/失败/超期任务的阿里云 OSS 孤儿分片会话与僵尸预占")
    p_bk_gc.add_argument("--max-age-hours", type=int, default=48, help="超期孤儿会话小时阈值（默认 48，最小 24）")
    p_bk_gc.add_argument("-v", "--verbose", action="store_true", help="打印详细日志")
    p_bk_gc.set_defaults(func=_cmd_backup)
    p_bk.set_defaults(func=_cmd_backup, backup_action="quota", json=False)

    p_td = sub.add_parser("tidy", help="115 网盘媒体智能整理子进程入口、离线库自检与独立回滚")
    td_sub = p_td.add_subparsers(dest="tidy_action")
    p_td_run = td_sub.add_parser("run", help="执行 tidy_jobs 表中的指定整理或离线库导入作业")
    p_td_run.add_argument("--job", type=int, required=True, help="tidy_jobs 表中的作业 ID")
    p_td_run.set_defaults(func=_cmd_tidy)
    p_td_st = td_sub.add_parser("selftest", help="检查媒体整理零依赖环境、SQLite FTS5 trigram 与繁简后端")
    p_td_st.set_defaults(func=_cmd_tidy)
    p_td_un = td_sub.add_parser("undo-cloud", help="按 ops_115_*.jsonl 执行 115 云端无损逆向回滚")
    p_td_un.add_argument("ops_log", help="ops_115_*.jsonl 文件路径")
    p_td_un.set_defaults(func=_cmd_tidy)
    p_td.set_defaults(func=_cmd_tidy, tidy_action="selftest")

    p_rpin = sub.add_parser("recycle-pin", help="管理 hub115 本地 6 位回收站安全密码（与 115 官方回收站密码无关）")
    rpin_sub = p_rpin.add_subparsers(dest="rpin_action")
    p_rp_st = rpin_sub.add_parser("status", help="查看本地安全密码设置与锁定状态（不联网）")
    p_rp_st.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_rp_st.set_defaults(func=_cmd_recycle_pin)
    p_rp_ul = rpin_sub.add_parser("unlock", help="解除本地安全密码锁定状态（保留现有密码）")
    p_rp_ul.set_defaults(func=_cmd_recycle_pin)
    p_rp_rs = rpin_sub.add_parser("reset", help="清除本地安全密码哈希（下次删除/清空时在 Web 界面重新设置）")
    p_rp_rs.add_argument("--yes", "-y", action="store_true", help="跳过交互确认直接重置")
    p_rp_rs.set_defaults(func=_cmd_recycle_pin)
    p_rpin.set_defaults(func=_cmd_recycle_pin, rpin_action="status", json=False, yes=False)

    p_cfg = sub.add_parser("config", help="hub115 主流配置与云盘凭据跨机导出、导入及本机回滚快照管理")
    cfg_sub = p_cfg.add_subparsers(dest="cfg_action")

    p_ce = cfg_sub.add_parser("export", help="导出加密迁移包 (.h115cfg) 或脱敏 JSON（口令仅支持交互输入或文件读取）")
    p_ce.add_argument("-o", "--output", required=True, help="输出文件路径")
    p_ce.add_argument("--redact", action="store_true", help="导出不含凭据的脱敏 JSON（不可用于换机还原）")
    p_ce.add_argument("--modules", default="", help="逗号分隔的模块名，留空导出默认全部主流模块")
    p_ce.add_argument("--passphrase-file", default="", help="从指定文件读取加密口令（严禁通过命令行明文传口令）")
    p_ce.add_argument("--include-open-token", action="store_true", help="一并打包 open-token-115.json（默认有 Cookie 时跳过防双机互顶）")
    p_ce.set_defaults(func=_cmd_config)

    p_ci = cfg_sub.add_parser("import", help="从 .h115cfg 加密迁移包预演并导入配置（自动创建回滚快照）")
    p_ci.add_argument("-i", "--input", required=True, help="迁移包 .h115cfg 路径")
    p_ci.add_argument("--passphrase-file", default="", help="从指定文件读取解密口令")
    p_ci.add_argument("--modules", default="", help="逗号分隔的待导入模块，留空按默认规则")
    p_ci.add_argument("--strategy", choices=("merge", "overwrite"), default="merge", help="列表类数据策略：merge（默认，保留本机新增缺失）或 overwrite（覆盖）")
    p_ci.add_argument("--param-strategy", choices=("apply", "keep"), default="apply", help="参数类配置策略：apply（默认采用备份）或 keep（保留本机）")
    p_ci.add_argument("--path-map", action="append", default=[], help="本地路径前缀替换，格式 SRC=DST（可重复传入）")
    p_ci.add_argument("--no-pause-automation", action="store_true", help="导入后不暂停定时计划/实时增量/备份规则（仅确认旧机已停用时使用）")
    p_ci.add_argument("--allow-uid-mismatch", action="store_true", help="允许 115 主账号 UID 不一致时仍导入原数字 CID 引用")
    p_ci.add_argument("--dry-run", action="store_true", help="仅预演变更，不写入磁盘与数据库")
    p_ci.add_argument("--yes", "-y", action="store_true", help="跳过交互确认直接执行导入")
    p_ci.set_defaults(func=_cmd_config)

    p_cs = cfg_sub.add_parser("snapshots", help="查看、恢复或删除本机自动回滚快照")
    cs_sub = p_cs.add_subparsers(dest="snap_action")
    p_csl = cs_sub.add_parser("list", help="列出本机可用回滚快照")
    p_csl.set_defaults(func=_cmd_config, cfg_action="snapshots", snap_action="list")
    p_csr = cs_sub.add_parser("restore", help="从指定本机快照一键回滚")
    p_csr.add_argument("snapshot_id", help="快照 ID")
    p_csr.add_argument("--yes", "-y", action="store_true", help="跳过交互确认直接恢复")
    p_csr.set_defaults(func=_cmd_config, cfg_action="snapshots", snap_action="restore")
    p_csd = cs_sub.add_parser("delete", help="删除指定快照")
    p_csd.add_argument("snapshot_id", help="快照 ID")
    p_csd.set_defaults(func=_cmd_config, cfg_action="snapshots", snap_action="delete")
    p_cs.set_defaults(func=_cmd_config, cfg_action="snapshots", snap_action="list")
    p_cfg.set_defaults(func=_cmd_config, cfg_action="snapshots", snap_action="list")

    return ap


def _cmd_tidy(args: argparse.Namespace) -> int:
    act = getattr(args, "tidy_action", "selftest") or "selftest"
    if act == "selftest":
        from .tidy.selftest import run_selftest

        res = run_selftest()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    cfg = load_config(args.config)
    if act == "run":
        from .tidy.worker import run_tidy_job

        return int(run_tidy_job(cfg, int(args.job)))
    if act == "undo-cloud":
        from api115 import create_client
        from api115.undo import undo_115_ops_log
        from .core.locks import acquire_lock_with_wait

        api, gate = create_client(
            cookie_path=cfg.account.cookie_path,
            auth_cookie_path=cfg.account.auth_cookie_path,
            open_token_path=cfg.account.open_token_path,
            open_app_id=cfg.account.open_app_id,
            cookie_only=cfg.account.cookie_only,
            rate=cfg.account.rate,
        )
        try:
            acct_lock = acquire_lock_with_wait(
                api.user_id,
                wait_seconds=max(60.0, float(cfg.account.lock_wait_seconds or 0.0)),
                busy_exc_cls=AccountLockBusyError,
                label="115 账号锁",
            )
            try:
                res = undo_115_ops_log(str(args.ops_log), api)
            finally:
                acct_lock.__exit__(None, None, None)
            return 0 if int(res.get("failed") or 0) == 0 else 4
        finally:
            gate.close()
    return 2


def _cmd_recycle_pin(args: argparse.Namespace) -> int:
    from .vault import RecyclePinStore, Vault

    cfg = load_config(args.config)
    act = str(getattr(args, "rpin_action", "status") or "status").strip().lower()
    pin_path = cfg.db_path.parent / "recycle_pin.json"

    def _safe_pepper() -> bytes:
        kp = cfg.proxy.vault_key_path
        if not kp.is_file():
            raise FileNotFoundError(str(kp))
        return Vault(kp).pepper

    store = RecyclePinStore(pin_path, pepper_fn=_safe_pepper if act == "status" else None)
    note = "（说明：此为 hub115 本地 6 位安全密码，与 115 官方回收站密码完全无关）"

    if act == "status":
        st = store.status(check_pepper=cfg.proxy.vault_key_path.is_file())
        if getattr(args, "json", False):
            print(json.dumps({"path": str(pin_path), **st}, ensure_ascii=False, indent=2))
            return 0
        print(f"[hub115 recycle-pin] 文件: {pin_path} {note}")
        print(f"  已设置: {'是' if st['set'] else '否'}")
        if st["needs_reset"]:
            print("  密钥状态: 本地加密主密钥已变更，需要执行 `python -m hub115 recycle-pin reset` 重置")
        if st["locked"]:
            print(f"  锁定状态: 已锁定（剩余 {st['retry_after']} 秒，可执行 `python -m hub115 recycle-pin unlock` 立即解锁）")
        else:
            print(f"  锁定状态: 正常（当前剩余可尝试次数: {st['remaining_attempts']}）")
        return 0

    if act == "unlock":
        st = store.unlock()
        print(f"[hub115 recycle-pin] 已解除锁定并清零失败计数 {note}")
        print(f"  已设置: {'是' if st['set'] else '否'}，剩余可尝试次数: {st['remaining_attempts']}")
        return 0

    if act == "reset":
        if not getattr(args, "yes", False):
            if not sys.stdin.isatty():
                print("[hub115 recycle-pin] 非交互终端请添加 --yes 参数确认重置", file=sys.stderr)
                return 2
            ans = input(f"确认重置 hub115 本地 6 位回收站安全密码？{note} [y/N]: ").strip().lower()
            if ans not in ("y", "yes"):
                print("[hub115 recycle-pin] 已取消重置")
                return 0
        store.reset()
        print(f"[hub115 recycle-pin] 已清除本地安全密码，下次执行彻底删除/清空回收站时由 Web 界面引导重新设置 {note}")
        return 0

    return 2


def _read_cli_passphrase(path_str: str, *, confirm: bool = False) -> str:
    import getpass

    if path_str:
        p = Path(path_str)
        if not p.is_file():
            raise ValueError(f"口令文件不存在: {p}")
        return p.read_text(encoding="utf-8").strip("\r\n")
    if not sys.stdin.isatty():
        raise ValueError("非交互终端请使用 --passphrase-file 提供口令文件")
    pw = getpass.getpass("请输入迁移包加密口令: ")
    if confirm:
        pw2 = getpass.getpass("请再次输入口令确认: ")
        if pw != pw2:
            raise ValueError("两次输入的口令不一致")
    return pw


def _cmd_config(args: argparse.Namespace) -> int:
    from .configpack import (
        ImportOptions,
        PathRule,
        apply_plan,
        build_payload,
        build_plan,
        decode_package,
        delete_snapshot,
        encode_package,
        list_snapshots,
        load_snapshot_payload,
        MODULE_ORDER,
    )
    from .vault import Vault
    from .web.config_store import ConfigStore

    cfg = load_config(args.config)
    vault = Vault(cfg.proxy.vault_key_path)
    act = str(getattr(args, "cfg_action", "snapshots") or "snapshots").strip().lower()

    if act == "export":
        mods = [x.strip() for x in str(getattr(args, "modules", "") or "").split(",") if x.strip()] or None
        redact = bool(getattr(args, "redact", False))
        out_p = Path(str(args.output))
        out_p.parent.mkdir(parents=True, exist_ok=True)
        payload = build_payload(
            cfg,
            vault,
            mods,
            redact=redact,
            include_open_token=bool(getattr(args, "include_open_token", False)),
        )
        if redact:
            out_p.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(f"[hub115 config] 已导出脱敏 JSON: {out_p}")
            return 0
        pw = _read_cli_passphrase(str(getattr(args, "passphrase_file", "") or ""), confirm=True)
        blob = encode_package(payload, pw)
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
        fd = os.open(str(out_p), flags, 0o600)
        try:
            os.write(fd, blob)
            os.fsync(fd)
        finally:
            os.close(fd)
        print(f"[hub115 config] 已导出加密迁移包: {out_p} ({len(blob)} 字节)")
        return 0

    if act == "import":
        in_p = Path(str(args.input))
        if not in_p.is_file():
            print(f"[hub115 config] 文件不存在: {in_p}", file=sys.stderr)
            return 2
        pw = _read_cli_passphrase(str(getattr(args, "passphrase_file", "") or ""), confirm=False)
        payload = decode_package(in_p.read_bytes(), pw)
        avail = list((payload.get("manifest") or {}).get("modules") or [])
        mods_arg = str(getattr(args, "modules", "") or "").strip()
        path_rules: list[PathRule] = []
        for pm in getattr(args, "path_map", None) or []:
            if "=" not in str(pm):
                print(f"[hub115 config] --path-map 格式应为 SRC=DST: {pm!r}", file=sys.stderr)
                return 2
            s, d = str(pm).split("=", 1)
            path_rules.append(PathRule(s.strip(), d.strip()))
        opts = ImportOptions.from_dict(
            {
                "modules": [x.strip() for x in mods_arg.split(",") if x.strip()] if mods_arg else None,
                "list_strategy": args.strategy,
                "param_strategy": args.param_strategy,
                "path_rules": path_rules,
                "pause_automation": not bool(getattr(args, "no_pause_automation", False)),
                "allow_uid_mismatch": bool(getattr(args, "allow_uid_mismatch", False)),
            },
            avail,
        )
        plan = build_plan(cfg, vault, payload, opts)
        pv = plan.preview
        sm = pv["summary"]
        print(
            f"[hub115 config] 预演摘要: 新增 {sm['add']} / 更新 {sm['update']} / 保留 {sm['keep']} / "
            f"删除 {sm['delete']} / 跳过 {sm['skip']}"
        )
        for w in pv.get("warnings") or []:
            print(f"  [告警] {w}")
        for b in pv.get("blocking_errors") or []:
            print(f"  [阻断] {b}", file=sys.stderr)
        if not pv.get("can_apply"):
            return 2
        if getattr(args, "dry_run", False):
            print("[hub115 config] dry-run 完成，未写入任何修改")
            return 0
        if not getattr(args, "yes", False):
            if not sys.stdin.isatty():
                print("[hub115 config] 非交互终端请添加 --yes 确认导入", file=sys.stderr)
                return 2
            ans = input("确认执行配置导入？（执行前将自动保存本机回滚快照）[y/N]: ").strip().lower()
            if ans not in ("y", "yes"):
                print("[hub115 config] 已取消导入")
                return 0
        store = ConfigStore(cfg.config_path)
        rep = apply_plan(cfg, vault, store, plan, create_auto_snapshot=True, snapshot_reason="cli_before_import")
        snap = rep.get("snapshot") or {}
        print(f"[hub115 config] 导入完成 (import_id={rep['import_id']}，已留存回滚快照: {snap.get('id') or '无'})")
        for rr in rep.get("restart_reasons") or []:
            print(f"  [重启提示] {rr}")
        return 0

    if act == "snapshots":
        sact = str(getattr(args, "snap_action", "list") or "list").strip().lower()
        if sact == "list":
            snaps = list_snapshots(cfg)
            if not snaps:
                print("[hub115 config] 当前没有本机回滚快照")
                return 0
            for s in snaps:
                print(f"  {s['id']}  {s.get('created_at','')}  v{s.get('app_version','')}  {s.get('reason','')}  ({s.get('size_bytes',0)} B)")
            return 0
        if sact == "delete":
            ok = delete_snapshot(cfg, str(args.snapshot_id))
            print(f"[hub115 config] {'已删除' if ok else '未找到'}快照: {args.snapshot_id}")
            return 0 if ok else 1
        if sact == "restore":
            sid = str(args.snapshot_id)
            if not getattr(args, "yes", False):
                if not sys.stdin.isatty():
                    print("[hub115 config] 非交互终端请添加 --yes 确认恢复", file=sys.stderr)
                    return 2
                ans = input(f"确认将本机配置回滚到快照 {sid}？[y/N]: ").strip().lower()
                if ans not in ("y", "yes"):
                    print("[hub115 config] 已取消恢复")
                    return 0
            payload = load_snapshot_payload(cfg, vault, sid)
            avail = list((payload.get("manifest") or {}).get("modules") or MODULE_ORDER)
            opts = ImportOptions(
                modules=avail,
                list_strategy="overwrite",
                param_strategy="apply",
                pause_automation=False,
                import_open_token=True,
                allow_uid_mismatch=True,
                is_snapshot_restore=True,
            )
            plan = build_plan(cfg, vault, payload, opts)
            store = ConfigStore(cfg.config_path)
            rep = apply_plan(cfg, vault, store, plan, create_auto_snapshot=True, snapshot_reason=f"cli_before_restore_{sid[:15]}")
            print(f"[hub115 config] 快照 {sid} 恢复完成 (import_id={rep['import_id']})")
            return 0
    return 2


_SUBCOMMANDS = frozenset({"meta-upload", "sync", "status", "serve", "proxy", "web", "life", "drive-apply", "gd-rapid", "gd", "backup", "tidy", "recycle-pin", "config"})


def _configure_stdio_safe() -> None:
    """Windows 非 UTF-8 控制台下防止打印特殊云端文件名或 Emoji 抛 UnicodeEncodeError。"""
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(errors="replace")
            except Exception:
                pass


def _inject_default_subcommand(raw_argv: list[str]) -> list[str]:
    """未显式写子命令时自动补 sync，完整兼容 -c PATH / -cPATH / --config=PATH / -h / status。"""
    if not raw_argv:
        return ["sync"]
    i = 0
    prefix: list[str] = []
    while i < len(raw_argv):
        tok = raw_argv[i]
        if tok in ("-h", "--help"):
            return raw_argv
        if tok in ("-c", "--config"):
            prefix.append(tok)
            if i + 1 < len(raw_argv):
                prefix.append(raw_argv[i + 1])
                i += 2
            else:
                i += 1
            continue
        if tok.startswith("--config=") or (tok.startswith("-c") and len(tok) > 2):
            prefix.append(tok)
            i += 1
            continue
        if tok in _SUBCOMMANDS:
            return raw_argv
        return [*prefix, "sync", *raw_argv[i:]]
    return [*prefix, "sync"]


def main(argv: Optional[list[str]] = None) -> int:
    _configure_stdio_safe()
    ap = build_parser()
    raw_argv = _inject_default_subcommand(list(sys.argv[1:] if argv is None else argv))

    args = ap.parse_args(raw_argv)
    if not getattr(args, "func", None):
        ap.print_help()
        return 2

    # 进程启动加载配置前先检查是否有未完成的配置迁移日志，自动收尾或回滚文件
    if getattr(args, "config", None):
        try:
            from .configpack.applier import recover_pending

            rec_st = recover_pending(Path(args.config))
            if rec_st == "rolled_back":
                print("[hub115] 检测到上次配置导入中途中断，已自动回滚并恢复原配置文件", file=sys.stderr)
        except Exception:
            pass

    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        print("\n[hub115] 已中断", file=sys.stderr)
        return 130
    except ConfigError as exc:
        print(f"[hub115 配置错误] {exc}", file=sys.stderr)
        return 2
    except (AccountLockBusyError, WriteLockBusyError, LifeSingletonBusyError) as exc:
        print(f"[hub115 进程锁忙碌] {exc}", file=sys.stderr)
        return 75
    except Exception as exc:
        print(f"[hub115 异常] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


__all__ = ["build_parser", "build_report_dict", "main"]
