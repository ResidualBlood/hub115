# -*- coding: utf-8 -*-
"""
115 六阶段批量执行引擎（core/p115/executor.py）。

职责：
  - 支持直接 --apply、按已审核计划 --apply-plan plan_115_<run_id>.json 执行，以及 --resume 断点续跑；
  - 执行顺序：P0 mkdirs -> P1 pre-rename -> P2 move -> P3 post-rename -> 单元验收与离线库沉淀 -> P4 junk delete -> P5 轻量复核 -> P6 清理确认已掏空源目录；
  - 逐 fid 账本 + 异常对账 + 单单元正片失败自动回迁同批字幕（绝不产生孤儿字幕、绝不误删非空源目录、绝不脏沉淀离线库）；
  - 实时追加落盘 tidy_reports/ops_115_<run_id>.jsonl（支持 --undo-115 逆向无损回滚）与 result_115_<run_id>.json。
"""

from __future__ import annotations

import json
import os
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from api115.planner import FileMoveTask, ScheduledTask, compile_collision_free_schedule
from api115.ratelimit import BudgetExceededError

from .organizer import TidyCancelledError
from .p115_fs import P115FS


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm_rel(path: str) -> str:
    s = str(path or "").replace("\\", "/").strip("/")
    return "" if s in ("", ".") else s


def _load_resume_state(resume_log_path: str) -> dict[str, Any]:
    """解析之前中断的 ops_115_<run_id>.jsonl，还原已完成的 mkdir / pre-rename / move / post-rename / delete 与源目录状态。"""
    state: dict[str, Any] = {
        "created_dirs": {},     # rel_path -> cid
        "pre_renamed": set(),   # fids
        "moved": {},            # fid -> new_pid
        "post_renamed": set(),  # fids
        "deleted": set(),       # fids
        "sunk_units": set(),    # unit_idx
        "touched_src_pids": set(),
    }
    if not resume_log_path or not os.path.isfile(resume_log_path):
        return state
    with open(resume_log_path, "r", encoding="utf-8") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            phase = rec.get("phase")
            if phase == "mkdir" and rec.get("rel_path") and rec.get("cid"):
                state["created_dirs"][_norm_rel(rec["rel_path"])] = str(rec["cid"])
            elif phase == "rename_pre" and rec.get("fid"):
                state["pre_renamed"].add(str(rec["fid"]))
            elif phase == "move" and rec.get("fid") and rec.get("new_pid"):
                state["moved"][str(rec["fid"])] = str(rec["new_pid"])
                if rec.get("old_pid"):
                    state["touched_src_pids"].add(str(rec["old_pid"]))
            elif phase == "compensate" and rec.get("fid"):
                cfid = str(rec["fid"])
                state["moved"].pop(cfid, None)
                state["pre_renamed"].discard(cfid)
                state["post_renamed"].discard(cfid)
            elif phase == "rename_post" and rec.get("fid"):
                state["post_renamed"].add(str(rec["fid"]))
            elif phase == "delete" and rec.get("fid"):
                state["deleted"].add(str(rec["fid"]))
                if rec.get("old_pid"):
                    state["touched_src_pids"].add(str(rec["old_pid"]))
            elif phase == "unit_sunk" and rec.get("unit_idx") is not None:
                state["sunk_units"].add(int(rec["unit_idx"]))
    return state


