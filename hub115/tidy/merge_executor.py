# -*- coding: utf-8 -*-
"""
115 已整理目录合并入库与跨库洗版执行引擎（merge_executor.py）。

执行阶段（遵守全局锁序 A -> W，全部写操作记入 ops_115_<run_id>.jsonl 支持断点续跑与移动类逆向归位）：
  - M0 创建目标目录（按段幂等建目录，完整记录新建中间目录用于 fs_ops 零 API 挂载）
  - M1 实盘校验（对源目录与受影响的旧库作品目录拉取 live 子项，校验存在性与防同名冲突）
  - M2 批量搬运胜出视频 / 伴随字幕 / 花絮至目标库（200/批，复用 batch_move 防冲突保护）
  - M3 Fail-Closed 胜出者验收（严禁在胜出者未就位时删除任何旧库或源侧败者）
  - M4 批量删除通过验收的旧库洗版败者与源侧败者（全部走 115 回收站，可找回）
  - M5 实盘复核并清理已掏空的旧库目录与源子目录（D6=B 源根下全清仅保留 scan_cid 本身）
  - M6 可选沉淀回写离线元数据库（emby_meta.sqlite）
  - M7 Emby 模式下写入单条原子 fs_ops 联动记录（op='upload', source='merge'），驱动 DriveApplier 立即落盘 STRM + 补字幕 + 精准局部刷 Emby
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from ..core.config import HubConfig
from ..core.db import connect, fs_ops_add, life_get_state, transaction
from .engine.parser import human_size
from .engine.sha1_schema import SRC_MASK_115, SRC_MASK_TIDY
from .merge_planner import MergeCancelledError

_YEAR_IN_FOLDER_RE = re.compile(r"\((\d{4})\)")

PhaseFn = Callable[[str, int, int, str], None]
CancelFn = Callable[[], bool]
GuardFn = Callable[[str, str], bool]
CloudChangeFn = Callable[[set[str]], None]
EmitFn = Callable[[str], None]


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm_rel(path: str) -> str:
    s = str(path or "").replace("\\", "/").strip("/")
    return "" if s in ("", ".") else s


def _repair_truncated_tail(log_path: str) -> None:
    """续跑前修复可能因异常强杀遗留的残缺尾行，保证后续追加仍为合法 JSONL。"""
    if not log_path or not os.path.isfile(log_path):
        return
    try:
        with open(log_path, "rb+") as fp:
            data = fp.read()
            if not data:
                return
            lines = data.splitlines(keepends=True)
            if not lines:
                return
            last = lines[-1].strip()
            if last:
                try:
                    json.loads(last.decode("utf-8"))
                    if not data.endswith(b"\n"):
                        fp.seek(0, os.SEEK_END)
                        fp.write(b"\n")
                    return
                except Exception:
                    # 截断残缺末行
                    keep_len = sum(len(x) for x in lines[:-1])
                    fp.seek(keep_len)
                    fp.truncate()
    except OSError:
        pass


def _load_merge_resume_state(ops_log_path: str) -> dict[str, Any]:
    state: dict[str, Any] = {
        "created_dirs": {},  # (mapping, rel_path) -> cid
        "moved": {},         # fid -> new_pid
        "deleted": set(),    # fids
        "rmdirs": set(),     # cids
        "sunk_items": set(), # item idx
        "vacated": {},       # old_fid -> (pid, orig_name, temp_name)
    }
    if not ops_log_path or not os.path.isfile(ops_log_path):
        return state
    with open(ops_log_path, "r", encoding="utf-8") as fp:
        for raw_ln in fp:
            ln = raw_ln.strip()
            if not ln:
                continue
            try:
                rec = json.loads(ln)
            except json.JSONDecodeError:
                continue
            ph = rec.get("phase")
            if ph == "mkdir" and rec.get("cid"):
                mp = str(rec.get("mapping") or "")
                rp = _norm_rel(rec.get("rel_sub") or rec.get("rel_path") or "")
                if rp:
                    state["created_dirs"][(mp, rp)] = str(rec["cid"])
            elif ph == "move" and rec.get("fid") and rec.get("new_pid"):
                state["moved"][str(rec["fid"])] = str(rec["new_pid"])
            elif ph == "rename_pre" and rec.get("fid"):
                state["vacated"][str(rec["fid"])] = (
                    str(rec.get("old_pid") or ""),
                    str(rec.get("old_name") or ""),
                    str(rec.get("new_name") or ""),
                )
            elif ph == "compensate" and rec.get("fid"):
                state["vacated"].pop(str(rec["fid"]), None)
            elif ph == "delete" and rec.get("fid"):
                state["deleted"].add(str(rec["fid"]))
                state["vacated"].pop(str(rec["fid"]), None)
            elif ph == "rmdir" and rec.get("cid"):
                state["rmdirs"].add(str(rec["cid"]))
            elif ph == "unit_sunk" and rec.get("unit_idx") is not None:
                state["sunk_items"].add(int(rec["unit_idx"]))
    return state


def apply_saved_merge_plan(
    cfg: HubConfig,
    plan_path: str,
    api: Any,
    *,
    job_id: int,
    report_dir: str,
    meta_store: Any = None,
    sink_metadb: bool = True,
    resume_ops_log: str = "",
    run_id_override: str = "",
    phase_fn: Optional[PhaseFn] = None,
    cancel_fn: Optional[CancelFn] = None,
    guard_fn: Optional[GuardFn] = None,
    on_cloud_change: Optional[CloudChangeFn] = None,
    emit: Optional[EmitFn] = None,
) -> dict[str, Any]:
    """按已核验的 plan_merge.json 执行 115 跨库合并与洗版，并自动投递 fs_ops 联动。"""
    def _log(msg: str) -> None:
        if emit:
            emit(msg)

    def _phase(ph: str, cur: int, tot: int, msg: str) -> None:
        if phase_fn:
            phase_fn(ph, cur, tot, msg)

    def _check_cancel() -> None:
        if cancel_fn and cancel_fn():
            raise MergeCancelledError("合并入库任务已取消")

    plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    if plan.get("schema") != "hub115_merge_plan_v1":
        raise RuntimeError(f"不支持的合并计划格式: {plan.get('schema')!r}")

    plan_uid = str(plan.get("user_id") or "").strip()
    cur_uid = str(getattr(api, "user_id", "") or "").strip()
    if plan_uid and cur_uid and plan_uid != cur_uid:
        raise RuntimeError(f"115 账号不匹配：计划属于 uid={plan_uid}，当前账号为 uid={cur_uid}")

    run_id = str(run_id_override or plan.get("run_id") or datetime.now().strftime("%Y%m%d_%H%M%S"))
    mode = str(plan.get("mode") or "emby")
    scan_cid = str(plan.get("scan_cid") or "0").strip()
    opts = dict(plan.get("options") or {})
    items = list(plan.get("items") or [])
    target_roots: dict[str, dict[str, Any]] = dict(plan.get("target_roots") or {})
    src_dir_map: dict[str, list[str]] = dict(plan.get("src_dir_map") or {})
    clean_empty_src = bool(opts.get("clean_empty_source_dirs", True))
    emby_prune_mode = str(opts.get("emby_delete_prune_mode") or "delayed")

    # 准备操作日志文件（兼容 api115.undo.undo_115_ops_log）
    os.makedirs(report_dir, exist_ok=True)
    if resume_ops_log and os.path.isfile(resume_ops_log):
        _repair_truncated_tail(resume_ops_log)
        ops_log_path = resume_ops_log
        resume_st = _load_merge_resume_state(ops_log_path)
        is_resume = True
    else:
        ops_log_path = os.path.join(report_dir, f"ops_115_{run_id}.jsonl")
        resume_st = _load_merge_resume_state("")
        is_resume = False

    def _append_op(rec: dict[str, Any]) -> None:
        rec.setdefault("ts", _now_iso())
        rec.setdefault("run_id", run_id)
        with open(ops_log_path, "a", encoding="utf-8") as fp:
            fp.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")

    if not is_resume:
        _append_op({
            "phase": "meta",
            "task_mode": "merge",
            "mode": mode,
            "user_id": cur_uid or plan_uid,
            "scan_cid": scan_cid,
            "out_cid": str(opts.get("custom_folder_cid") or scan_cid),
            "scan_path": str(plan.get("scan_path") or ""),
        })

    # 缓存根治：只记录真实写入过的目录（由 _notify_cloud 在每次云端写入后登记），
    # 不再预先塞入扫描根与目标媒体库根，避免整理结束后把整棵永久树标脏 / 重建
    touched_cids: set[str] = set()

    done_counts: Counter = Counter()
    errors: list[str] = []
    skipped_changed = 0
    guard_skipped = 0
    cloud_ops_count = 0
    confirm_local_del_count = 0
    # 完整审计明细（写入实时 job.log 与可下载执行报告 merge_115_apply_<run_id>.txt）
    exec_moved_lines: list[str] = []
    exec_old_del_lines: list[str] = []
    exec_src_del_lines: list[str] = []
    exec_empty_rm_lines: list[str] = []
    old_freed_bytes_actual = 0
    src_freed_bytes_actual = 0

    _log(
        f"========== 开始执行合并入库 ({run_id}) | 源目录: {plan.get('scan_path') or scan_cid} | "
        f"模式: {'Emby媒体库' if mode == 'emby' else '自定义115文件夹'} | 计划作品 {len(items)} 部 =========="
    )

    # Emby fs_ops 联动收集（仅在 mode == 'emby' 且涉及受控映射时填充）
    fs_ops_dirs: list[dict[str, Any]] = []
    fs_ops_files: list[dict[str, Any]] = []
    fs_ops_deletes: list[dict[str, Any]] = []
    fs_ops_mappings: set[str] = set()
    seen_fs_dir_cids: set[str] = set()

    def _notify_cloud(cids: set[str]) -> None:
        if cids:
            touched_cids.update(c for c in cids if c and c != "0")
            if on_cloud_change:
                on_cloud_change(set(cids))

    # 加载 Emby 映射已有 master_dirs CID 集合，避免对已入库目录重复发射 type=17 引发整棵子树标脏
    known_master_dir_cids: set[str] = set()
    pre_life_id = 0
    pre_life_ts = 0
    # 记录本次合并自身写操作涉及的所有 fid/cid，用于 P1-7 精准剔除本轮合并事件、完整保留并发外部事件
    own_event_ids: set[str] = set()
    if mode == "emby" and cfg.db_path.is_file():
        try:
            conn_md = connect(cfg.db_path, readonly=True)
            try:
                for row_md in conn_md.execute("SELECT cid FROM master_dirs").fetchall():
                    if row_md[0]:
                        known_master_dir_cids.add(str(row_md[0]))
                if cfg.life.enabled:
                    lst_pre = life_get_state(conn_md)
                    pre_life_id = max(int(lst_pre.get("poll_id") or 0), int(lst_pre.get("applied_id") or 0))
                    pre_life_ts = int(lst_pre.get("poll_time") or 0)
            finally:
                conn_md.close()
        except Exception:
            pass
    if mode == "emby" and cfg.life.enabled and pre_life_id <= 0:
        try:
            plid, plt = api.latest_life_event(channel=cfg.life.channel, app=cfg.life.app)
            if plid > 0:
                pre_life_id, pre_life_ts = int(plid), int(plt)
        except Exception:
            pass

    def _enqueue_fs_dir_if_new(cid_d: str, pid_d: str, name_d: str, mp_d: str) -> None:
        if mode != "emby" or not mp_d or not cid_d:
            return
        if cid_d in seen_fs_dir_cids or cid_d in known_master_dir_cids:
            return
        seen_fs_dir_cids.add(cid_d)
        fs_ops_dirs.append({"fid": cid_d, "new_pid": pid_d, "new_name": name_d, "is_dir": True, "kind": "dir"})
        fs_ops_mappings.add(mp_d)

    # 若为断点续跑，把上次中断前已创建且尚未入 master_dirs 的目录也纳入 fs_ops_dirs（按深度升序确保父在子前）
    if is_resume and mode == "emby" and os.path.isfile(ops_log_path):
        prev_mkdirs: list[tuple[int, str, str, str, str]] = []
        with open(ops_log_path, "r", encoding="utf-8") as _fp_r:
            for _ln in _fp_r:
                _ln = _ln.strip()
                if not _ln:
                    continue
                try:
                    _rec = json.loads(_ln)
                except json.JSONDecodeError:
                    continue
                if _rec.get("phase") == "mkdir" and _rec.get("cid") and _rec.get("mapping"):
                    _rp = _norm_rel(_rec.get("rel_sub") or _rec.get("rel_path") or "")
                    prev_mkdirs.append((
                        _rp.count("/"),
                        str(_rec["cid"]),
                        str(_rec.get("parent_cid") or ""),
                        str(_rec.get("name") or ""),
                        str(_rec["mapping"]),
                    ))
        for _, _c, _p, _n, _m in sorted(prev_mkdirs, key=lambda x: x[0]):
            _enqueue_fs_dir_if_new(_c, _p, _n, _m)
    # ============================================================ M0: 创建缺失的目标目录
    _check_cancel()
    # 缓存 (mapping, rel_dir) -> cid
    dir_cid_cache: dict[tuple[str, str], str] = {}
    for mp_k, rinfo in target_roots.items():
        dir_cid_cache[(mp_k, "")] = str(rinfo["cloud_cid"])
    for rel_k, cid_v in (plan.get("target_dir_rel_cache") or {}).items():
        if cid_v:
            dir_cid_cache[("", _norm_rel(rel_k))] = str(cid_v)
    for mp_rel_k, cid_v in (plan.get("target_bucket_cids") or {}).items():
        if cid_v and "/" in str(mp_rel_k):
            mp_b, bk_r = str(mp_rel_k).split("/", 1)
            dir_cid_cache[(mp_b, _norm_rel(bk_r))] = str(cid_v)
    for k_r, cid_v in resume_st["created_dirs"].items():
        dir_cid_cache[k_r] = cid_v

    # 预填计划中已知的目标目录 CID
    needed_dirs: list[tuple[str, str, str, str]] = []  # (mapping, root_cid, rel_dir, known_cid)
    seen_need: set[tuple[str, str]] = set()
    for it in items:
        for mv in (it.get("move_ops") or []):
            mp = str(mv.get("dst_mapping") or "")
            rcid = str(mv.get("dst_root_cid") or "")
            rdir = _norm_rel(mv.get("dst_rel_dir") or "")
            kcid = str(mv.get("dst_existing_dir_cid") or "")
            if kcid:
                dir_cid_cache[(mp, rdir)] = kcid
            key = (mp, rdir)
            if key not in seen_need:
                seen_need.add(key)
                needed_dirs.append((mp, rcid, rdir, kcid))

    _phase("mkdir", 0, max(1, len(needed_dirs)), f"M0 创建目标目录 ({len(needed_dirs)} 处)…")
    # 缓存每个父目录已列举的直接子目录名 -> cid（大幅减少 mkdir API）
    child_dir_lookup: dict[str, dict[str, str]] = {}

    def _ensure_dir_path(mp: str, root_cid: str, rel_dir: str) -> str:
        nonlocal cloud_ops_count
        norm_r = _norm_rel(rel_dir)
        if not norm_r:
            return root_cid
        cached = dir_cid_cache.get((mp, norm_r))
        if cached:
            return cached
        parts = [p for p in norm_r.split("/") if p]
        cur_cid = root_cid
        cur_rel = ""
        for seg in parts:
            next_rel = f"{cur_rel}/{seg}" if cur_rel else seg
            hit = dir_cid_cache.get((mp, next_rel))
            if hit:
                cur_cid = hit
                cur_rel = next_rel
                continue
            # 检查该父目录下是否已存在同名目录
            sub_map = child_dir_lookup.get(cur_cid)
            if sub_map is None:
                try:
                    ch_list = api.list_dir_children(cur_cid, dirs_only=True)
                    sub_map = {str(x["name"]).lower(): str(x["id"]) for x in ch_list if x.get("is_dir") and x.get("id")}
                except Exception:
                    sub_map = {}
                child_dir_lookup[cur_cid] = sub_map
            existing_c = sub_map.get(seg.lower())
            if existing_c:
                dir_cid_cache[(mp, next_rel)] = existing_c
                _enqueue_fs_dir_if_new(existing_c, cur_cid, seg, mp)
                cur_cid = existing_c
                cur_rel = next_rel
                continue
            # 实际新建目录
            new_cid = str(api.mkdir(seg, pid=cur_cid, exist_ok=True))
            cloud_ops_count += 1
            own_event_ids.add(new_cid)
            dir_cid_cache[(mp, next_rel)] = new_cid
            sub_map[seg.lower()] = new_cid
            done_counts["mkdir"] += 1
            _append_op({
                "phase": "mkdir",
                "mapping": mp,
                "rel_path": f"{mp}/{next_rel}" if mp else next_rel,
                "rel_sub": next_rel,
                "cid": new_cid,
                "parent_cid": cur_cid,
                "name": seg,
                "preexisting": False,
            })
            _enqueue_fs_dir_if_new(new_cid, cur_cid, seg, mp)
            _notify_cloud({cur_cid, new_cid})
            cur_cid = new_cid
            cur_rel = next_rel
        return cur_cid

    for i_d, (mp, rcid, rdir, _) in enumerate(needed_dirs):
        _check_cancel()
        try:
            _ensure_dir_path(mp, rcid, rdir)
        except Exception as exc:
            err = f"M0 创建目标目录失败 ({mp}:{rdir}): {exc}"
            errors.append(err)
            _log(f"  [错误] {err}")
        if (i_d + 1) % 20 == 0 or i_d + 1 == len(needed_dirs):
            _phase("mkdir", i_d + 1, len(needed_dirs), f"M0 目录就绪 {i_d + 1}/{len(needed_dirs)}")

    # ============================================================ M1: 实盘核验源目录 + 受影响旧库目录 + 目标写入目录
    _check_cancel()
    verify_cids: set[str] = set()
    # 需要验证实盘存在的旧库 winner 目录（供源侧删败者 fail-closed 核验）
    old_winner_fids_needed: set[str] = set()
    for it in items:
        for mv in (it.get("move_ops") or []):
            if mv.get("src_parent_cid"):
                verify_cids.add(str(mv["src_parent_cid"]))
            dc = dir_cid_cache.get((str(mv.get("dst_mapping") or ""), _norm_rel(mv.get("dst_rel_dir") or "")))
            if dc:
                verify_cids.add(dc)
        for od in (it.get("old_delete_ops") or []):
            if od.get("parent_cid"):
                verify_cids.add(str(od["parent_cid"]))
            if od.get("winner_origin") == "old":
                if od.get("winner_parent_cid"):
                    verify_cids.add(str(od["winner_parent_cid"]))
                elif od.get("winner_fid"):
                    old_winner_fids_needed.add(str(od["winner_fid"]))
        for sd in (it.get("src_delete_ops") or []):
            if sd.get("src_parent_cid"):
                verify_cids.add(str(sd["src_parent_cid"]))
            if sd.get("winner_origin") == "old":
                if sd.get("winner_parent_cid"):
                    verify_cids.add(str(sd["winner_parent_cid"]))
                elif sd.get("winner_fid"):
                    old_winner_fids_needed.add(str(sd["winner_fid"]))

    # 若有源侧败者的 winner 是旧库文件（且旧库该作品没有旧文件删除），需把对应目标作品目录也加入实盘核验
    old_work_cids_to_scan: set[str] = set()
    if old_winner_fids_needed and mode == "emby" and cfg.db_path.is_file():
        conn_v = connect(cfg.db_path, readonly=True)
        try:
            wf_list = list(old_winner_fids_needed)
            for off in range(0, len(wf_list), 300):
                ch = wf_list[off : off + 300]
                qm = ",".join("?" for _ in ch)
                for row in conn_v.execute(f"SELECT parent_cid FROM master_files WHERE fid IN ({qm})", ch).fetchall():
                    if row[0]:
                        verify_cids.add(str(row[0]))
        finally:
            conn_v.close()
    elif old_winner_fids_needed and mode == "folder":
        # 自定义文件夹模式下通过目标作品目录或目标根目录兜底核验
        for it in items:
            for od in (it.get("old_delete_ops") or []):
                if od.get("work_cid"):
                    old_work_cids_to_scan.add(str(od["work_cid"]))
        if not old_work_cids_to_scan:
            rc_f = str((target_roots.get("") or {}).get("cloud_cid") or "").strip()
            if rc_f and rc_f != "0":
                old_work_cids_to_scan.add(rc_f)

    live_by_fid: dict[str, dict[str, Any]] = {}
    live_names_by_dir: dict[str, set[str]] = defaultdict(set)
    vcid_list = sorted(c for c in verify_cids if c and c != "0")
    _phase("verify", 0, max(1, len(vcid_list)), f"M1 实盘校验 {len(vcid_list)} 个相关目录…")
    for i_v, vcid in enumerate(vcid_list):
        _check_cancel()
        try:
            ch = api.list_dir_children(vcid, dirs_only=False)
            for ent in ch:
                nm_e = str(ent.get("name") or "")
                eid = str(ent.get("id") or "")
                if nm_e:
                    live_names_by_dir[vcid].add(nm_e.lower())
                if eid and not ent.get("is_dir"):
                    live_by_fid[eid] = {
                        "fid": eid,
                        "pid": vcid,
                        "name": nm_e,
                        "size": int(ent.get("size") or 0),
                        "sha1": str(ent.get("sha1") or "").strip().upper(),
                        "pickcode": str(ent.get("pickcode") or "").strip(),
                    }
        except FileNotFoundError:
            pass
        except Exception as exc:
            _log(f"  [警告] M1 核验目录 cid={vcid} 失败: {exc}")
        if (i_v + 1) % 25 == 0 or i_v + 1 == len(vcid_list):
            _phase("verify", i_v + 1, len(vcid_list), f"M1 实盘校验 {i_v + 1}/{len(vcid_list)}")

    for wc in old_work_cids_to_scan:
        try:
            raw_wf, _, _ = api.list_files_flat(wc, type_filter=0)
            for rf in raw_wf:
                fid_r = str(rf.get("id") or rf.get("fid") or "")
                if fid_r:
                    live_by_fid[fid_r] = {
                        "fid": fid_r,
                        "pid": str(rf.get("parent_id") or rf.get("pid") or ""),
                        "name": str(rf.get("name") or ""),
                        "size": int(rf.get("size") or 0),
                        "sha1": str(rf.get("sha1") or "").strip().upper(),
                        "pickcode": str(rf.get("pickcode") or "").strip(),
                    }
        except Exception:
            pass

    # ============================================================ M2: 批量搬运胜出文件
    _check_cancel()
    moves_by_dst: dict[str, list[dict[str, Any]]] = defaultdict(list)
    moved_ok_fids: dict[str, dict[str, Any]] = {}  # fid -> {dst_cid, name, size, sha1, pickcode, mapping}
    total_move_planned = 0

    for it in items:
        for mv in (it.get("move_ops") or []):
            fid = str(mv["fid"])
            mp = str(mv.get("dst_mapping") or "")
            rdir = _norm_rel(mv.get("dst_rel_dir") or "")
            dst_cid = dir_cid_cache.get((mp, rdir), "")
            if not dst_cid:
                errors.append(f"M2 目标目录未就绪，跳过搬运 {mv['src_name']}")
                continue

            # 续跑幂等：若该 fid 已在目标目录就位，记为成功并补入 fs_ops_files（防止中断前搬运的文件漏生成 STRM）
            if fid in resume_st["moved"] and resume_st["moved"][fid] == dst_cid:
                lv = live_by_fid.get(fid)
                if lv and lv["pid"] == dst_cid:
                    rec_ok = {
                        "dst_cid": dst_cid,
                        "name": lv["name"],
                        "size": lv["size"] or int(mv.get("size") or 0),
                        "sha1": lv["sha1"] or str(mv.get("sha1") or ""),
                        "pickcode": lv["pickcode"] or str(mv.get("pickcode") or ""),
                        "mapping": mp,
                    }
                    moved_ok_fids[fid] = rec_ok
                    if mode == "emby" and mp:
                        fs_ops_files.append({
                            "fid": fid,
                            "new_pid": dst_cid,
                            "new_name": rec_ok["name"],
                            "sha1": rec_ok["sha1"],
                            "size": rec_ok["size"],
                            "pickcode": rec_ok["pickcode"],
                            "is_dir": False,
                            "kind": "file",
                        })
                        fs_ops_mappings.add(mp)
                    continue

            # 核验源文件仍在原位且未漂移
            lv = live_by_fid.get(fid)
            if lv is None:
                skipped_changed += 1
                _log(f"  [跳过-源文件已不在原位] {mv['src_name']} (fid={fid})")
                continue
            if lv["pid"] == dst_cid:
                rec_inplace = {
                    "dst_cid": dst_cid,
                    "name": lv["name"],
                    "size": lv["size"] or int(mv.get("size") or 0),
                    "sha1": lv["sha1"] or str(mv.get("sha1") or ""),
                    "pickcode": lv["pickcode"] or str(mv.get("pickcode") or ""),
                    "mapping": mp,
                }
                moved_ok_fids[fid] = rec_inplace
                if mode == "emby" and mp:
                    fs_ops_files.append({
                        "fid": fid,
                        "new_pid": dst_cid,
                        "new_name": rec_inplace["name"],
                        "sha1": rec_inplace["sha1"],
                        "size": rec_inplace["size"],
                        "pickcode": rec_inplace["pickcode"],
                        "is_dir": False,
                        "kind": "file",
                    })
                    fs_ops_mappings.add(mp)
                continue
            plan_sha = str(mv.get("sha1") or "").strip().upper()
            if len(plan_sha) == 40 and len(lv["sha1"]) == 40 and lv["sha1"] != plan_sha:
                skipped_changed += 1
                _log(f"  [跳过-源文件 SHA1 变更] {mv['src_name']}")
                continue

            mv_copy = dict(mv)
            mv_copy["_dst_cid"] = dst_cid
            mv_copy["_live_size"] = lv["size"] or int(mv.get("size") or 0)
            mv_copy["_live_sha1"] = lv["sha1"] or plan_sha
            mv_copy["_live_pc"] = lv["pickcode"] or str(mv.get("pickcode") or "")
            moves_by_dst[dst_cid].append(mv_copy)
            total_move_planned += 1

    # ============================================================ M1.5: 同目录同名洗版升级安全腾位（Fail-Closed 换位）
    # 当新胜出文件与同一目标目录中待洗删的旧文件同名时，先将旧文件原地暂存改名为 .__hub115_old_<fid>，
    # 让新文件以正式名无冲突移入；若后续新文件移动失败，立即将旧文件无损改回原名且绝不删除！
    vacated_old_renames: dict[str, tuple[str, str, str]] = dict(resume_st.get("vacated") or {})
    planned_moves_by_dst_name: dict[tuple[str, str], dict[str, Any]] = {}
    for dst_c_k, blist in moves_by_dst.items():
        for m_it in blist:
            planned_moves_by_dst_name[(dst_c_k, str(m_it["dst_name"]).lower())] = m_it

    vacate_pairs: list[tuple[str, str]] = []
    vacate_old_names: dict[str, str] = {}
    vacate_meta: dict[str, tuple[str, str, str]] = {}
    for it in items:
        for od in (it.get("old_delete_ops") or []):
            ofid = str(od["fid"])
            opid = str(od.get("parent_cid") or "")
            oname = str(od.get("name") or "")
            if not ofid or not opid or not oname or ofid in resume_st["deleted"]:
                continue
            if (opid, oname.lower()) not in planned_moves_by_dst_name:
                continue
            lv_o = live_by_fid.get(ofid)
            if lv_o is None or lv_o["pid"] != opid or lv_o["name"].lower() != oname.lower():
                continue
            stem_o, ext_o = os.path.splitext(lv_o["name"])
            tmp_nm = f"{stem_o}.__hub115_old_{ofid}{ext_o}"
            vacate_pairs.append((ofid, tmp_nm))
            vacate_old_names[ofid] = lv_o["name"]
            vacate_meta[ofid] = (opid, lv_o["name"], tmp_nm)

    if vacate_pairs:
        _check_cancel()
        recorded_vacate: set[str] = set()

        def _record_vacated_fids(fids_done: list[str]) -> None:
            nonlocal cloud_ops_count
            for ofid in fids_done:
                ofid_s = str(ofid or "").strip()
                if not ofid_s or ofid_s in recorded_vacate or ofid_s not in vacate_meta:
                    continue
                recorded_vacate.add(ofid_s)
                own_event_ids.add(ofid_s)
                cloud_ops_count += 1
                opid, orig_nm, tmp_nm = vacate_meta[ofid_s]
                vacated_old_renames[ofid_s] = (opid, orig_nm, tmp_nm)
                live_names_by_dir[opid].discard(orig_nm.lower())
                live_names_by_dir[opid].add(tmp_nm.lower())
                if ofid_s in live_by_fid:
                    live_by_fid[ofid_s]["name"] = tmp_nm
                _append_op({
                    "phase": "rename_pre",
                    "fid": ofid_s,
                    "old_pid": opid,
                    "old_name": orig_nm,
                    "new_pid": opid,
                    "new_name": tmp_nm,
                })
                # 腾位改名真实修改了 opid 目录：登记为受影响目录（替代旧的「整库根」粗粒度失效）
                _notify_cloud({opid})

        def _on_vacate_chunk(chunk_pairs: list[tuple[str, str]]) -> None:
            _record_vacated_fids([str(p[0]) for p in chunk_pairs if p])

        try:
            r_vac = api.batch_rename(vacate_pairs, old_names=vacate_old_names, on_chunk_done=_on_vacate_chunk)
            _record_vacated_fids([str(f) for f in (r_vac.get("renamed_fids") or [])])
        except Exception as exc:
            # P1-3 部分成功时务必从 partial_result 回收已改名条目写入 rename_pre，防永久残留临时名且无法回滚/补偿
            part_res = getattr(exc, "partial_result", None)
            if isinstance(part_res, dict) and part_res.get("renamed_fids"):
                _record_vacated_fids([str(f) for f in part_res["renamed_fids"]])
            _log(
                f"  [警告] M1.5 同名旧文件腾位改名部分/全部失败（已落盘 {len(recorded_vacate)}/{len(vacate_pairs)} 项，"
                f"未腾位项将触发冲突保护不删旧文件）: {exc}"
            )

    _phase("move", 0, max(1, total_move_planned), f"M2 搬运胜出文件 ({total_move_planned} 个)…")
    moved_done_n = 0
    for dst_cid, batch_list in moves_by_dst.items():
        _check_cancel()
        fids_all = [m["fid"] for m in batch_list]
        mv_by_fid = {m["fid"]: m for m in batch_list}
        fid_to_name = {m["fid"]: m["dst_name"] for m in batch_list}
        known_names = live_names_by_dir.get(dst_cid)

        for off in range(0, len(fids_all), 200):
            _check_cancel()
            chunk_fids = fids_all[off : off + 200]
            chunk_fmap = {f: fid_to_name[f] for f in chunk_fids}
            try:
                mres = api.batch_move(
                    chunk_fids,
                    dst_cid,
                    fid_to_name=chunk_fmap,
                    known_dst_names=known_names,
                    check_conflict=True,
                )
                m_ok = [str(f) for f in (mres.get("moved_fids") or [])]
                cloud_ops_count += len(m_ok)
                own_event_ids.update(m_ok)
                m_conf = [str(f) for f in (mres.get("skipped_conflicts") or [])]
                for cf in m_conf:
                    skipped_changed += 1
                    _log(f"  [跳过-目标目录已有同名文件] {mv_by_fid[cf]['dst_name']}")
                batch_touched: set[str] = {dst_cid}
                for ok_f in m_ok:
                    m = mv_by_fid[ok_f]
                    mp = str(m.get("dst_mapping") or "")
                    old_pid = str(m.get("src_parent_cid") or "")
                    old_rel_dir = (src_dir_map.get(old_pid) or ["", "", ""])[1] if old_pid in src_dir_map else ""
                    batch_touched.add(old_pid)
                    live_names_by_dir[dst_cid].add(str(m["dst_name"]).lower())
                    moved_ok_fids[ok_f] = {
                        "dst_cid": dst_cid,
                        "name": m["dst_name"],
                        "size": m["_live_size"],
                        "sha1": m["_live_sha1"],
                        "pickcode": m["_live_pc"],
                        "mapping": mp,
                    }
                    done_counts["move"] += 1
                    mv_line = f"[搬运入库] {m['src_name']} ({human_size(m['_live_size'])}) -> {m.get('dst_display') or m.get('dst_rel_dir')}"
                    exec_moved_lines.append(mv_line)
                    _log(f"  {mv_line}")
                    _append_op({
                        "phase": "move",
                        "fid": ok_f,
                        "old_pid": old_pid,
                        "old_name": m["src_name"],
                        "old_rel_dir": old_rel_dir,
                        "new_pid": dst_cid,
                        "new_name": m["dst_name"],
                        "new_rel_dir": str(m.get("dst_rel_dir") or ""),
                        "sha1": m["_live_sha1"],
                        "size": m["_live_size"],
                    })
                    if mode == "emby" and mp:
                        fs_ops_files.append({
                            "fid": ok_f,
                            "new_pid": dst_cid,
                            "new_name": m["dst_name"],
                            "sha1": m["_live_sha1"],
                            "size": m["_live_size"],
                            "pickcode": m["_live_pc"],
                            "is_dir": False,
                            "kind": "file",
                        })
                        fs_ops_mappings.add(mp)
                _notify_cloud(batch_touched)
            except Exception as exc:
                err = f"M2 批量搬运至 cid={dst_cid} 失败 ({len(chunk_fids)} 文件): {exc}"
                errors.append(err)
                _log(f"  [错误] {err}")
            moved_done_n += len(chunk_fids)
            _phase("move", moved_done_n, max(1, total_move_planned), f"M2 搬运进度 {moved_done_n}/{total_move_planned}")

    # ============================================================ M3 & M4: Fail-Closed 验收 + 删除旧库与源侧败者
    _check_cancel()
    # P0-1 & P1-2：预收集全部计划待删 fid，严禁将「自身」或「本轮也在待删列表内的文件」当成有效胜出者
    all_planned_del_fids: set[str] = {
        str(od["fid"]).strip()
        for it in items
        for od in (it.get("old_delete_ops") or [])
        if od.get("fid")
    } | {
        str(sd["fid"]).strip()
        for it in items
        for sd in (it.get("src_delete_ops") or [])
        if sd.get("fid")
    }

    def _winner_is_verified(del_op: dict[str, Any]) -> bool:
        lfid = str(del_op.get("fid") or "").strip()
        wfid = str(del_op.get("winner_fid") or "").strip()
        worig = str(del_op.get("winner_origin") or "").strip()
        wsize = int(del_op.get("winner_size") or 0)
        wsha = str(del_op.get("winner_sha1") or "").strip().upper()
        if not wfid:
            return False
        # P1-2 硬校验：败者的胜出方绝不能是自己
        if lfid and wfid == lfid:
            return False
        # P0-1 硬校验：胜出方本身也在待删列表或已被删，绝不允许联动删除
        if wfid in all_planned_del_fids or wfid in resume_st["deleted"]:
            return False
        if worig == "new":
            rec = moved_ok_fids.get(wfid)
            if rec is None:
                return False
            if wsize > 0 and rec["size"] > 0 and rec["size"] != wsize:
                return False
            if len(wsha) == 40 and len(rec["sha1"]) == 40 and rec["sha1"] != wsha:
                return False
            return True
        # winner_origin == "old"
        lv = live_by_fid.get(wfid)
        if lv is None:
            return False
        if wsize > 0 and lv["size"] > 0 and lv["size"] != wsize:
            return False
        if len(wsha) == 40 and len(lv["sha1"]) == 40 and lv["sha1"] != wsha:
            return False
        return True

    def _loser_is_live(fid: str, exp_pid: str, exp_size: int, exp_sha: str) -> bool:
        lv = live_by_fid.get(fid)
        if lv is None:
            return False
        if exp_pid and lv["pid"] != exp_pid:
            return False
        if exp_size > 0 and lv["size"] > 0 and lv["size"] != exp_size:
            return False
        s_u = str(exp_sha or "").strip().upper()
        if len(s_u) == 40 and len(lv["sha1"]) == 40 and lv["sha1"] != s_u:
            return False
        return True

    verified_old_dels: list[dict[str, Any]] = []
    verified_src_dels: list[dict[str, Any]] = []

    for it in items:
        for od in (it.get("old_delete_ops") or []):
            fid = str(od["fid"])
            if fid in resume_st["deleted"]:
                # 续跑时把中断前已删旧库 Emby 文件补入 fs_ops_deletes，确保本地旧 STRM 不会漏删
                if mode == "emby" and od.get("mapping_name"):
                    fs_ops_deletes.append({
                        "fid": fid,
                        "pid": str(od.get("parent_cid") or ""),
                        "name": str(od.get("name") or ""),
                        "is_dir": False,
                        "kind": "delete",
                    })
                    fs_ops_mappings.add(str(od["mapping_name"]))
                    confirm_local_del_count += 1
                continue
            if guard_fn and not guard_fn("delete_file", fid):
                guard_skipped += 1
                _log(f"  [护栏拦截-旧库删除] fid={fid} {od['name']}")
                continue
            if not _winner_is_verified(od):
                guard_skipped += 1
                _log(f"  [Fail-Closed 拦截-胜出者未就位，放弃删旧] {od['name']} (winner={od.get('winner_name')})")
                continue
            if not _loser_is_live(fid, str(od.get("parent_cid") or ""), int(od.get("size") or 0), str(od.get("sha1") or "")):
                skipped_changed += 1
                _log(f"  [跳过-旧库文件已变化或不在原位] {od['name']}")
                continue
            verified_old_dels.append(od)

        for sd in (it.get("src_delete_ops") or []):
            fid = str(sd["fid"])
            if fid in resume_st["deleted"]:
                continue
            if guard_fn and not guard_fn("delete_file", fid):
                guard_skipped += 1
                continue
            if not _winner_is_verified(sd):
                guard_skipped += 1
                _log(f"  [Fail-Closed 拦截-胜出者未核验，放弃删源侧] {sd['name']} (winner={sd.get('winner_name')})")
                continue
            if not _loser_is_live(fid, str(sd.get("src_parent_cid") or ""), int(sd.get("size") or 0), str(sd.get("sha1") or "")):
                skipped_changed += 1
                continue
            verified_src_dels.append(sd)

    tot_del_v = len(verified_old_dels) + len(verified_src_dels)
    _phase("delete", 0, max(1, tot_del_v), f"M4 执行洗版删除（旧库 {len(verified_old_dels)} / 源侧 {len(verified_src_dels)}）…")
    deleted_old_fids: set[str] = set(resume_st["deleted"])

    def _run_del_batch(del_list: list[dict[str, Any]], scope_tag: str) -> None:
        nonlocal cloud_ops_count, confirm_local_del_count, old_freed_bytes_actual, src_freed_bytes_actual
        for off in range(0, len(del_list), 200):
            _check_cancel()
            chunk = del_list[off : off + 200]
            fids = [str(x["fid"]) for x in chunk]
            try:
                api.batch_delete(fids)
                cloud_ops_count += len(fids)
                own_event_ids.update(fids)
                b_touch: set[str] = set()
                for x in chunk:
                    fid = str(x["fid"])
                    pid = str(x.get("parent_cid") or x.get("src_parent_cid") or "")
                    b_touch.add(pid)
                    deleted_old_fids.add(fid)
                    done_counts[f"del_{scope_tag}"] += 1
                    sz_x = int(x.get("size") or 0)
                    win_nm = str(x.get("winner_name") or "")
                    win_sz = int(x.get("winner_size") or 0)
                    rsn_x = str(x.get("reason") or "")
                    win_part = f" <= 保留 {win_nm} ({human_size(win_sz)})" if win_nm else ""
                    if scope_tag == "old":
                        old_freed_bytes_actual += sz_x
                        mp_lbl = str(x.get("mapping_label") or x.get("mapping_name") or "旧库")
                        disp = str(x.get("display_path") or x.get("name") or "")
                        dl_line = f"[洗删旧库 · {mp_lbl}] {disp} ({human_size(sz_x)}){win_part} | {rsn_x}"
                        exec_old_del_lines.append(dl_line)
                        _log(f"  {dl_line}")
                    else:
                        src_freed_bytes_actual += sz_x
                        disp = str(x.get("src_path") or x.get("name") or "")
                        dl_line = f"[源侧回收站] {disp} ({human_size(sz_x)}){win_part} | {rsn_x}"
                        exec_src_del_lines.append(dl_line)
                        _log(f"  {dl_line}")
                    _append_op({
                        "phase": "delete",
                        "fid": fid,
                        "old_pid": pid,
                        "name": x["name"],
                        "scope": scope_tag,
                        "mapping": str(x.get("mapping_name") or ""),
                    })
                    if scope_tag == "old" and mode == "emby" and x.get("mapping_name"):
                        mp = str(x["mapping_name"])
                        fs_ops_deletes.append({
                            "fid": fid,
                            "pid": pid,
                            "name": x["name"],
                            "is_dir": False,
                            "kind": "delete",
                        })
                        fs_ops_mappings.add(mp)
                        confirm_local_del_count += 1
                _notify_cloud(b_touch)
            except Exception as exc:
                err = f"M4 批量删除({scope_tag})失败 ({len(chunk)} 文件): {exc}"
                errors.append(err)
                _log(f"  [错误] {err}")

    if verified_old_dels:
        _run_del_batch(verified_old_dels, "old")
    # P1-4 对曾腾位改名但未进入删除执行集的旧文件：仅当同名新文件未搬入成功时才安全恢复原名，
    # 若同名新文件已成功搬入则保留临时名并明示告警，避免同目录重名覆盖或补偿改名报错
    if vacated_old_renames:
        moved_dst_name_set: set[tuple[str, str]] = {
            (str(rec["dst_cid"]), str(rec["name"]).lower())
            for rec in moved_ok_fids.values()
            if rec.get("dst_cid") and rec.get("name")
        }
        restore_pairs: list[tuple[str, str]] = []
        restore_olds: dict[str, str] = {}
        kept_temp_notes: list[str] = []
        for ofid, (opid, orig_nm, tmp_nm) in vacated_old_renames.items():
            if ofid in deleted_old_fids:
                continue
            if (opid, orig_nm.lower()) in moved_dst_name_set:
                kept_temp_notes.append(f"{tmp_nm} (目录 cid={opid} 已存在新搬入的同名文件 {orig_nm})")
                continue
            restore_pairs.append((ofid, orig_nm))
            restore_olds[ofid] = tmp_nm
        if kept_temp_notes:
            for note in kept_temp_notes:
                msg_k = f"[保留临时名防冲突] 旧文件删除未执行但新版本已就位，已保留 {note}，请人工核对清理"
                errors.append(msg_k)
                _log(f"  {msg_k}")
        if restore_pairs:
            try:
                api.batch_rename(restore_pairs, old_names=restore_olds)
                for ofid, orig_nm in restore_pairs:
                    own_event_ids.add(ofid)
                    opid, _, tmp_nm = vacated_old_renames[ofid]
                    _append_op({
                        "phase": "compensate",
                        "fid": ofid,
                        "old_pid": opid,
                        "old_name": tmp_nm,
                        "new_pid": opid,
                        "new_name": orig_nm,
                    })
                    _notify_cloud({opid})
                _log(f"  [无损恢复] 已将 {len(restore_pairs)} 个未洗删的腾位旧文件恢复原名")
            except Exception as exc:
                _log(f"  [警告] 恢复腾位旧文件原名失败: {exc}")
    if verified_src_dels:
        _run_del_batch(verified_src_dels, "src")
    _phase("delete", tot_del_v, max(1, tot_del_v), f"M4 洗版删除完成（旧库 {done_counts['del_old']} / 源侧 {done_counts['del_src']}）")

    # ============================================================ M5: 实盘核验清理空目录（旧库空目录 + 源目录空子目录）
    _check_cancel()
    # P1-1 硬保护：凡本轮实际搬入文件的目标目录及其全部已知祖先目录，绝对禁止 M5 删除（防 115 异步队列延迟误判为空）
    parent_by_dir_cid: dict[str, str] = {}
    for it in items:
        for pd in (it.get("old_prune_dirs") or []):
            if pd.get("cid") and pd.get("parent_cid"):
                parent_by_dir_cid[str(pd["cid"])] = str(pd["parent_cid"])
    for (mp_k, rel_k), cid_k in dir_cid_cache.items():
        if rel_k and "/" in rel_k:
            p_cid = dir_cid_cache.get((mp_k, rel_k.rsplit("/", 1)[0]))
            if p_cid:
                parent_by_dir_cid.setdefault(cid_k, p_cid)
        elif rel_k:
            r_cid = dir_cid_cache.get((mp_k, ""))
            if r_cid:
                parent_by_dir_cid.setdefault(cid_k, r_cid)
    protected_moved_dst_cids: set[str] = set()
    for rec in moved_ok_fids.values():
        cur_p = str(rec.get("dst_cid") or "").strip()
        for _ in range(32):
            if not cur_p or cur_p == "0" or cur_p in protected_moved_dst_cids:
                break
            protected_moved_dst_cids.add(cur_p)
            cur_p = parent_by_dir_cid.get(cur_p, "")

    # 5A. 旧库被洗空目录（按深度由深到浅逐层实盘复核）
    old_prune_cands: list[dict[str, Any]] = []
    seen_op_cids: set[str] = set()
    for it in items:
        for pd in (it.get("old_prune_dirs") or []):
            cid_p = str(pd.get("cid") or "")
            if not cid_p or cid_p in seen_op_cids or cid_p in protected_moved_dst_cids:
                continue
            seen_op_cids.add(cid_p)
            if cid_p in resume_st["rmdirs"]:
                if mode == "emby" and pd.get("mapping_name"):
                    fs_ops_deletes.append({
                        "fid": cid_p,
                        "pid": str(pd.get("parent_cid") or ""),
                        "name": str(pd.get("name") or ""),
                        "is_dir": True,
                        "kind": "delete",
                    })
                    fs_ops_mappings.add(str(pd["mapping_name"]))
                continue
            old_prune_cands.append(pd)

    old_prune_cands.sort(
        key=lambda x: (str(x.get("rel_sub") or "").count("/") + (1 if x.get("rel_sub") else 0)),
        reverse=True,
    )
    old_empty_rm = 0
    if old_prune_cands:
        tot_old_p = len(old_prune_cands)
        _phase("rmdir", 0, tot_old_p, f"M5 核验并清理旧库空目录 ({tot_old_p} 候选)…")
        for idx_p, pd in enumerate(old_prune_cands, 1):
            _check_cancel()
            dcid = str(pd["cid"])
            if guard_fn and not guard_fn("rmdir", dcid):
                continue
            try:
                ch = api.list_dir_children(dcid, dirs_only=False)
                if ch:
                    if idx_p % 10 == 0 or idx_p == tot_old_p:
                        _phase("rmdir", idx_p, tot_old_p, f"M5 核验旧库空目录 {idx_p}/{tot_old_p}（已清 {old_empty_rm}）")
                    continue
                api.batch_delete([dcid])
                cloud_ops_count += 1
                own_event_ids.add(dcid)
                old_empty_rm += 1
                done_counts["old_empty_rm"] += 1
                rm_line = f"[清空旧库目录 · {pd.get('mapping_name') or '目标'}] {pd.get('name') or dcid} (cid={dcid})"
                exec_empty_rm_lines.append(rm_line)
                _log(f"  {rm_line}")
                _append_op({"phase": "rmdir", "cid": dcid, "parent_cid": str(pd.get("parent_cid") or ""), "scope": "old"})
                if mode == "emby" and pd.get("mapping_name"):
                    fs_ops_deletes.append({
                        "fid": dcid,
                        "pid": str(pd.get("parent_cid") or ""),
                        "name": str(pd.get("name") or ""),
                        "is_dir": True,
                        "kind": "delete",
                    })
                    fs_ops_mappings.add(str(pd["mapping_name"]))
                _notify_cloud({dcid, str(pd.get("parent_cid") or "")})
            except FileNotFoundError:
                pass
            except Exception as exc:
                _log(f"  [警告] 清理旧库空目录 cid={dcid} ({pd.get('name')}) 失败: {exc}")
            if idx_p % 10 == 0 or idx_p == tot_old_p:
                _phase("rmdir", idx_p, tot_old_p, f"M5 核验旧库空目录 {idx_p}/{tot_old_p}（已清 {old_empty_rm}）")

    # 5B. 源目录空子目录清理（D6=B：2 次平铺实查替代逐个目录查询，3 秒极速折叠删除并严防误删非空/并发新建目录）
    src_empty_rm = 0
    if clean_empty_src and src_dir_map:
        cand_src_cids: set[str] = {
            dcid for dcid in src_dir_map
            if dcid and dcid != scan_cid and dcid not in resume_st["rmdirs"]
        }
        total_src_cands = len(cand_src_cids)
        if total_src_cands > 0:
            _phase("rmdir", 0, total_src_cands, f"M5 平铺实查源目录剩余文件 ({total_src_cands} 候选)…")
            fast_ok = False
            try:
                _check_cancel()
                rem_files, _, rem_reported = api.list_files_flat(scan_cid)
                live_dirs = api.list_dirs_flat(scan_cid)
                if rem_reported > 0 and len(rem_files) != rem_reported:
                    _log(
                        f"  [M5 降级] 剩余文件数 {len(rem_files)} 与接口 count {rem_reported} 不一致，改走逐层核验防误删"
                    )
                else:
                    fast_ok = True
                    live_parent: dict[str, str] = {}
                    live_dir_ids: set[str] = set()
                    for ld in live_dirs:
                        lid = str(ld.get("id") or ld.get("cid") or "").strip()
                        lpid = str(ld.get("parent_id") or ld.get("pid") or "").strip()
                        if lid and lid != scan_cid:
                            live_dir_ids.add(lid)
                            live_parent[lid] = lpid or scan_cid
                    for dcid, info_l in src_dir_map.items():
                        if dcid and dcid not in live_parent:
                            live_parent[dcid] = str(info_l[0] or "")

                    non_empty_cids: set[str] = {scan_cid, "0"} | protected_moved_dst_cids

                    def _mark_ancestors(start_c: str) -> None:
                        cur_c = str(start_c or "").strip()
                        for _ in range(64):
                            if not cur_c or cur_c in non_empty_cids:
                                break
                            non_empty_cids.add(cur_c)
                            cur_c = live_parent.get(cur_c, "")

                    # 1) 任何剩余文件的父目录及祖先均不可删
                    for rf in rem_files:
                        _mark_ancestors(str(rf.get("parent_id") or rf.get("pid") or ""))
                    # 2) 云端存在但不在本轮候选白名单中的目录（含并发新建目录或 keep_source_category_dirs 保留目录）及其祖先均不可删
                    for lid in live_dir_ids:
                        if lid not in cand_src_cids:
                            _mark_ancestors(lid)

                    confirmed_empty: set[str] = {
                        dcid for dcid in cand_src_cids
                        if dcid in live_dir_ids
                        and dcid not in non_empty_cids
                        and (not guard_fn or guard_fn("rmdir", dcid))
                    }
                    # 折叠为最顶层彻底为空的目录（删顶层即连同其下全空子树一并清空，大幅减少 API 次数）
                    top_empty: list[tuple[str, str]] = [
                        (dcid, live_parent.get(dcid) or str((src_dir_map.get(dcid) or [""])[0] or ""))
                        for dcid in sorted(confirmed_empty)
                        if (live_parent.get(dcid) or "") not in confirmed_empty
                    ]
                    if top_empty:
                        _log(
                            f"  [M5 平铺实查] 确认彻底为空顶层源目录 {len(top_empty)} 个"
                            f"（含嵌套子树共 {len(confirmed_empty)} 个），开始分批清理…"
                        )
                        done_del = 0
                        for off in range(0, len(top_empty), 200):
                            _check_cancel()
                            chunk = top_empty[off : off + 200]
                            cids_del = [c for c, _ in chunk]
                            try:
                                api.batch_delete(cids_del)
                                cloud_ops_count += len(cids_del)
                                own_event_ids.update(cids_del)
                                src_empty_rm += len(cids_del)
                                done_counts["src_empty_rm"] += len(cids_del)
                                done_del += len(cids_del)
                                b_touch: set[str] = set()
                                for dc, dp in chunk:
                                    _append_op({"phase": "rmdir", "cid": dc, "parent_cid": dp, "scope": "src"})
                                    rel_rm = (src_dir_map.get(dc) or ["", dc, ""])[1] or dc
                                    exec_empty_rm_lines.append(f"[清空源子目录] {rel_rm} (cid={dc})")
                                    b_touch.add(dc)
                                    if dp:
                                        b_touch.add(dp)
                                _log(f"  [清空源子目录] 已批量清理 {done_del}/{len(top_empty)} 个空目录")
                                _notify_cloud(b_touch)
                                _phase("rmdir", done_del, len(top_empty), f"M5 已清理 {done_del}/{len(top_empty)} 个空源目录")
                            except Exception as exc:
                                _log(f"  [警告] 批量清理源空目录失败: {exc}")
                    else:
                        _phase("rmdir", total_src_cands, total_src_cands, "M5 核验完成（无残留空源目录）")
            except MergeCancelledError:
                raise
            except Exception as exc:
                _log(f"  [M5 降级] 平铺实查异常（{exc}），回退逐层核验")
                fast_ok = False

            if not fast_ok:
                by_depth: dict[int, list[tuple[str, str, str]]] = defaultdict(list)
                for dcid in cand_src_cids:
                    info_l = src_dir_map[dcid]
                    dpid = str(info_l[0] or "")
                    drel = _norm_rel(info_l[1] if len(info_l) > 1 else "")
                    depth = drel.count("/") if drel else 0
                    by_depth[depth].append((dcid, dpid, drel))
                checked_n = 0
                for depth in sorted(by_depth.keys(), reverse=True):
                    _check_cancel()
                    level_empty: list[tuple[str, str]] = []
                    for dcid, dpid, _ in by_depth[depth]:
                        _check_cancel()
                        checked_n += 1
                        if guard_fn and not guard_fn("rmdir", dcid):
                            continue
                        try:
                            ch = api.list_dir_children(dcid, dirs_only=False)
                            if not ch:
                                level_empty.append((dcid, dpid))
                        except FileNotFoundError:
                            pass
                        except Exception:
                            pass
                        if checked_n % 20 == 0 or checked_n == total_src_cands:
                            _phase("rmdir", checked_n, max(1, total_src_cands), f"M5 逐层核验 {checked_n}/{total_src_cands} 个源目录")
                    if level_empty:
                        for off in range(0, len(level_empty), 200):
                            chunk = level_empty[off : off + 200]
                            cids_del = [c for c, _ in chunk]
                            try:
                                api.batch_delete(cids_del)
                                cloud_ops_count += len(cids_del)
                                own_event_ids.update(cids_del)
                                src_empty_rm += len(cids_del)
                                done_counts["src_empty_rm"] += len(cids_del)
                                b_touch = set()
                                for dc, dp in chunk:
                                    _append_op({"phase": "rmdir", "cid": dc, "parent_cid": dp, "scope": "src"})
                                    rel_rm = (src_dir_map.get(dc) or ["", dc, ""])[1] or dc
                                    exec_empty_rm_lines.append(f"[清空源子目录] {rel_rm} (cid={dc})")
                                    b_touch.add(dc)
                                    b_touch.add(dp)
                                _log(f"  [清空源子目录] 第 {depth + 1} 层已清理 {len(chunk)} 个空目录")
                                _notify_cloud(b_touch)
                            except Exception as exc:
                                _log(f"  [警告] 批量清理源目录第 {depth + 1} 层空目录失败: {exc}")
                    _phase("rmdir", checked_n, max(1, total_src_cands), f"M5 已核验 {checked_n}/{total_src_cands} 个源目录")

    # ============================================================ M6: 可选沉淀回写离线元数据库
    if sink_metadb and meta_store is not None and getattr(meta_store, "writeback", False):
        _phase("sink", 0, max(1, len(items)), "M6 正在将新入库指纹沉淀至离线元数据库…")
        cpath = os.path.join(report_dir, f"sink_conflicts_{run_id}.jsonl")
        for it in items:
            idx_i = int(it.get("idx") or 0)
            if idx_i in resume_st["sunk_items"]:
                continue
            moved_vids_in_item: list[dict[str, Any]] = []
            for mv in (it.get("move_ops") or []):
                if mv.get("file_kind") != "video":
                    continue
                fid = str(mv["fid"])
                ok_rec = moved_ok_fids.get(fid)
                if ok_rec is None:
                    continue
                moved_vids_in_item.append({
                    "orig_name": mv["src_name"],
                    "final_name": ok_rec["name"],
                    "sha1": ok_rec["sha1"],
                    "size": ok_rec["size"],
                    "season_num": mv.get("season_num"),
                    "ep_num": mv.get("ep_num"),
                    "quality_dir": mv.get("qdir") or "",
                })
            if not moved_vids_in_item:
                continue
            mk = str(it.get("media_kind") or "movie")
            mtype = "tv" if mk == "tv" else "movie"
            folder_nm = str(it.get("folder_name") or "")
            yr_m = _YEAR_IN_FOLDER_RE.search(folder_nm)
            yr_val = int(yr_m.group(1)) if yr_m else None
            unit_payload = {
                "sink_meta": {
                    "media_type": mtype,
                    "tmdb_id": int(it["tmdb_id"]),
                    "folder_name": folder_nm,
                    "title_best": folder_nm.split(" (", 1)[0].strip() or folder_nm,
                    "year": yr_val,
                    "is_concert": (mk == "concert"),
                    "series_category": str(it.get("series_cat") or ""),
                    "source_layer": "merge_verified",
                    "score": 1.0,
                    "has_id_anchor": True,
                },
                "succeeded_videos": moved_vids_in_item,
            }
            try:
                meta_store.sink_organized_unit(
                    unit_payload,
                    run_id,
                    source_bit=SRC_MASK_115 | SRC_MASK_TIDY,
                    conflict_log_path=cpath,
                )
                _append_op({"phase": "unit_sunk", "unit_idx": idx_i})
            except Exception as exc:
                _log(f"  [警告] 作品 {folder_nm} 离线库沉淀失败（不影响云端结果）: {exc}")

    # P1-7 大批量合并防洪（无损保留并发外部事件）：
    # 当本轮云端写操作 >400 且完全无错、开启 life 实时增量时，拉取 (pre_life_id, latest] 区间事件，
    # 仅剔除属于本次合并自身 fid/cid 的事件；将其余并发外部变更（如离线下载/App上传）打包交由 linkage.py
    # 写入 life_events 队列，绝不直接跳过吞事件！若区间溢出截断则标记 needs_full=True 交全量对账兜底。
    post_life_cursor: Optional[dict[str, Any]] = None
    if mode == "emby" and not errors and cloud_ops_count > 400 and cfg.life.enabled:
        try:
            if pre_life_id > 0:
                lf = api.iter_life_events(
                    from_id=pre_life_id,
                    channel=cfg.life.channel,
                    app=cfg.life.app,
                    cooldown=max(1.5, float(cfg.life.cooldown or 2.0)),
                    max_pages=10,
                )
                max_lid = int(lf.max_id or 0)
                max_lts = int(lf.max_time or 0)
                if lf.truncated:
                    post_life_cursor = {
                        "poll_id": max_lid,
                        "poll_time": max_lts,
                        "needs_full": True,
                        "external_events": [],
                    }
                    _log(
                        f"[life 防洪降级] 合并期间事件量超 10 页截断（raw={lf.raw_count}），"
                        "已标记 needs_full=1 确保并发外部变更不漏同步"
                    )
                elif max_lid > 0:
                    ext_evs: list[dict[str, Any]] = []
                    for ev in lf.events:
                        if str(ev.file_id or "").strip() in own_event_ids:
                            continue
                        ext_evs.append({
                            "id": int(ev.id),
                            "type": int(ev.type),
                            "file_id": str(ev.file_id or ""),
                            "parent_id": str(ev.parent_id or ""),
                            "name": str(ev.name or ""),
                            "sha1": str(ev.sha1 or ""),
                            "size": int(ev.size or 0),
                            "pickcode": str(ev.pickcode or ""),
                            "update_time": int(ev.update_time or 0),
                        })
                    post_life_cursor = {
                        "poll_id": max_lid,
                        "poll_time": max_lts,
                        "needs_full": False,
                        "external_events": ext_evs,
                    }
                    _log(
                        f"[life 防洪校验完成] 区间事件 {len(lf.events)} 条，剔除合并自身后保留并发外部事件 {len(ext_evs)} 条，"
                        f"最新水位 #{max_lid}"
                    )
            else:
                lid, lt = api.latest_life_event(channel=cfg.life.channel, app=cfg.life.app)
                if lid > 0:
                    post_life_cursor = {
                        "poll_id": int(lid),
                        "poll_time": int(lt),
                        "needs_full": True,
                        "external_events": [],
                    }
        except Exception as exc:
            _log(f"  [提示] 采样并核验生活事件水位失败（不推进游标，将由常规轮询兜底）: {exc}")

    # ============================================================ M7: Emby 模式写入原子 fs_ops 联动队列
    fs_ops_id: Optional[int] = None
    fs_items = [*fs_ops_dirs, *fs_ops_files, *fs_ops_deletes]
    if mode == "emby" and fs_items:
        _phase("linkage", 0, 1, f"M7 投递本地 STRM 与 Emby 局部刷新联动（{len(fs_items)} 项变更）…")
        payload_fs: dict[str, Any] = {
            "source": "merge",
            "merge_job_id": int(job_id),
            "target_mappings": sorted(fs_ops_mappings),
            "confirm_local": int(confirm_local_del_count),
            "defer_empty_prune": bool(emby_prune_mode == "delayed" and confirm_local_del_count > 0),
            "flush_all_emby": True,
            "post_life_cursor": post_life_cursor,
            "items": fs_items,
        }
        conn_fs = connect(cfg.db_path, readonly=False)
        try:
            fs_ops_id = fs_ops_add(
                conn_fs,
                op="upload",
                uid=cur_uid or plan_uid,
                payload=payload_fs,
                cloud_state="partial" if errors else "done",
                cloud_detail={
                    "source": "merge",
                    "merge_job_id": int(job_id),
                    "moved": int(done_counts["move"]),
                    "old_deleted": int(done_counts["del_old"]),
                    "old_empty_rm": int(old_empty_rm),
                },
                local_state="queued",
            )
        finally:
            conn_fs.close()
        _log(
            f"[STRM/Emby 联动已投递] fs_ops#{fs_ops_id} | 映射={','.join(sorted(fs_ops_mappings))} | "
            f"新增目录 {len(fs_ops_dirs)} / 移入文件 {len(fs_ops_files)} / 旧库洗删 {len(fs_ops_deletes)}"
        )

    # 生成完整可下载的正式执行报告 merge_115_apply_<run_id>.txt（含全部搬运、旧库洗版删除、源侧回收站与空目录明细）
    apply_report_path = os.path.join(report_dir, f"merge_115_apply_{run_id}.txt")
    try:
        rep_lines = [
            f"========== hub115 合并入库与跨库洗版执行报告 ({run_id}) ==========",
            f"源目录    : {plan.get('scan_path') or scan_cid} (cid={scan_cid})",
            f"合并模式  : {'Emby 媒体库' if mode == 'emby' else '自定义 115 文件夹'}",
            f"执行统计  : 建目录 {done_counts['mkdir']} | 搬运入库 {done_counts['move']} | 旧库洗删 {done_counts['del_old']} (释放 {human_size(old_freed_bytes_actual)}) | 源侧回收站 {done_counts['del_src']} (释放 {human_size(src_freed_bytes_actual)}) | 清空目录 旧{old_empty_rm}+源{src_empty_rm} | 错误 {len(errors)} | 跳过 {skipped_changed} | 拦截 {guard_skipped}",
        ]
        if fs_ops_id:
            rep_lines.append(f"STRM 联动 : fs_ops#{fs_ops_id} | 涉及映射: {', '.join(sorted(fs_ops_mappings))}")
        if errors:
            rep_lines.extend(["", "---- 错误明细 ----", *[f"  [ERR] {e}" for e in errors]])
        if exec_old_del_lines:
            rep_lines.extend([f"", f"---- 旧库洗版删除明细 ({len(exec_old_del_lines)} 项，释放 {human_size(old_freed_bytes_actual)}) ----", *exec_old_del_lines])
        if exec_src_del_lines:
            rep_lines.extend([f"", f"---- 源侧回收站删除明细 ({len(exec_src_del_lines)} 项，释放 {human_size(src_freed_bytes_actual)}) ----", *exec_src_del_lines])
        if exec_moved_lines:
            rep_lines.extend([f"", f"---- 搬运入库明细 ({len(exec_moved_lines)} 项) ----", *exec_moved_lines])
        if exec_empty_rm_lines:
            rep_lines.extend([f"", f"---- 空目录清理明细 ({len(exec_empty_rm_lines)} 项) ----", *exec_empty_rm_lines])
        Path(apply_report_path).write_text("\n".join(rep_lines) + "\n", encoding="utf-8")
    except OSError:
        apply_report_path = ""

    _log(
        f"========== 合并执行汇总: 建目录 {done_counts['mkdir']} | 搬运 {done_counts['move']} | "
        f"旧库洗删 {done_counts['del_old']} ({human_size(old_freed_bytes_actual)}) | "
        f"源侧回收站 {done_counts['del_src']} ({human_size(src_freed_bytes_actual)}) | "
        f"清空目录 旧{old_empty_rm}+源{src_empty_rm} | 错误 {len(errors)} =========="
    )

    return {
        "task_mode": "merge",
        "mode": mode,
        "run_id": run_id,
        "done": {
            "mkdir": int(done_counts["mkdir"]),
            "move": int(done_counts["move"]),
            "del_old": int(done_counts["del_old"]),
            "del_src": int(done_counts["del_src"]),
            "old_empty_rm": int(old_empty_rm),
            "src_empty_rm": int(src_empty_rm),
        },
        "old_freed_bytes": int(old_freed_bytes_actual),
        "src_freed_bytes": int(src_freed_bytes_actual),
        "report_file": os.path.basename(apply_report_path) if apply_report_path else "",
        "errors": len(errors),
        "error_samples": errors[:20],
        "skipped_changed": int(skipped_changed),
        "guard_skipped": int(guard_skipped),
        "cloud_ops_count": int(cloud_ops_count),
        "fs_ops_id": fs_ops_id,
        "fs_ops_mappings": sorted(fs_ops_mappings),
        "post_life_cursor": post_life_cursor,
        "ops_log": ops_log_path,
        "touched_cids": sorted(touched_cids),
    }


__all__ = ["apply_saved_merge_plan"]
