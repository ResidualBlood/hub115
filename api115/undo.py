# -*- coding: utf-8 -*-
"""
115 操作逆向无损回滚（api115/undo.py；读取 ops_115_<run_id>.jsonl 操作日志，api_client 需为 P115ApiClient 兼容对象）。

回滚流程：
  1. 读取 ops_115_<run_id>.jsonl，按 fid 折叠出净迁移效果：(current_pid, current_name) -> (orig_pid, orig_name, orig_rel_dir)；
  2. 按 current_pid 分组调用 OpenAPI list_dir_children 核验每个 fid 仍在位且名称/SHA-1 一致（不一致则跳过保护）；
  3. 对原父目录已在 P6 中被删的条目，按 orig_rel_dir 在 scan_cid 下自动重建原目录；
  4. 复用同一个 compile_collision_free_schedule 无碰撞调度器执行逆向改名与移动（带冲突检查 skip）；
  5. 对本轮新建且回滚后确认变空的输出目录，由深到浅逐层验证为空后批量清理（200/批）。
"""

from __future__ import annotations

import json
import os
from collections import defaultdict
from typing import Any, Callable

from .planner import FileMoveTask, compile_collision_free_schedule


def undo_115_ops_log(
    ops_jsonl_path: str,
    api_client: Any,
    *,
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    if not os.path.isfile(ops_jsonl_path):
        raise FileNotFoundError(f"115 回滚日志不存在: {ops_jsonl_path}")

    meta: dict[str, Any] = {}
    created_dirs: list[tuple[str, str]] = []       # (rel_path, cid)
    deleted_dirs: set[str] = set()                 # rmdir cids
    deleted_files = 0

    # 按 fid 折叠净变更：记录首次出现的原始状态与最后一次出现的最终状态
    fid_orig: dict[str, dict[str, Any]] = {}
    fid_curr: dict[str, dict[str, Any]] = {}

    with open(ops_jsonl_path, "r", encoding="utf-8") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            phase = rec.get("phase")
            if phase == "meta":
                meta.update(rec)
            elif phase == "mkdir" and rec.get("cid") and not rec.get("preexisting"):
                created_dirs.append((str(rec.get("rel_path") or ""), str(rec["cid"])))
            elif phase == "rmdir" and rec.get("cid"):
                deleted_dirs.add(str(rec["cid"]))
            elif phase == "delete":
                deleted_files += 1
            elif phase in ("rename_pre", "move", "rename_post", "compensate") and rec.get("fid"):
                fid = str(rec["fid"])
                if fid not in fid_orig:
                    fid_orig[fid] = {
                        "pid": str(rec.get("old_pid") or ""),
                        "name": str(rec.get("old_name") or ""),
                        "rel_dir": str(rec.get("old_rel_dir") or "").strip("/"),
                        "sha1": str(rec.get("sha1") or "").strip().upper(),
                        "size": int(rec.get("size") or 0),
                    }
                fid_curr[fid] = {
                    "pid": str(rec.get("new_pid") or ""),
                    "name": str(rec.get("new_name") or ""),
                    "rel_dir": str(rec.get("new_rel_dir") or "").strip("/"),
                }

    meta_uid = str(meta.get("user_id") or "").strip()
    cur_uid = str(getattr(api_client, "user_id", "") or "").strip()
    if meta_uid and cur_uid and meta_uid != cur_uid:
        raise RuntimeError(
            f"115 回滚账号不匹配：操作日志属于 user_id={meta_uid}，当前登录账号为 user_id={cur_uid}，已拒绝执行。"
        )

    scan_cid = str(meta.get("scan_cid") or "0")
    stats: dict[str, Any] = {
        "restored": 0,
        "restored_fids": [],
        "skipped": 0,
        "failed": 0,
        "dirs_removed": 0,
        "deleted_unrecoverable": deleted_files,
        "touched_cids": [],
    }
    restored_fids: list[str] = []
    touched_cids: set[str] = {scan_cid} if scan_cid and scan_cid != "0" else set()
    out_cid_meta = str(meta.get("out_cid") or "").strip()
    if out_cid_meta and out_cid_meta != "0":
        touched_cids.add(out_cid_meta)

    if not fid_orig:
        log("[115 回滚] 日志中无文件移动/改名记录，无需恢复。")
        stats["restored_fids"] = restored_fids
        stats["touched_cids"] = sorted(touched_cids)
        return stats

    # 1. 按当前目录分组核验云端现状
    by_curr_pid: dict[str, list[str]] = defaultdict(list)
    for fid, cur in fid_curr.items():
        if cur["pid"]:
            by_curr_pid[cur["pid"]].append(fid)

    live_by_fid: dict[str, dict[str, Any]] = {}
    existing_names_by_dir: dict[str, set[str]] = defaultdict(set)
    for cpid in by_curr_pid:
        try:
            children = api_client.list_dir_children(cpid, dirs_only=False)
            for ch in children:
                existing_names_by_dir[f"cid:{cpid}"].add(str(ch["name"]).lower())
                live_by_fid[str(ch["id"])] = ch
        except Exception as exc:
            log(f"  [警告] 列举目录 cid={cpid} 失败，该目录下文件将跳过: {exc}")

    # 2. 核验目标原父目录仍存在（若已被 P6 连带删除或手动删除，自动按 orig_rel_dir 在 scan_cid 下重建）
    rebuilt_rel_cid: dict[str, str] = {"": scan_cid}
    verified_dst_alive: dict[str, bool] = {}

    def _ensure_dst_dir_alive(orig_pid: str, rel_d: str) -> str:
        if orig_pid and orig_pid not in deleted_dirs:
            if orig_pid not in verified_dst_alive:
                if f"cid:{orig_pid}" in existing_names_by_dir:
                    verified_dst_alive[orig_pid] = True
                else:
                    try:
                        children = api_client.list_dir_children(orig_pid, dirs_only=False)
                        for ch in children:
                            existing_names_by_dir[f"cid:{orig_pid}"].add(str(ch["name"]).lower())
                        verified_dst_alive[orig_pid] = True
                    except Exception:
                        verified_dst_alive[orig_pid] = False
            if verified_dst_alive[orig_pid]:
                return orig_pid
        if rel_d not in rebuilt_rel_cid:
            rebuilt_rel_cid[rel_d] = api_client.ensure_dir(rel_d, pid=scan_cid)
        return rebuilt_rel_cid[rel_d]

    undo_tasks: list[FileMoveTask] = []
    for fid, orig in fid_orig.items():
        cur = fid_curr[fid]
        # 若已被补偿回迁到原位且名字相同，无需操作
        if cur["pid"] == orig["pid"] and cur["name"] == orig["name"]:
            continue
        lv = live_by_fid.get(fid)
        if lv is None:
            log(f"  [跳过-云端已不在原位] fid={fid} {cur['name']}")
            stats["skipped"] += 1
            continue
        if str(lv["name"]) != cur["name"]:
            log(f"  [跳过-文件名已变化] fid={fid} 期望 {cur['name']} 实际 {lv['name']}")
            stats["skipped"] += 1
            continue
        if len(orig["sha1"]) == 40 and len(lv.get("sha1") or "") == 40 and lv["sha1"] != orig["sha1"]:
            log(f"  [跳过-SHA1不符] fid={fid} {cur['name']}")
            stats["skipped"] += 1
            continue

        target_pid = _ensure_dst_dir_alive(orig["pid"], orig["rel_dir"])
        if cur["pid"]:
            touched_cids.add(cur["pid"])
        if target_pid:
            touched_cids.add(target_pid)

        undo_tasks.append(FileMoveTask(
            fid=fid,
            src_pid=cur["pid"],
            src_dir_key=f"cid:{cur['pid']}",
            src_rel_dir=cur["rel_dir"],
            dst_dir_key=f"cid:{target_pid}",
            dst_rel_dir=target_pid,  # 借用 dst_rel_dir 直接存目标 cid 便于分组
            old_name=cur["name"],
            final_name=orig["name"],
            act="undo",
            size=orig["size"],
            sha1=orig["sha1"],
        ))

    if not undo_tasks:
        log("[115 回滚] 所有记录均跳过或无需恢复。")
        stats["restored_fids"] = restored_fids
        stats["touched_cids"] = sorted(touched_cids)
        return stats

    # 3. 复用无碰撞调度器执行逆向 P1 -> P2 -> P3（自动拦截原目录同名冲突）
    sched = compile_collision_free_schedule(undo_tasks, existing_names_by_dir=existing_names_by_dir)
    for cst in sched.conflicts:
        log(f"  [跳过-原目录已被同名文件占用] fid={cst.task.fid} {cst.task.final_name}")
        stats["skipped"] += 1
    cur_names = {st.task.fid: st.task.old_name for st in sched.items}
    pre_ok: set[str] = set()
    moved_ok: set[str] = set()

    if sched.pre_renames:
        pairs = [(st.task.fid, st.pre_name) for st in sched.pre_renames]
        olds = {st.task.fid: st.task.old_name for st in sched.pre_renames}
        try:
            api_client.batch_rename(pairs, old_names=olds)
            for st in sched.pre_renames:
                pre_ok.add(st.task.fid)
                cur_names[st.task.fid] = st.pre_name
                if st.mode == "INPLACE":
                    stats["restored"] += 1
                    restored_fids.append(st.task.fid)
        except Exception as exc:
            log(f"  [回滚失败-P1改名] {exc}")
            stats["failed"] += len(sched.pre_renames)

    for dst_cid, grp in sched.moves_by_dst.items():
        todo = [st for st in grp if (not st.pre_name or st.task.fid in pre_ok)]
        if not todo:
            continue
        fids = [st.task.fid for st in todo]
        fmap = {st.task.fid: cur_names.get(st.task.fid, st.move_name) for st in todo}
        try:
            mres = api_client.batch_move(
                fids,
                dst_cid,
                fid_to_name=fmap,
                known_dst_names=existing_names_by_dir.get(f"cid:{dst_cid}"),
                check_conflict=True,
            )
            for fid in (mres.get("moved_fids") or []):
                moved_ok.add(fid)
            for fid in (mres.get("skipped_conflicts") or []):
                log(f"  [跳过-原目录已被同名文件占用] fid={fid}")
                stats["skipped"] += 1
        except Exception as exc:
            log(f"  [回滚失败-P2移动至 cid={dst_cid}] {exc}")
            stats["failed"] += len(todo)

    p3_todo = [
        st for st in sched.post_renames
        if (st.mode == "TMP_INPLACE" and st.task.fid in pre_ok)
        or (st.mode in ("MR", "TMP") and st.task.fid in moved_ok)
    ]
    if p3_todo:
        pairs = [(st.task.fid, st.post_name) for st in p3_todo]
        olds = {st.task.fid: cur_names.get(st.task.fid, st.move_name) for st in p3_todo}
        try:
            api_client.batch_rename(pairs, old_names=olds)
            for st in p3_todo:
                cur_names[st.task.fid] = st.post_name
        except Exception as exc:
            log(f"  [回滚失败-P3改名] {exc}")
            stats["failed"] += len(p3_todo)

    for st in sched.items:
        if st.mode in ("MR", "RM", "TMP") and st.task.fid in moved_ok:
            if not st.post_name or cur_names.get(st.task.fid) == st.post_name:
                stats["restored"] += 1
                restored_fids.append(st.task.fid)
        elif st.mode == "TMP_INPLACE" and cur_names.get(st.task.fid) == st.post_name:
            stats["restored"] += 1
            restored_fids.append(st.task.fid)

    # 4. 清理本轮新建且回滚后确实为空的输出目录（按深度由深到浅逐层核验并删除，保证父目录随子目录清空一并回收）
    if created_dirs:
        by_depth: dict[int, list[tuple[str, str]]] = defaultdict(list)
        seen_cids: set[str] = set()
        for rel_p, cid in created_dirs:
            norm_p = str(rel_p or "").strip("/")
            if cid and cid not in seen_cids:
                seen_cids.add(cid)
                by_depth[norm_p.count("/")].append((norm_p, cid))
        for depth in sorted(by_depth.keys(), reverse=True):
            empty_cids: list[str] = []
            for _, cid in sorted(by_depth[depth], key=lambda x: x[0]):
                try:
                    ch = api_client.list_dir_children(cid, dirs_only=False)
                    if not ch:
                        empty_cids.append(cid)
                except Exception:
                    pass
            if empty_cids:
                try:
                    dres = api_client.batch_delete(empty_cids)
                    stats["dirs_removed"] += int(dres.get("deleted", 0))
                    touched_cids.update(empty_cids)
                except Exception as exc:
                    log(f"  [警告] 清理回滚后第 {depth + 1} 层空目录失败: {exc}")

    stats["restored_fids"] = restored_fids
    stats["touched_cids"] = sorted(touched_cids)
    log("=" * 90)
    log(
        f" 115 回滚完成 ({os.path.basename(ops_jsonl_path)}): "
        f"恢复 {stats['restored']} | 跳过 {stats['skipped']} | 失败 {stats['failed']} | "
        f"清理新建空目录 {stats['dirs_removed']} | 已删杂项不可恢复 {stats['deleted_unrecoverable']}"
    )
    log(f" {api_client.gate.summary_line()}")
    log("=" * 90)
    return stats