class P115Executor:
    """115 批量执行引擎（兼容 run_tidy 的 executor 回调签名，并支持 --apply-plan 独立调度）。"""

    def __init__(
        self,
        api_client: Any,
        *,
        scan_cid: str,
        out_cid: str,
        scan_cloud_path: str = "",
        out_cloud_path: str = "",
        p115_fs: Optional[P115FS] = None,
        dedupe_source: bool = False,
        verify_mode: str = "light",
        resume_ops_log: str = "",
        existing_out_dirs: Optional[dict[str, str]] = None,
        scan_dir_map: Optional[dict[str, tuple[str, str]]] = None,
        verify_live_before_apply: bool = False,
        phase_fn: Optional[Callable[[str, int, int, str], None]] = None,
        cancel_fn: Optional[Callable[[], bool]] = None,
        guard_fn: Optional[Callable[[str, str], bool]] = None,
        on_cloud_change: Optional[Callable[[set[str]], None]] = None,
    ):
        self.api = api_client
        self.scan_cid = str(scan_cid or "0").strip()
        self.out_cid = str(out_cid or self.scan_cid).strip()
        self.scan_cloud_path = scan_cloud_path.strip("/")
        self.out_cloud_path = out_cloud_path.strip("/")
        self.p115_fs = p115_fs
        self.dedupe_source = bool(dedupe_source)
        self.verify_mode = verify_mode
        self.resume_ops_log = (resume_ops_log or "").strip()
        self.verify_live_before_apply = bool(verify_live_before_apply)
        self.phase_fn = phase_fn
        self.cancel_fn = cancel_fn
        self.guard_fn = guard_fn
        self.on_cloud_change = on_cloud_change
        self.guard_skipped = 0
        self.skipped_changed = 0
        self.touched_dirs_all: set[str] = {self.scan_cid, self.out_cid}

        # rel_dir(相对 out_cid) -> cid（已知现存目录）
        self.known_out_dirs: dict[str, str] = dict(existing_out_dirs or {})
        # scan_dir_cid -> (parent_cid, rel_dir相对scan_cid)
        self.scan_dir_map: dict[str, tuple[str, str]] = dict(scan_dir_map or {})
        if self.p115_fs is not None:
            self._extract_dir_maps_from_fs()

    def _extract_dir_maps_from_fs(self) -> None:
        fs = self.p115_fs
        if fs is None:
            return
        out_pref = self.out_cloud_path
        for dn in fs.all_out_dirs():
            if not dn.cid:
                continue
            cp = dn.cloud_path.strip("/")
            if not out_pref:
                rel = cp
            elif cp == out_pref:
                rel = ""
            elif cp.startswith(out_pref + "/"):
                rel = cp[len(out_pref) + 1:]
            else:
                continue
            self.known_out_dirs[_norm_rel(rel)] = dn.cid

        scan_pref = self.scan_cloud_path
        for dn in fs.all_scan_dirs():
            if not dn.cid:
                continue
            cp = dn.cloud_path.strip("/")
            if not scan_pref:
                rel = cp
            elif cp == scan_pref:
                rel = ""
            elif cp.startswith(scan_pref + "/"):
                rel = cp[len(scan_pref) + 1:]
            else:
                continue
            self.scan_dir_map[dn.cid] = (dn.parent_cid, _norm_rel(rel))

    def _collect_existing_names_by_dir(self, tasks: list[FileMoveTask]) -> dict[str, set[str]]:
        out: dict[str, set[str]] = defaultdict(set)
        if self.p115_fs is None:
            return out
        # 收集扫描树中每个源目录与已加载目标目录的现有文件名
        for vf in self.p115_fs._file_by_vpath.values():
            parent_vp = os.path.dirname(vf.path)
            dn = self.p115_fs.dir_node(parent_vp)
            if dn is not None and dn.cid:
                out[f"cid:{dn.cid}"].add(vf.name.lower())
            # 同时按相对输出目录键入，覆盖目标目录冲突检查
            try:
                rel_out = _norm_rel(self.p115_fs.vpath_to_rel(parent_vp, self.p115_fs.out_vroot))
                if rel_out != ".." and not rel_out.startswith("../"):
                    out[f"out:{rel_out}"].add(vf.name.lower())
            except ValueError:
                pass
        for t in tasks:
            out[t.src_dir_key].add(t.old_name.lower())
        return out

    def _reconcile_rename_batch(
        self,
        items: list[ScheduledTask],
        target_attr: str,
        dir_cid_getter: Callable[[ScheduledTask], str],
    ) -> dict[str, str]:
        """改名批异常后的云端对账：按目录列一次子项，回填每个 fid 真实名称。"""
        by_cid: dict[str, list[ScheduledTask]] = defaultdict(list)
        for st in items:
            by_cid[dir_cid_getter(st)].append(st)
        actual_names: dict[str, str] = {}
        for cid, grp in by_cid.items():
            if not cid:
                continue
            try:
                children = self.api.list_dir_children(cid, dirs_only=False)
                for ch in children:
                    actual_names[str(ch["id"])] = str(ch["name"])
            except (BudgetExceededError, TidyCancelledError):
                raise
            except Exception:
                pass
        return actual_names

    def __call__(
        self,
        *,
        unit_ops: list[dict[str, Any]],
        scan_root: str,
        dest_root: str,
        run_id: str,
        commit_wb_fn: Optional[Callable[[Any, str], bool]] = None,
        sink_fn: Optional[Callable[[dict[str, Any], str], None]] = None,
        emit: Callable[[str], None] = print,
        report_dir: Optional[str] = None,
        verify_live_before_apply: bool = False,
    ) -> tuple[Counter, int, int, str]:
        rdir = report_dir or os.path.join(os.getcwd(), "tidy_reports")
        os.makedirs(rdir, exist_ok=True)
        ops_log_path = self.resume_ops_log if (self.resume_ops_log and os.path.isfile(self.resume_ops_log)) else os.path.join(rdir, f"ops_115_{run_id}.jsonl")
        result_path = os.path.join(rdir, f"result_115_{run_id}.json")

        resume = _load_resume_state(self.resume_ops_log)
        for rel_d, cid_d in resume["created_dirs"].items():
            self.known_out_dirs[rel_d] = cid_d
        if self.known_out_dirs:
            self.api.seed_dir_cache(self.out_cid, {k: v for k, v in self.known_out_dirs.items() if k})

        # 若是 --apply-plan 或 --p115-tree 快照执行，强制做一次平铺轻量核验（1 万文件仅 ~9 次 OpenAPI）
        eff_verify = bool(verify_live_before_apply or self.verify_live_before_apply)
        live_files_by_fid: Optional[dict[str, dict[str, Any]]] = None
        def _emit_phase(ph: str, cur: int, tot: int, msg: str = "") -> None:
            if self.phase_fn is not None:
                try:
                    self.phase_fn(ph, cur, tot, msg)
                except Exception:
                    pass

        def _check_cancel(stage: str) -> None:
            if self.cancel_fn is not None and self.cancel_fn():
                raise TidyCancelledError(f"用户已请求取消（安全停在 {stage}）")

        def _notify_touched(cids: set[str]) -> None:
            clean = {str(c) for c in cids if c and str(c) != "0"}
            if not clean:
                return
            self.touched_dirs_all.update(clean)
            if self.on_cloud_change is not None:
                try:
                    self.on_cloud_change(clean)
                except Exception:
                    pass

        if eff_verify and self.verify_mode != "none":
            _emit_phase("verify", 0, 1, "平铺核对扫描目录现状")
            emit(" [115 计划核验] 平铺核对扫描目录现状（验证 fid/父目录/大小/SHA-1 未变动）...")
            live_raw, _, _ = self.api.list_files_flat(self.scan_cid)
            live_files_by_fid = {str(it["id"]): it for it in live_raw}

        # 1. 把 unit_ops 展开为 fid 级 FileMoveTask 与 DeleteTask
        tasks: list[FileMoveTask] = []
        junk_deletes_by_unit: dict[int, list[dict[str, Any]]] = defaultdict(list)
        unit_video_fids: dict[int, set[str]] = defaultdict(set)
        unit_sub_fids: dict[int, set[str]] = defaultdict(set)
        skipped_changed = 0
        seq_counter = 0

        for u_idx, uo in enumerate(unit_ops):
            # 若启用了云端核验，先整单元预检正片是否发生变动（任一正片变动则整单元跳过，杜绝孤儿字幕）
            unit_ops_raw = uo.get("ops") or []
            if live_files_by_fid is not None:
                unit_video_changed = False
                for op in unit_ops_raw:
                    if op.get("act") == "delete" or not op.get("is_video", False):
                        continue
                    fid_chk = str(op.get("fid") or "").strip()
                    if not fid_chk or fid_chk in resume["moved"]:
                        continue
                    lv = live_files_by_fid.get(fid_chk)
                    fsize_chk = int(op.get("size") or (op.get("meta") or {}).get("size") or 0)
                    sha1_chk = str(op.get("sha1") or (op.get("meta") or {}).get("sha1") or "").strip().upper()
                    spid_chk = str(op.get("parent_cid") or "").strip()
                    if (
                        lv is None
                        or (fsize_chk > 0 and int(lv["size"]) != fsize_chk)
                        or (len(sha1_chk) == 40 and len(lv["sha1"]) == 40 and lv["sha1"] != sha1_chk)
                        or (spid_chk and str(lv["parent_id"]) != spid_chk)
                    ):
                        unit_video_changed = True
                        break
                if unit_video_changed:
                    skipped_changed += len(unit_ops_raw)
                    emit(f"   [跳过整单元-正片云端已变动] {uo.get('label', '')}")
                    continue

            # 可选 --p115-dedupe：把规划期检出库内已有同 SHA-1 的源重复文件列入待删清单（同样经云端核验）
            if self.dedupe_source:
                for dup in (uo.get("dup_in_library") or []):
                    dfid = str(dup.get("fid") or "").strip()
                    if not dfid or dfid in resume["deleted"]:
                        continue
                    if live_files_by_fid is not None:
                        lv = live_files_by_fid.get(dfid)
                        dsha = str(dup.get("sha1") or "").strip().upper()
                        if lv is None or (len(dsha) == 40 and len(lv["sha1"]) == 40 and lv["sha1"] != dsha):
                            skipped_changed += 1
                            continue
                    junk_deletes_by_unit[u_idx].append({
                        "fid": dfid,
                        "src": dup.get("src", ""),
                        "src_pid": str(dup.get("parent_cid") or ""),
                        "size": int(dup.get("size") or 0),
                        "sha1": dup.get("sha1", ""),
                        "reason": "库内已存在同SHA1重复文件(--p115-dedupe)",
                    })

            for op in unit_ops_raw:
                act = op["act"]
                src = op["src"]
                dst = op.get("dst") or ""
                meta = dict(op.get("meta") or {})

                nd = self.p115_fs.node(src) if self.p115_fs is not None else None
                fid = str(op.get("fid") or (nd.fid if nd else "")).strip()
                src_pid = str(op.get("parent_cid") or (nd.parent_cid if nd else "")).strip()
                sha1 = str(op.get("sha1") or meta.get("sha1") or (nd.sha1 if nd else "")).strip().upper()
                fsize = int(op.get("size") or meta.get("size") or (nd.size if nd else 0))
                old_name = str((nd.name if nd else "") or op.get("orig_name") or meta.get("orig_name") or os.path.basename(src))

                if not fid:
                    continue

                if act == "delete":
                    if fid in resume["deleted"]:
                        continue
                    is_wash_op = bool(op.get("is_wash", False))
                    w_fid = str(op.get("wash_winner_fid") or "").strip()
                    w_size = int(op.get("wash_winner_size") or 0)
                    w_sha1 = str(op.get("wash_winner_sha1") or "").strip().upper()
                    if not w_fid and op.get("wash_winner_src") and self.p115_fs is not None:
                        wnd = self.p115_fs.node(op["wash_winner_src"])
                        if wnd is not None:
                            w_fid = wnd.fid
                            if not w_size:
                                w_size = int(wnd.size or 0)
                            if not w_sha1:
                                w_sha1 = str(wnd.sha1 or "").strip().upper()
                    if live_files_by_fid is not None:
                        lv_del = live_files_by_fid.get(fid)
                        if lv_del is None:
                            skipped_changed += 1
                            continue
                        if fsize > 0 and int(lv_del["size"]) != fsize:
                            skipped_changed += 1
                            emit(f"   [跳过删除-败者大小已变更] fid={fid} {old_name}")
                            continue
                        if len(sha1) == 40 and len(lv_del["sha1"]) == 40 and lv_del["sha1"] != sha1:
                            skipped_changed += 1
                            emit(f"   [跳过删除-败者SHA1已变更] fid={fid} {old_name}")
                            continue
                        if is_wash_op:
                            # 强制 fail-closed：洗版淘汰前必须核验胜者 fid 非空且仍在云端、大小与 SHA-1 未变更
                            if not w_fid:
                                skipped_changed += 1
                                emit(f"   [洗版安全跳过-缺少胜者fid] 保留原文件 fid={fid} {old_name}")
                                continue
                            lv_win = live_files_by_fid.get(w_fid)
                            if lv_win is None:
                                skipped_changed += 1
                                emit(f"   [洗版安全跳过-胜者已不在云端] winner={w_fid}，保留原文件 fid={fid} {old_name}")
                                continue
                            if w_size > 0 and int(lv_win["size"]) != w_size:
                                skipped_changed += 1
                                emit(f"   [洗版安全跳过-胜者大小已变更] winner={w_fid}，保留原文件 fid={fid} {old_name}")
                                continue
                            if len(w_sha1) == 40 and len(lv_win["sha1"]) == 40 and lv_win["sha1"] != w_sha1:
                                skipped_changed += 1
                                emit(f"   [洗版安全跳过-胜者SHA1已变更] winner={w_fid}，保留原文件 fid={fid} {old_name}")
                                continue
                    junk_deletes_by_unit[u_idx].append({
                        "fid": fid,
                        "src": src,
                        "src_pid": src_pid,
                        "size": fsize,
                        "sha1": sha1,
                        "reason": op.get("reason", ""),
                        "is_wash": is_wash_op,
                        "wash_winner_fid": w_fid,
                    })
                    continue

                if live_files_by_fid is not None and fid not in resume["moved"]:
                    lv = live_files_by_fid.get(fid)
                    if lv is None:
                        skipped_changed += 1
                        emit(f"   [跳过-云端已不在] fid={fid} {old_name}")
                        continue
                    if fsize > 0 and int(lv["size"]) != fsize:
                        skipped_changed += 1
                        emit(f"   [跳过-大小已变更] fid={fid} {old_name}")
                        continue
                    if len(sha1) == 40 and len(lv["sha1"]) == 40 and lv["sha1"] != sha1:
                        skipped_changed += 1
                        emit(f"   [跳过-SHA1已变更] fid={fid} {old_name}")
                        continue
                    if src_pid and str(lv["parent_id"]) != src_pid:
                        skipped_changed += 1
                        emit(f"   [跳过-源目录已变动] fid={fid} {old_name}")
                        continue

                src_dir_vp = os.path.dirname(src)
                dst_dir_vp = os.path.dirname(dst)
                try:
                    src_rel_dir = _norm_rel(os.path.relpath(os.path.abspath(src_dir_vp), os.path.abspath(scan_root)))
                    if src_rel_dir == ".." or src_rel_dir.startswith("../"):
                        src_rel_dir = ""
                except ValueError:
                    src_rel_dir = ""
                try:
                    dst_rel_dir = _norm_rel(os.path.relpath(os.path.abspath(dst_dir_vp), os.path.abspath(dest_root)))
                    if dst_rel_dir == ".." or dst_rel_dir.startswith("../"):
                        dst_rel_dir = ""
                except ValueError:
                    dst_rel_dir = ""

                # 用统一目录键判定是否同目录（若 out_cid == scan_cid 且相对路径一致，或已知目标 cid == src_pid）
                known_dst_cid = self.known_out_dirs.get(dst_rel_dir, "")
                if known_dst_cid and src_pid and known_dst_cid == src_pid:
                    src_dir_key = f"cid:{src_pid}"
                    dst_dir_key = f"cid:{src_pid}"
                elif self.out_cid == self.scan_cid and dst_rel_dir == src_rel_dir:
                    src_dir_key = f"cid:{src_pid}" if src_pid else f"out:{dst_rel_dir}"
                    dst_dir_key = src_dir_key
                else:
                    src_dir_key = f"cid:{src_pid}" if src_pid else f"scan:{src_rel_dir}"
                    dst_dir_key = f"cid:{known_dst_cid}" if known_dst_cid else f"out:{dst_rel_dir}"

                final_name = os.path.basename(dst).replace("/", "／").replace("\\", "＼")
                is_vid = bool(op.get("is_video", False))
                if is_vid:
                    unit_video_fids[u_idx].add(fid)
                else:
                    unit_sub_fids[u_idx].add(fid)

                # 断点续跑幂等守卫：若该 fid 在上次中断前已完全到位且最终改名已完成，直接跳过重排防止误判 CONFLICT 或错迁字幕
                same_dir_op = (src_dir_key == dst_dir_key)
                if same_dir_op:
                    if (fid in resume["post_renamed"]) or (fid in resume["pre_renamed"] and old_name != final_name):
                        if live_files_by_fid is None or (live_files_by_fid.get(fid) and str(live_files_by_fid[fid].get("name") or "") == final_name):
                            continue
                elif fid in resume["moved"]:
                    if (old_name == final_name) or (fid in resume["post_renamed"]):
                        continue
                    if live_files_by_fid is not None:
                        lv_m = live_files_by_fid.get(fid)
                        if lv_m is not None and str(lv_m.get("name") or "") == final_name:
                            continue

                tasks.append(FileMoveTask(
                    fid=fid,
                    src_pid=src_pid,
                    src_dir_key=src_dir_key,
                    src_rel_dir=src_rel_dir,
                    dst_dir_key=dst_dir_key,
                    dst_rel_dir=dst_rel_dir,
                    old_name=old_name,
                    final_name=final_name,
                    act=act,
                    is_video=is_vid,
                    size=fsize,
                    sha1=sha1,
                    unit_idx=u_idx,
                    unit_label=uo.get("label", ""),
                    tmdb_id=uo.get("tmdb_id"),
                    source_layer=uo.get("source_layer", ""),
                    reason=op.get("reason", ""),
                    meta=meta,
                ))

        existing_names = self._collect_existing_names_by_dir(tasks)
        # 补齐实时扫描到的源目录现有文件名（对快照核验和 --apply-plan 都有效）
        if live_files_by_fid:
            for it in live_files_by_fid.values():
                lpid = str(it.get("parent_id") or "").strip()
                lnm = str(it.get("name") or "")
                if lpid and lnm:
                    existing_names[f"cid:{lpid}"].add(lnm.lower())
        # --apply-plan（无 p115_fs）时，按需列举已存在的目标目录现有文件名，防止 P3 改名悄悄制造同名文件
        if self.p115_fs is None:
            needed_existing_dsts: dict[str, str] = {}
            for t in tasks:
                rel_d = t.dst_rel_dir
                dcid = self.known_out_dirs.get(rel_d) if rel_d else self.out_cid
                if dcid and dcid not in needed_existing_dsts and f"cid:{dcid}" not in existing_names:
                    needed_existing_dsts[dcid] = rel_d
            if needed_existing_dsts:
                emit(f" [115 目标预检] 按需核查 {len(needed_existing_dsts)} 个已存在目标目录防撞名...")
                for dcid, rel_d in needed_existing_dsts.items():
                    try:
                        children = self.api.list_dir_children(dcid, dirs_only=False)
                        for ch in children:
                            cnm = str(ch.get("name") or "")
                            if cnm:
                                existing_names[f"cid:{dcid}"].add(cnm.lower())
                                existing_names[f"out:{rel_d}"].add(cnm.lower())
                    except (BudgetExceededError, TidyCancelledError):
                        raise
                    except Exception as exc:
                        emit(f"   [警告] 预检目标目录 cid={dcid} ({rel_d or '/'}) 失败，移动期将继续查重: {exc}")

        schedule = compile_collision_free_schedule(tasks, existing_names_by_dir=existing_names)

        done: Counter = Counter()
        errs = 0
        empty_rm = 0
        touched_src_pids: set[str] = set(resume["touched_src_pids"])
        newly_created_cids: set[str] = set()
        dst_rel_to_cid: dict[str, str] = {"": self.out_cid, **self.known_out_dirs}

        # 逐 fid 账本
        fid_pre_ok: set[str] = set(resume["pre_renamed"])
        fid_moved_to: dict[str, str] = dict(resume["moved"])
        fid_post_ok: set[str] = set(resume["post_renamed"])
        fid_failed: set[str] = set()
        fid_skipped_conflict: set[str] = set()
        for cst in schedule.conflicts:
            fid_skipped_conflict.add(cst.task.fid)
            done["skipped_dup"] += 1
            emit(f"   [跳过-目标已存在同名最终文件] fid={cst.task.fid} {cst.task.final_name}")
        fid_cur_name: dict[str, str] = {st.task.fid: st.task.old_name for st in schedule.items}
        for st in schedule.pre_renames:
            if st.task.fid in fid_pre_ok:
                fid_cur_name[st.task.fid] = st.pre_name
        for st in schedule.post_renames:
            if st.task.fid in fid_post_ok:
                fid_cur_name[st.task.fid] = st.post_name

        # 用于 result_115_<run_id>.json（供两阶段 --sink-result 离线沉淀）
        sunk_records_out: list[dict[str, Any]] = []

        is_new_log = not os.path.exists(ops_log_path) or os.path.getsize(ops_log_path) == 0
        # 续跑追加前修复可能因上次强杀导致的截断尾行（补换行，避免新记录拼接成坏 JSON）
        if not is_new_log:
            try:
                with open(ops_log_path, "rb+") as _rfp:
                    _rfp.seek(-1, os.SEEK_END)
                    if _rfp.read(1) != b"\n":
                        _rfp.write(b"\n")
            except OSError:
                pass
        with open(ops_log_path, "a", encoding="utf-8") as log_fp:
            def _write_log(rec: dict[str, Any]) -> None:
                nonlocal seq_counter
                seq_counter += 1
                rec_out = {"run_id": run_id, "seq": seq_counter, "ts": _now_iso(), **rec}
                log_fp.write(json.dumps(rec_out, ensure_ascii=False) + "\n")
                log_fp.flush()

            def _fsync_log() -> None:
                try:
                    log_fp.flush()
                    os.fsync(log_fp.fileno())
                except OSError:
                    pass

            if is_new_log:
                _write_log({
                    "phase": "meta",
                    "scan_cid": self.scan_cid,
                    "scan_path": self.scan_cloud_path,
                    "out_cid": self.out_cid,
                    "out_path": self.out_cloud_path,
                    "user_id": self.api.user_id,
                })
                _fsync_log()

            budget_stopped = False
            try:
                # ---------- P0: 创建不存在的目标叶子目录 ----------
                _check_cancel("P0")
                all_needed_dsts = sorted({
                    st.task.dst_rel_dir for st in schedule.items
                    if st.mode not in ("SKIP", "CONFLICT", "INPLACE", "TMP_INPLACE") and st.task.dst_rel_dir
                })
                mkdir_leaves = [d for d in schedule.mkdirs if d not in dst_rel_to_cid]
                if mkdir_leaves:
                    _emit_phase("P0", 0, len(mkdir_leaves), f"新建目标目录 {len(mkdir_leaves)} 个")
                    emit(f" [P0 建目录] 需新建目标叶子目录 {len(mkdir_leaves)} 个（已存在目录 0 次调用）...")
                    for idx_m, rel_d in enumerate(mkdir_leaves, 1):
                        _check_cancel("P0")
                        cid = self.api.ensure_dir(rel_d, pid=self.out_cid)
                        was_known = (cid in self.known_out_dirs.values())
                        dst_rel_to_cid[rel_d] = cid
                        if not was_known:
                            newly_created_cids.add(cid)
                        _write_log({"phase": "mkdir", "cid": cid, "rel_path": rel_d, "preexisting": was_known})
                        if idx_m % 10 == 0 or idx_m == len(mkdir_leaves):
                            _emit_phase("P0", idx_m, len(mkdir_leaves), f"新建目录 {idx_m}/{len(mkdir_leaves)}")
                    _fsync_log()
                    _notify_touched({self.out_cid} | newly_created_cids)

                # 确保所有非叶子但作为 move 目标的相对目录也有 cid
                for rel_d in all_needed_dsts:
                    if rel_d not in dst_rel_to_cid:
                        cid = self.api.ensure_dir(rel_d, pid=self.out_cid)
                        was_known = (cid in self.known_out_dirs.values())
                        dst_rel_to_cid[rel_d] = cid
                        if not was_known:
                            newly_created_cids.add(cid)
                        _write_log({"phase": "mkdir", "cid": cid, "rel_path": rel_d, "preexisting": was_known})
                _fsync_log()

                # ---------- P1: 前置改名（RM 最终名 + TMP 临时名 + 安全原地改名；逐块实时落盘 ops 日志） ----------
                _check_cancel("P1")
                p1_todo = [st for st in schedule.pre_renames if st.task.fid not in fid_pre_ok]
                if p1_todo:
                    p1_valid: list[ScheduledTask] = []
                    for st in p1_todo:
                        ext_old = os.path.splitext(st.task.old_name)[1].lower()
                        ext_new = os.path.splitext(st.pre_name)[1].lower()
                        if ext_old and ext_new != ext_old:
                            errs += 1
                            fid_failed.add(st.task.fid)
                            emit(f"   [警告] P1 跳过扩展名不一致条目: fid={st.task.fid} '{st.task.old_name}' -> '{st.pre_name}'")
                            continue
                        p1_valid.append(st)
                    p1_todo = p1_valid
                if p1_todo:
                    _emit_phase("P1", 0, len(p1_todo), f"前置批量改名 {len(p1_todo)} 项")
                    emit(f" [P1 前置改名] 批量改名 {len(p1_todo)} 项...")
                    p1_by_fid = {st.task.fid: st for st in p1_todo}
                    pairs = [(st.task.fid, st.pre_name) for st in p1_todo]
                    olds = {st.task.fid: st.task.old_name for st in p1_todo}

                    def _on_p1_chunk(done_pairs: list[tuple[str, str]]) -> None:
                        for cfid, cname in done_pairs:
                            st = p1_by_fid.get(cfid)
                            if st is None or cfid in fid_pre_ok:
                                continue
                            fid_pre_ok.add(cfid)
                            fid_cur_name[cfid] = cname
                            _write_log({
                                "phase": "rename_pre",
                                "act": st.task.act,
                                "fid": cfid,
                                "sha1": st.task.sha1,
                                "size": st.task.size,
                                "old_pid": st.task.src_pid,
                                "old_name": st.task.old_name,
                                "old_rel_dir": st.task.src_rel_dir,
                                "new_pid": st.task.src_pid,
                                "new_name": cname,
                                "new_rel_dir": st.task.src_rel_dir,
                                "unit_label": st.task.unit_label,
                                "tmdb_id": st.task.tmdb_id,
                            })
                            if st.mode == "INPLACE":
                                done[st.task.act] += 1
                        _fsync_log()
                        # 缓存根治：前置改名真实修改的是条目所在父目录，精确登记（不依赖祖先整树失效）
                        _notify_touched({
                            p1_by_fid[cf].task.src_pid for cf, _ in done_pairs
                            if cf in p1_by_fid and p1_by_fid[cf].task.src_pid
                        })

                    try:
                        self.api.batch_rename(pairs, old_names=olds, on_chunk_done=_on_p1_chunk)
                    except (BudgetExceededError, TidyCancelledError):
                        raise
                    except Exception as exc:
                        errs += 1
                        rem_p1 = [st for st in p1_todo if st.task.fid not in fid_pre_ok]
                        emit(f"   [警告] P1 批量改名异常（已落盘 {len(p1_todo) - len(rem_p1)} 项），对账剩余 {len(rem_p1)} 项: {exc}")
                        if rem_p1:
                            actual = self._reconcile_rename_batch(rem_p1, "pre_name", lambda s: s.task.src_pid)
                            reconciled_pairs: list[tuple[str, str]] = []
                            for st in rem_p1:
                                if actual.get(st.task.fid) == st.pre_name:
                                    reconciled_pairs.append((st.task.fid, st.pre_name))
                                else:
                                    fid_failed.add(st.task.fid)
                            if reconciled_pairs:
                                _on_p1_chunk(reconciled_pairs)

                # ---------- P2: 按目标目录分组批量移动（逐块实时落盘 ops 日志） ----------
                _check_cancel("P2")
                total_move_groups = len(schedule.moves_by_dst)
                if total_move_groups:
                    _emit_phase("P2", 0, total_move_groups, f"批量移动 {total_move_groups} 个目标目录")
                    emit(f" [P2 批量移动] 共 {total_move_groups} 个目标目录分组...")
                _p2_idx = 0
                for rel_d, group in schedule.moves_by_dst.items():
                    _p2_idx += 1
                    _check_cancel("P2")
                    dst_cid = dst_rel_to_cid.get(rel_d, self.out_cid)
                    todo_grp = [
                        st for st in group
                        if st.task.fid not in fid_moved_to
                        and st.task.fid not in fid_failed
                        and (not st.pre_name or st.task.fid in fid_pre_ok)
                    ]
                    if not todo_grp:
                        continue
                    is_fresh_dir = (dst_cid in newly_created_cids)
                    grp_by_fid = {st.task.fid: st for st in todo_grp}
                    fids = [st.task.fid for st in todo_grp]
                    fid_to_nm = {st.task.fid: fid_cur_name.get(st.task.fid, st.move_name) for st in todo_grp}
                    known_dst_nm = existing_names.get(f"cid:{dst_cid}") if not is_fresh_dir else None

                    def _on_p2_chunk(moved_chunk: list[str], _dst_cid=dst_cid, _rel_d=rel_d, _grp=grp_by_fid) -> None:
                        for cfid in moved_chunk:
                            st = _grp.get(cfid)
                            if st is None or cfid in fid_moved_to:
                                continue
                            fid_moved_to[cfid] = _dst_cid
                            if st.task.src_pid:
                                touched_src_pids.add(st.task.src_pid)
                            done[st.task.act] += 1
                            _write_log({
                                "phase": "move",
                                "act": st.task.act,
                                "fid": cfid,
                                "sha1": st.task.sha1,
                                "size": st.task.size,
                                "old_pid": st.task.src_pid,
                                "old_name": st.task.old_name,
                                "old_rel_dir": st.task.src_rel_dir,
                                "new_pid": _dst_cid,
                                "new_name": fid_cur_name.get(cfid, st.move_name),
                                "new_rel_dir": _rel_d,
                                "unit_label": st.task.unit_label,
                                "tmdb_id": st.task.tmdb_id,
                            })
                        _fsync_log()
                        _notify_touched({_dst_cid} | {st.task.src_pid for st in _grp.values() if st.task.src_pid})
                        _emit_phase("P2", _p2_idx, max(1, total_move_groups), f"移动分组 {_p2_idx}/{total_move_groups}")

                    skip_set: set[str] = set()
                    try:
                        mres = self.api.batch_move(
                            fids,
                            dst_cid,
                            fid_to_name=fid_to_nm,
                            known_dst_names=known_dst_nm,
                            check_conflict=(not is_fresh_dir),
                            on_chunk_done=_on_p2_chunk,
                        )
                        skip_set = set(mres.get("skipped_conflicts") or [])
                        # 兜底确保返回结果中所有 moved_fids 均已记账
                        _on_p2_chunk(list(mres.get("moved_fids") or []))
                    except (BudgetExceededError, TidyCancelledError):
                        raise
                    except Exception as exc:
                        errs += 1
                        partial = getattr(exc, "partial_result", None)
                        if isinstance(partial, dict):
                            skip_set.update(partial.get("skipped_conflicts") or [])
                            _on_p2_chunk(list(partial.get("moved_fids") or []))
                        rem_p2 = [st for st in todo_grp if st.task.fid not in fid_moved_to and st.task.fid not in skip_set]
                        emit(f"   [警告] P2 移动至 {rel_d or '/'} (cid={dst_cid}) 异常，对账剩余 {len(rem_p2)} 项: {exc}")
                        if rem_p2:
                            try:
                                children = self.api.list_dir_children(dst_cid, dirs_only=False)
                                present = {str(ch["id"]) for ch in children}
                                present_fids = [st.task.fid for st in rem_p2 if st.task.fid in present]
                                if present_fids:
                                    _on_p2_chunk(present_fids)
                                for st in rem_p2:
                                    if st.task.fid not in present:
                                        fid_failed.add(st.task.fid)
                            except (BudgetExceededError, TidyCancelledError):
                                raise
                            except Exception:
                                for st in rem_p2:
                                    fid_failed.add(st.task.fid)

                    for st in todo_grp:
                        fid = st.task.fid
                        if fid in fid_moved_to or fid in fid_failed:
                            continue
                        if fid in skip_set:
                            fid_skipped_conflict.add(fid)
                            done["skipped_dup"] += 1
                        else:
                            fid_failed.add(fid)

                # ---------- P3: 后置最终改名（MR / TMP / TMP_INPLACE；逐块实时落盘 ops 日志） ----------
                _check_cancel("P3")
                p3_todo = [
                    st for st in schedule.post_renames
                    if st.task.fid not in fid_post_ok
                    and st.task.fid not in fid_failed
                    and st.task.fid not in fid_skipped_conflict
                    and (
                        (st.mode == "TMP_INPLACE" and st.task.fid in fid_pre_ok)
                        or (st.mode in ("MR", "TMP") and st.task.fid in fid_moved_to)
                    )
                ]
                if p3_todo:
                    # 逐条预检扩展名一致性，隔离单条异常防止拖累整批改名
                    p3_valid: list[ScheduledTask] = []
                    for st in p3_todo:
                        cur_n = fid_cur_name.get(st.task.fid, st.move_name)
                        ext_old = os.path.splitext(cur_n)[1].lower()
                        ext_new = os.path.splitext(st.post_name)[1].lower()
                        if ext_old and ext_new != ext_old:
                            errs += 1
                            fid_failed.add(st.task.fid)
                            emit(f"   [警告] P3 跳过扩展名不一致条目: fid={st.task.fid} '{cur_n}' -> '{st.post_name}'")
                            continue
                        p3_valid.append(st)
                    p3_todo = p3_valid

                if p3_todo:
                    _emit_phase("P3", 0, len(p3_todo), f"后置批量改名 {len(p3_todo)} 项")
                    emit(f" [P3 后置改名] 批量改名 {len(p3_todo)} 项至最终标准名...")
                    p3_by_fid = {st.task.fid: st for st in p3_todo}
                    pairs = [(st.task.fid, st.post_name) for st in p3_todo]
                    olds = {st.task.fid: fid_cur_name.get(st.task.fid, st.move_name) for st in p3_todo}

                    def _on_p3_chunk(done_pairs: list[tuple[str, str]]) -> None:
                        for cfid, cname in done_pairs:
                            st = p3_by_fid.get(cfid)
                            if st is None or cfid in fid_post_ok:
                                continue
                            fid_post_ok.add(cfid)
                            cur_pid = fid_moved_to.get(cfid, st.task.src_pid)
                            fid_cur_name[cfid] = cname
                            _write_log({
                                "phase": "rename_post",
                                "act": st.task.act,
                                "fid": cfid,
                                "sha1": st.task.sha1,
                                "size": st.task.size,
                                "old_pid": st.task.src_pid,
                                "old_name": st.task.old_name,
                                "old_rel_dir": st.task.src_rel_dir,
                                "new_pid": cur_pid,
                                "new_name": cname,
                                "new_rel_dir": st.task.dst_rel_dir,
                                "unit_label": st.task.unit_label,
                                "tmdb_id": st.task.tmdb_id,
                            })
                            if st.mode == "TMP_INPLACE":
                                done[st.task.act] += 1
                        _fsync_log()
                        _notify_touched({
                            fid_moved_to.get(cf, p3_by_fid[cf].task.src_pid) for cf, _ in done_pairs
                            if cf in p3_by_fid and fid_moved_to.get(cf, p3_by_fid[cf].task.src_pid)
                        })

                    try:
                        self.api.batch_rename(pairs, old_names=olds, on_chunk_done=_on_p3_chunk)
                    except (BudgetExceededError, TidyCancelledError):
                        raise
                    except Exception as exc:
                        errs += 1
                        rem_p3 = [st for st in p3_todo if st.task.fid not in fid_post_ok]
                        emit(f"   [警告] P3 后置改名异常（已落盘 {len(p3_todo) - len(rem_p3)} 项），对账剩余 {len(rem_p3)} 项: {exc}")
                        if rem_p3:
                            actual = self._reconcile_rename_batch(
                                rem_p3, "post_name", lambda s: fid_moved_to.get(s.task.fid, s.task.src_pid)
                            )
                            reconciled_pairs = []
                            for st in rem_p3:
                                if actual.get(st.task.fid) == st.post_name:
                                    reconciled_pairs.append((st.task.fid, st.post_name))
                                else:
                                    fid_failed.add(st.task.fid)
                            if reconciled_pairs:
                                _on_p3_chunk(reconciled_pairs)

                # ---------- 单元完整性验收、孤儿字幕回迁与离线库沉淀 ----------
                by_unit_sched: dict[int, list[ScheduledTask]] = defaultdict(list)
                for st in schedule.items:
                    if st.task.unit_idx >= 0:
                        by_unit_sched[st.task.unit_idx].append(st)

                ok_units: set[int] = set()
                for u_idx, uo in enumerate(unit_ops):
                    u_sched = by_unit_sched.get(u_idx, [])
                    v_tasks = [st for st in u_sched if st.task.is_video]
                    unit_ok = True
                    for st in v_tasks:
                        fid = st.task.fid
                        if fid in fid_failed or fid in fid_skipped_conflict:
                            unit_ok = False
                            break
                        if st.mode in ("MR", "RM", "TMP") and fid not in fid_moved_to:
                            unit_ok = False
                            break
                        if st.post_name and fid not in fid_post_ok:
                            unit_ok = False
                            break
                        if st.mode == "INPLACE" and fid not in fid_pre_ok:
                            unit_ok = False
                            break

                    if not unit_ok:
                        # 补偿回迁：将本单元同批已移出的外挂字幕还原原名并带冲突检查移回原目录，同步落日志与账本
                        orphan_subs = [
                            st for st in u_sched
                            if (not st.task.is_video) and st.task.fid in fid_moved_to and st.task.src_pid
                        ]
                        if orphan_subs:
                            # 先还原已改名的字幕回原名（若目标名未冲突）
                            ren_back_pairs = []
                            ren_back_olds = {}
                            for ost in orphan_subs:
                                cur_n = fid_cur_name.get(ost.task.fid, ost.task.old_name)
                                if cur_n != ost.task.old_name:
                                    ren_back_pairs.append((ost.task.fid, ost.task.old_name))
                                    ren_back_olds[ost.task.fid] = cur_n
                            if ren_back_pairs:
                                try:
                                    self.api.batch_rename(ren_back_pairs, old_names=ren_back_olds)
                                    for ost in orphan_subs:
                                        if ost.task.fid in ren_back_olds:
                                            fid_cur_name[ost.task.fid] = ost.task.old_name
                                            cur_pid_now = fid_moved_to.get(ost.task.fid, ost.task.src_pid)
                                            _write_log({
                                                "phase": "rename_post",
                                                "act": "compensate_rename",
                                                "fid": ost.task.fid,
                                                "sha1": ost.task.sha1,
                                                "size": ost.task.size,
                                                "old_pid": ost.task.src_pid,
                                                "old_name": ost.task.old_name,
                                                "old_rel_dir": ost.task.src_rel_dir,
                                                "new_pid": cur_pid_now,
                                                "new_name": ost.task.old_name,
                                                "new_rel_dir": ost.task.dst_rel_dir,
                                                "unit_label": uo.get("label", ""),
                                            })
                                    _fsync_log()
                                except (BudgetExceededError, TidyCancelledError):
                                    raise
                                except Exception as exc:
                                    emit(f"   [警告] 回迁字幕改回原名失败 ({uo.get('label', '')}): {exc}")

                            by_old_pid: dict[str, list[ScheduledTask]] = defaultdict(list)
                            for ost in orphan_subs:
                                by_old_pid[ost.task.src_pid].append(ost)
                            for opid, olist in by_old_pid.items():
                                ofids = [x.task.fid for x in olist]
                                fmap = {x.task.fid: fid_cur_name.get(x.task.fid, x.task.old_name) for x in olist}
                                try:
                                    cres = self.api.batch_move(ofids, opid, fid_to_name=fmap, check_conflict=True)
                                    c_moved = set(cres.get("moved_fids") or [])
                                    for ost in olist:
                                        if ost.task.fid in c_moved:
                                            fid_moved_to.pop(ost.task.fid, None)
                                            _write_log({
                                                "phase": "compensate",
                                                "act": "compensate",
                                                "fid": ost.task.fid,
                                                "sha1": ost.task.sha1,
                                                "size": ost.task.size,
                                                "old_pid": opid,
                                                "old_name": ost.task.old_name,
                                                "old_rel_dir": ost.task.src_rel_dir,
                                                "new_pid": opid,
                                                "new_name": fid_cur_name.get(ost.task.fid, ost.task.old_name),
                                                "new_rel_dir": ost.task.src_rel_dir,
                                                "unit_label": uo.get("label", ""),
                                            })
                                    _fsync_log()
                                    emit(f"   [补偿回迁] 单元 {uo.get('label', '')} 正片未全成功，已回迁 {len(c_moved)} 个字幕")
                                except (BudgetExceededError, TidyCancelledError):
                                    raise
                                except Exception as exc:
                                    emit(f"   [警告] 回迁字幕失败 ({uo.get('label', '')}): {exc}")
                        continue

                    ok_units.add(u_idx)

                    # 仅对零风险且 act=='move' 的成功正片单元执行主库回写与 4 层沉淀
                    if u_idx in resume["sunk_units"]:
                        continue
                    succeeded_videos = [
                        {
                            **dict(st.task.meta or {}),
                            "fid": st.task.fid,
                            "sha1": st.task.sha1,
                            "size": st.task.size,
                            "orig_name": st.task.old_name,
                            "final_name": fid_cur_name.get(st.task.fid, st.task.final_name),
                        }
                        for st in v_tasks
                        if st.task.act == "move"
                    ]
                    if not succeeded_videos:
                        continue

                    res_obj = uo.get("resolved")
                    if commit_wb_fn is not None and res_obj is not None:
                        try:
                            commit_wb_fn(res_obj, run_id)
                        except Exception as exc:
                            emit(f"   [警告] 延后主库回写失败 ({uo.get('label', '')}): {exc}")

                    sink_payload = {
                        "label": uo.get("label", ""),
                        "tmdb_id": uo.get("tmdb_id"),
                        "source_layer": uo.get("source_layer", ""),
                        "sink_meta": uo.get("sink_meta"),
                        "pending_writeback": (
                            res_obj.pending_writeback
                            if (res_obj is not None and hasattr(res_obj, "pending_writeback"))
                            else uo.get("pending_writeback")
                        ),
                        "succeeded_videos": succeeded_videos,
                    }
                    if sink_payload["sink_meta"] is not None:
                        sunk_records_out.append(sink_payload)
                        if sink_fn is not None:
                            try:
                                sink_fn(sink_payload, run_id)
                                _write_log({"phase": "unit_sunk", "unit_idx": u_idx, "label": uo.get("label", "")})
                            except Exception as exc:
                                emit(f"   [警告] 离线库沉淀失败 ({uo.get('label', '')}): {exc}")

                # ---------- P4: 仅对 ok 单元执行洗版淘汰/杂项/去重删除（200/批；洗版删败者前强校验胜者未失败） ----------
                _check_cancel("P4")
                p4_items: list[dict[str, Any]] = []
                for u_idx, dlist in junk_deletes_by_unit.items():
                    if u_idx in ok_units or (u_idx < len(unit_ops) and unit_ops[u_idx].get("tmdb_id") is None and not unit_video_fids.get(u_idx)):
                        for it in dlist:
                            w_fid = str(it.get("wash_winner_fid") or "")
                            if it.get("is_wash"):
                                if not w_fid:
                                    emit(f"   [洗版安全跳过] 缺少胜出文件 fid，保留原文件 fid={it['fid']}")
                                    continue
                                if w_fid in fid_failed or w_fid in fid_skipped_conflict:
                                    emit(f"   [洗版安全跳过] 胜出文件 fid={w_fid} 未成功落位，保留原文件 fid={it['fid']}")
                                    continue
                            if self.guard_fn is not None and not self.guard_fn("delete_file", str(it.get("fid") or "")):
                                self.guard_skipped += 1
                                emit(f"   [安全护栏跳过删除] fid={it.get('fid')}")
                                continue
                            p4_items.append(it)
                if p4_items:
                    wash_n = sum(1 for x in p4_items if x.get("is_wash"))
                    _emit_phase("P4", 0, len(p4_items), f"批量删除 {len(p4_items)} 项（洗版 {wash_n}）")
                    emit(f" [P4 批量删除] 串行删除 {len(p4_items)} 项（其中洗版淘汰 {wash_n} 项，每批 200）...")
                    p4_by_fid = {str(it["fid"]): it for it in p4_items}
                    p4_logged: set[str] = set()

                    def _on_p4_chunk(deleted_chunk: list[str]) -> None:
                        for dfid in deleted_chunk:
                            if dfid in p4_logged:
                                continue
                            it = p4_by_fid.get(dfid)
                            if it is None:
                                continue
                            p4_logged.add(dfid)
                            done["delete"] += 1
                            if it.get("src_pid"):
                                touched_src_pids.add(str(it["src_pid"]))
                            _write_log({
                                "phase": "delete",
                                "act": "delete",
                                "fid": dfid,
                                "old_pid": str(it.get("src_pid") or ""),
                                "sha1": it.get("sha1", ""),
                                "size": it.get("size", 0),
                                "reason": it.get("reason", ""),
                            })
                        _fsync_log()
                        _notify_touched({str(p4_by_fid[df]["src_pid"]) for df in deleted_chunk if df in p4_by_fid and p4_by_fid[df].get("src_pid")})
                        _emit_phase("P4", len(p4_logged), len(p4_items), f"已删除 {len(p4_logged)}/{len(p4_items)}")

                    try:
                        del_fids = [it["fid"] for it in p4_items]
                        self.api.batch_delete(del_fids, on_chunk_done=_on_p4_chunk)
                    except (BudgetExceededError, TidyCancelledError):
                        raise
                    except Exception as exc:
                        errs += 1
                        partial = getattr(exc, "partial_result", None)
                        if isinstance(partial, dict):
                            _on_p4_chunk(list(partial.get("deleted_fids") or []))
                        emit(f"   [警告] P4 清理杂项异常（已落盘 {len(p4_logged)}/{len(p4_items)} 项，其余保留待手动处理）: {exc}")

                # ---------- P5 + P6: 平铺实查剩余文件 + 逐项空目录二次核验后再清理 ----------
                if touched_src_pids and self.scan_dir_map:
                    emit(" [P5 空目录实查] 平铺扫描源目录剩余文件，防误删任何非空/新建/受保护目录...")
                    try:
                        rem_files, _, rem_reported = self.api.list_files_flat(self.scan_cid)
                        if rem_reported > 0 and len(rem_files) != rem_reported:
                            emit(
                                f"   [安全跳过 P6] 剩余文件数 {len(rem_files)} 与接口 count {rem_reported} 不一致，"
                                f"为防误删已跳过本轮空目录清理。"
                            )
                        else:
                            non_empty_cids: set[str] = {self.scan_cid, self.out_cid, "0"}
                            # 仅保护本轮真正用到的目标目录、新建目录及其祖先链（绝不把 known_out_dirs 里未用作目标的源目录误加入保护集）
                            non_empty_cids.update(newly_created_cids)
                            rel_to_scan_cid = {rel: cid for cid, (_, rel) in self.scan_dir_map.items()}
                            used_dst_rels = {
                                st.task.dst_rel_dir
                                for st in schedule.items
                                if st.mode not in ("SKIP", "CONFLICT")
                                and st.task.fid not in fid_failed
                                and st.task.fid not in fid_skipped_conflict
                                and st.task.dst_rel_dir
                            }
                            for dst_rel in used_dst_rels:
                                dcid = dst_rel_to_cid.get(dst_rel)
                                if dcid:
                                    non_empty_cids.add(dcid)
                                parts = dst_rel.split("/")
                                for i in range(1, len(parts) + 1):
                                    pref = "/".join(parts[:i])
                                    if pref in dst_rel_to_cid:
                                        non_empty_cids.add(dst_rel_to_cid[pref])
                                    if self.out_cid == self.scan_cid and pref in rel_to_scan_cid:
                                        non_empty_cids.add(rel_to_scan_cid[pref])

                            # 把所有剩余文件的父目录及其全部祖先标记为“非空”
                            for rf in rem_files:
                                cur_c = str(rf.get("parent_id") or "")
                                guard = 0
                                while cur_c and cur_c not in non_empty_cids and guard < 64:
                                    non_empty_cids.add(cur_c)
                                    pinfo = self.scan_dir_map.get(cur_c)
                                    cur_c = pinfo[0] if pinfo else ""
                                    guard += 1

                            # 若 out_cid 在 scan_cid 子树内，也保护 out_cid 的全部祖先
                            if self.out_cid in self.scan_dir_map:
                                cur_c = self.out_cid
                                guard = 0
                                while cur_c and guard < 64:
                                    non_empty_cids.add(cur_c)
                                    pinfo = self.scan_dir_map.get(cur_c)
                                    cur_c = pinfo[0] if pinfo else ""
                                    guard += 1

                            # 仅收集“本轮确实移出/删过文件”的源目录及其空上级
                            candidate_empty: set[str] = set()
                            for tpid in touched_src_pids:
                                cur_c = tpid
                                guard = 0
                                while cur_c and cur_c not in non_empty_cids and cur_c in self.scan_dir_map and guard < 64:
                                    candidate_empty.add(cur_c)
                                    cur_c = self.scan_dir_map[cur_c][0]
                                    guard += 1

                            # 自底向上逐层核验直接子项：绝不删除任何含子文件或含未排空子目录的目录
                            ordered_cand = sorted(
                                candidate_empty,
                                key=lambda c: self.scan_dir_map[c][1].count("/"),
                                reverse=True,
                            )
                            confirmed_empty: set[str] = set()
                            for cid in ordered_cand:
                                try:
                                    children = self.api.list_dir_children(cid, dirs_only=False)
                                except (BudgetExceededError, TidyCancelledError):
                                    raise
                                except Exception:
                                    continue
                                # 若目录内仅剩已被确认全空的子目录，或彻底为 0 项，才判定真正为空
                                if all(ch["is_dir"] and str(ch["id"]) in confirmed_empty for ch in children):
                                    confirmed_empty.add(cid)

                            top_empty_cids = [
                                cid for cid in confirmed_empty
                                if self.scan_dir_map[cid][0] not in confirmed_empty
                                and (self.guard_fn is None or self.guard_fn("rmdir", cid))
                            ]

                            if top_empty_cids:
                                emit(f" [P6 清理空源目录] 删除经二次核验彻底为空的顶层源目录 {len(top_empty_cids)} 个（含子树 {len(confirmed_empty)} 个）...")
                                # 先记 rmdir intent 日志再删，确保中途达预算/异常时回滚仍知晓可能已删目录
                                for cid in sorted(confirmed_empty):
                                    _write_log({
                                        "phase": "rmdir",
                                        "act": "rmdir",
                                        "cid": cid,
                                        "rel_dir": self.scan_dir_map[cid][1],
                                        "is_top": cid in top_empty_cids,
                                    })
                                _fsync_log()
                                _emit_phase("P6", 0, len(top_empty_cids), f"清理空源目录 {len(top_empty_cids)} 个")
                                dres = self.api.batch_delete(top_empty_cids)
                                empty_rm = int(dres.get("deleted", 0))
                                _notify_touched({self.scan_dir_map[c][0] for c in top_empty_cids if c in self.scan_dir_map} | set(top_empty_cids))
                    except (BudgetExceededError, TidyCancelledError):
                        raise
                    except Exception as exc:
                        errs += 1
                        emit(f"   [警告] P5/P6 清理空目录异常（已安全跳过，不影响已整理文件）: {exc}")

            except BudgetExceededError as exc:
                budget_stopped = True
                emit(f" [预算暂停] {exc}")
                emit(f"   续跑命令: --apply-plan <计划文件> --resume {ops_log_path}")

        # 输出 result_115_<run_id>.json（支持两阶段 --sink-result 离线沉淀）
        if sunk_records_out:
            with open(result_path, "w", encoding="utf-8") as fp:
                json.dump(
                    {
                        "run_id": run_id,
                        "created_at": _now_iso(),
                        "user_id": self.api.user_id,
                        "scan_cid": self.scan_cid,
                        "out_cid": self.out_cid,
                        "budget_stopped": budget_stopped,
                        "units": sunk_records_out,
                    },
                    fp,
                    ensure_ascii=False,
                    indent=2,
                )

        self.skipped_changed = skipped_changed
        _notify_touched({self.scan_cid, self.out_cid} | touched_src_pids | set(dst_rel_to_cid.values()))
        if skipped_changed:
            emit(f" [115 计划核验] 因云端已变动跳过 {skipped_changed} 项")
        emit(f" [115 API 统计] {self.api.gate.summary_line()}")
        return done, errs, empty_rm, ops_log_path


def apply_saved_115_plan(
    plan_path: str,
    api_client: Any,
    *,
    meta_store: Any = None,
    sink_fn: Optional[Callable[[dict[str, Any], str], None]] = None,
    dedupe_source: bool = False,
    verify_mode: str = "light",
    resume_ops_log: str = "",
    report_dir: Optional[str] = None,
    phase_fn: Optional[Callable[[str, int, int, str], None]] = None,
    cancel_fn: Optional[Callable[[], bool]] = None,
    guard_fn: Optional[Callable[[str, str], bool]] = None,
    on_cloud_change: Optional[Callable[[set[str]], None]] = None,
    emit: Callable[[str], None] = print,
    run_id_override: str = "",
) -> dict[str, Any]:
    """加载 plan_115_<run_id>.json 并交由 P115Executor 严格核验执行。"""
    with open(plan_path, "r", encoding="utf-8") as fp:
        plan = json.load(fp)
    p115_meta = plan.get("p115") or {}
    plan_uid = str(p115_meta.get("user_id") or "").strip()
    cur_uid = str(getattr(api_client, "user_id", "") or "").strip()
    if plan_uid and cur_uid and plan_uid != cur_uid:
        raise RuntimeError(
            f"115 计划账号不匹配：计划文件属于 user_id={plan_uid}，当前登录账号为 user_id={cur_uid}，已拒绝执行。"
        )
    scan_cid = str(p115_meta.get("scan_cid") or "").strip()
    if not scan_cid or scan_cid == "0":
        raise RuntimeError("115 计划缺少合法的 scan_cid（禁止对根目录 0 执行）")
    out_cid = str(p115_meta.get("out_cid") or scan_cid).strip()
    scan_cloud = str(p115_meta.get("scan_path") or "")
    out_cloud = str(p115_meta.get("out_path") or scan_cloud)
    existing_out_dirs = dict(p115_meta.get("out_dirs_map") or {})
    scan_dir_map = {k: tuple(v) for k, v in (p115_meta.get("scan_dir_map") or {}).items()}

    run_id = str(run_id_override or "").strip() or datetime.now().strftime("%Y%m%d_%H%M%S")
    eff_rdir = report_dir or os.path.dirname(os.path.abspath(plan_path))

    def _commit_raw_wb(wb_payload: Any, rid: str) -> bool:
        if meta_store is not None and meta_store.writeback and isinstance(wb_payload, dict):
            return meta_store.upsert_live_record(**wb_payload, run_id=rid) is not None
        return False

    units = []
    for uo in (plan.get("units") or []):
        units.append({
            **uo,
            "resolved": uo.get("pending_writeback"),
        })

    executor = P115Executor(
        api_client,
        scan_cid=scan_cid,
        out_cid=out_cid,
        scan_cloud_path=scan_cloud,
        out_cloud_path=out_cloud,
        dedupe_source=dedupe_source,
        verify_mode=verify_mode,
        resume_ops_log=resume_ops_log,
        existing_out_dirs=existing_out_dirs,
        scan_dir_map=scan_dir_map,
        phase_fn=phase_fn,
        cancel_fn=cancel_fn,
        guard_fn=guard_fn,
        on_cloud_change=on_cloud_change,
    )
    done, errs, empty_rm, ops_log = executor(
        unit_ops=units,
        scan_root=plan.get("scan_root", ""),
        dest_root=plan.get("dest_root", ""),
        run_id=run_id,
        commit_wb_fn=_commit_raw_wb,
        sink_fn=sink_fn,
        emit=emit,
        report_dir=eff_rdir,
        verify_live_before_apply=True,
    )
    emit("=" * 90)
    emit(f" 115 按计划执行完成 ({os.path.basename(plan_path)})")
    emit(
        f"   移动 {done['move']} | 待复核 {done['review']} | 未匹配 {done['park']} | "
        f"跳过冲突 {done['skipped_dup']} | 跳过变动 {executor.skipped_changed} | "
        f"清理杂项 {done['delete']} | 清理空目录 {empty_rm} | 失败 {errs}"
    )
    emit(f"   回滚日志: {ops_log}")
    emit("=" * 90)
    return {
        "done": dict(done),
        "errors": errs,
        "empty_rm": empty_rm,
        "skipped_changed": executor.skipped_changed,
        "guard_skipped": executor.guard_skipped,
        "touched_cids": sorted(executor.touched_dirs_all),
        "ops_log": ops_log,
        "run_id": run_id,
    }
