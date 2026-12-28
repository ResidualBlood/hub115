# -*- coding: utf-8 -*-
"""
hub115 同步计划执行器（按物理依赖顺序落地磁盘、单事务提交 Phase A 元数据、剪枝空目录并收集 Emby 变更）。

严格执行顺序：
  1. DELETE      （先释放旧槽位；失败时登记 failed_vacate_keys 阻断所有依赖该槽位的后续写入/移动）
  2. MOVE_DIR    （由浅入深整目录 rename）
  3. MOVE        （拓扑顺序 + 循环互换两阶段暂存 rename；失败绝不释放源键防链式静默覆盖）
  4. REWRITE / CREATE（写前比对，内容字节完全相同则零写入保 mtime）
  5. 单事务提交 Phase A（master_dirs + master_files 删除/置空/upsert 统一原子提交，绝无跨批 UNIQUE 冲突）
  6. SUB_FETCH   （逐个经 api115.read_small_file 拉取字幕，单文件失败隔离；每 50 条及 finally 落库）
  7. 逐级空目录剪枝（永不删非空目录、永不删 mapping 根目录）
"""

from __future__ import annotations

import errno
import json
import multiprocessing
import os
import sqlite3
import stat as stat_mod
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from api115 import BatchFatalError, BudgetExceededError, P115ApiClient

from ..core.config import HubConfig
from ..core.db import (
    apply_dir_changes,
    apply_file_changes,
    load_mapping_dirs,
    touch_last_seen_files,
    utc_now_iso,
)
from ..core.fsutil import (
    FilePerms,
    atomic_write_bytes,
    delete_file_safe,
    ensure_dir,
    fast_rewrite_bytes,
    prune_empty_dirs,
    read_bytes_safe,
    resolve_file_perms,
    safe_rename,
    stat_safe,
    win_long_path,
    write_dir_batch_posix,
)
from ..core.naming import local_key
from .emby import collapse_emby_updates, map_rel_dir_to_emby, nearest_existing_rel_dir
from .planner import Op, OpKind, SyncPlan
from .remote import RemoteFile
from .subtitles import download_verified, fetch_subtitle

LogFn = Callable[[str], None]


@dataclass
class ExecResult:
    mapping_name: str
    dry_run: bool
    stats: Counter = field(default_factory=Counter)
    emby_updates: list[tuple[str, str]] = field(default_factory=list)
    # 精确 Emby 队列项：(local_rel, kind, is_file) —— 新增/删除 STRM 走文件级，字幕/改写走目录级
    emby_items: list[tuple[str, str, bool]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    tripped: list[str] = field(default_factory=list)
    pruned_dirs: int = 0
    deferred_prune_dirs: list[str] = field(default_factory=list)
    pending_sub_ops: list[Op] = field(default_factory=list)
    pending_meta_ops: list[Op] = field(default_factory=list)
    pending_sub_replace_deletes: dict[str, Op] = field(default_factory=dict)
    failed_vacate_keys: set[str] = field(default_factory=set)
    failed_move_dir_dsts: list[str] = field(default_factory=list)
    newly_created_dirs: set[str] = field(default_factory=set)


def _fork_write_shard(
    args: tuple[
        str,
        list[tuple[str, list[tuple[int, str, bytes, bool, Optional[tuple[int, int, int, int, int]]]]]],
        Optional[int],
        Optional[int],
        Optional[int],
        Optional[int],
        bool,
        bool,
    ],
) -> list[tuple[int, int, int, Optional[str]]]:
    root_s, groups, uid, gid, fmode, dmode, preserve_mtime, drop_privs = args
    return write_dir_batch_posix(
        root_s,
        groups,
        uid=uid,
        gid=gid,
        file_mode=fmode,
        dir_mode=dmode,
        preserve_mtime=preserve_mtime,
        drop_privs=drop_privs,
    )


def _split_dir_groups(
    groups: list[tuple[str, list[Any]]],
    n_shards: int,
) -> list[list[tuple[str, list[Any]]]]:
    """按文件数均衡切分目录组（保持同一目录完整落入同一分片，杜绝跨进程目录 inode 锁争用）。"""
    k = max(1, min(int(n_shards), len(groups)))
    if k <= 1:
        return [groups] if groups else []
    ordered = sorted(groups, key=lambda g: len(g[1]), reverse=True)
    buckets: list[list[tuple[str, list[Any]]]] = [[] for _ in range(k)]
    loads = [0] * k
    for g in ordered:
        best = min(range(k), key=loads.__getitem__)
        buckets[best].append(g)
        loads[best] += len(g[1])
    return [b for b in buckets if b]


def _is_pure_inplace_meta_match(op: Op, mapping_id: int) -> bool:
    """判断本条写入是否属于纯原地覆写（fid 已入库且路径/pickcode/sha1/size/name/rel_path/mtime 全未变）。"""
    prev = op.prev_row
    rf = op.remote_file
    if prev is None or rf is None or not op.dst_rel:
        return False
    return (
        prev.fid == rf.fid
        and prev.mapping_id == mapping_id
        and prev.parent_cid == rf.pid
        and prev.pickcode == rf.pickcode
        and prev.sha1 == rf.sha1
        and prev.size == rf.size
        and prev.name == rf.name
        and prev.ext == rf.ext
        and prev.rel_path == rf.rel_path
        and prev.mtime == rf.mtime
        and prev.file_type == rf.kind
        and prev.local_rel == op.dst_rel
        and prev.local_key == local_key(op.dst_rel)
    )


def _rel_to_path(root: Path, rel_path: str) -> Path:
    parts = [p for p in str(rel_path or "").replace("\\", "/").strip("/").split("/") if p]
    return root.joinpath(*parts) if parts else root


def _parent_rel(rel_path: str) -> str:
    s = str(rel_path or "").replace("\\", "/").strip("/")
    return s.rsplit("/", 1)[0] if "/" in s else ""


def _settle_tombstones(
    conn: sqlite3.Connection, mapping_id: int, root: Path, ops: list[Op], written: set[str], upserts: list[dict[str, Any]], deletes: list[str]
) -> list[str]:
    """按磁盘结果增减 deletes 中的 __relocated__ 墓碑：路径已写入新内容、原文件确已不在，或新行接管了路径和保护才清；读不到的按仍存在处理。"""
    planned = {op.dst_rel: op.kind for op in ops if op.kind in (OpKind.MOVE, OpKind.CREATE, OpKind.REWRITE, OpKind.SUB_FETCH)}
    rows, out = {u["local_rel"]: u for u in upserts}, set(deletes)
    for fid, rel, size, mtime_ns, state in conn.execute(
        "SELECT fid, local_rel, local_size, local_mtime_ns, state FROM master_files WHERE fid > ? AND fid < ?",
        (f"__relocated__:{mapping_id}:", f"__relocated__:{mapping_id};"),
    ).fetchall():
        u = rows.get(rel)  # 逐字比较：local_key 忽略大小写，可能是另一个文件
        same = u and (u["local_size"], u["local_mtime_ns"]) == (size, mtime_ns) and (
            u["state"] in ("synced", "conflict") or u["state"] == state == "legacy"  # 其余状态接不住保护，也会丢掉重试
        )
        if rel in written or same:
            out.add(fid)
        elif fid in out or fid.split(":", 2)[2] in out:
            try:
                st = os.lstat(win_long_path(_rel_to_path(root, rel)))
                if state == "synced" and (st.st_size, st.st_mtime_ns) == (size, mtime_ns):
                    out.discard(fid)
            except FileNotFoundError:
                if planned.get(rel) != OpKind.SUB_FETCH:  # 字幕还没下载，维持原判
                    (out.discard if rel in planned else out.add)(fid)  # 计划写入却没写成的留到下一轮
            except OSError:
                out.discard(fid)
    return list(out)


def _build_upsert_dict(
    rf: RemoteFile,
    *,
    mapping_id: int,
    run_id: int,
    first_seen_run: int,
    local_rel: Optional[str],
    local_size: Optional[int],
    local_mtime_ns: Optional[int],
    state: str,
    state_detail: Optional[str],
    attempts: int,
    now: str,
) -> dict[str, Any]:
    return {
        "fid": rf.fid,
        "mapping_id": mapping_id,
        "parent_cid": rf.pid,
        "pickcode": rf.pickcode,
        "sha1": rf.sha1,
        "size": rf.size,
        "name": rf.name,
        "ext": rf.ext,
        "rel_path": rf.rel_path,
        "mtime": rf.mtime,
        "file_type": rf.kind,
        "local_rel": local_rel,
        "local_key": local_key(local_rel) if local_rel else None,
        "local_size": local_size,
        "local_mtime_ns": local_mtime_ns,
        "state": state,
        "state_detail": state_detail,
        "attempts": attempts,
        "first_seen_run": first_seen_run,
        "last_seen_run": run_id,
        "updated_at": now,
    }


def _move_companion_mediainfo(src_strm: Path, dst_strm: Path, *, perms: Optional[FilePerms] = None) -> None:
    """视频 .strm 改名或移动后，若存在伴生 <stem>-mediainfo.json 且目标无冲突，则同步改名迁移避免 Emby 重扫。"""
    if src_strm.suffix.lower() != ".strm" or dst_strm.suffix.lower() != ".strm":
        return
    src_mi = src_strm.with_name(src_strm.stem + "-mediainfo.json")
    dst_mi = dst_strm.with_name(dst_strm.stem + "-mediainfo.json")
    if src_mi == dst_mi or not src_mi.is_file() or dst_mi.exists():
        return
    try:
        safe_rename(src_mi, dst_mi, tag="mi", replace_existing=False, perms=perms)
    except OSError:
        pass


def _execute_moves_safely(
    move_ops: list[Op],
    local_root: Path,
    *,
    failed_fids: set[str],
    failed_vacate_keys: set[str],
    errors: list[str],
    prune_dirs: list[Path],
    emby_raw: list[tuple[str, str]],
    emby_items: Optional[list[tuple[str, str, bool]]] = None,
    perms: Optional[FilePerms] = None,
) -> dict[str, Op]:
    """
    执行文件级 MOVE 操作：
      - 先按拓扑顺序直接 1 次 rename（目标不被其他待移文件源占用）；
      - 若任一前置槽位释放失败（failed_vacate_keys），直接阻断依赖该目标的移动并连带标记自身源键未释放；
      - 存在循环互换（如 A <-> B）时，先将环内所有文件暂存至临时名，再统一落位至最终目标。
    """
    succeeded: dict[str, Op] = {}
    remaining: list[Op] = [op for op in move_ops if op.fid and op.src_rel and op.dst_rel]

    # 阶段 1：拓扑直接移动（处理单文件与非循环链）
    while remaining:
        src_keys = {local_key(op.src_rel) for op in remaining if op.src_rel}
        progressed = False
        next_rem: list[Op] = []
        for op in remaining:
            assert op.fid and op.src_rel and op.dst_rel
            sk = local_key(op.src_rel)
            dk = local_key(op.dst_rel)
            # 若目标槽位被前置失败操作阻塞，立即阻断并保留自身源键为未释放
            if dk != sk and dk in failed_vacate_keys:
                failed_fids.add(op.fid)
                failed_vacate_keys.add(sk)
                errors.append(f"MOVE 阻断（目标槽位未释放）{op.src_rel} -> {op.dst_rel}")
                progressed = True
                continue
            # 目标未占用其他待移源，或为仅大小写自改名（sk == dk）
            if dk not in src_keys or dk == sk:
                src_p = _rel_to_path(local_root, op.src_rel)
                dst_p = _rel_to_path(local_root, op.dst_rel)
                try:
                    safe_rename(src_p, dst_p, tag=op.fid, replace_existing=op.replace_existing, perms=perms)
                    if op.file_type == "video":
                        _move_companion_mediainfo(src_p, dst_p, perms=perms)
                    succeeded[op.fid] = op
                    prune_dirs.append(src_p.parent)
                    emby_raw.append((_parent_rel(op.src_rel), "Deleted"))
                    emby_raw.append((_parent_rel(op.dst_rel), "Created"))
                    if emby_items is not None:
                        if op.file_type == "video":
                            emby_items.append((op.src_rel, "Deleted", True))
                            emby_items.append((op.dst_rel, "Created", True))
                        else:
                            emby_items.append((_parent_rel(op.src_rel), "Modified", False))
                            emby_items.append((_parent_rel(op.dst_rel), "Modified", False))
                    src_keys.discard(sk)
                except OSError as exc:
                    # 失败绝不 discard(sk)，加入 failed_vacate_keys 阻断链式覆盖
                    failed_fids.add(op.fid)
                    failed_vacate_keys.add(sk)
                    errors.append(f"MOVE 失败 {op.src_rel} -> {op.dst_rel}: {exc}")
                progressed = True
            else:
                next_rem.append(op)
        remaining = next_rem
        if not progressed:
            break

    # 阶段 2：循环互换两阶段暂存
    if remaining:
        staged: list[tuple[Op, Path]] = []
        pid = os.getpid()
        for idx, op in enumerate(remaining):
            assert op.fid and op.src_rel and op.dst_rel
            sk = local_key(op.src_rel)
            dk = local_key(op.dst_rel)
            if dk != sk and dk in failed_vacate_keys:
                failed_fids.add(op.fid)
                failed_vacate_keys.add(sk)
                errors.append(f"MOVE(环阻断) {op.src_rel} -> {op.dst_rel}")
                continue
            src_p = _rel_to_path(local_root, op.src_rel)
            tmp_p = src_p.parent / f".hub115-mv-{op.fid[-8:]}-{pid}-{idx}.tmp"
            try:
                safe_rename(src_p, tmp_p, tag=op.fid, replace_existing=True)
                staged.append((op, tmp_p))
            except OSError as exc:
                failed_fids.add(op.fid)
                failed_vacate_keys.add(sk)
                errors.append(f"MOVE(暂存) 失败 {op.src_rel}: {exc}")

        for op, tmp_p in staged:
            assert op.fid and op.src_rel and op.dst_rel
            sk = local_key(op.src_rel)
            dk = local_key(op.dst_rel)
            if dk != sk and dk in failed_vacate_keys:
                failed_fids.add(op.fid)
                failed_vacate_keys.add(sk)
                errors.append(f"MOVE(落位阻断，已尝试回退) {op.src_rel} -> {op.dst_rel}")
                try:
                    safe_rename(tmp_p, _rel_to_path(local_root, op.src_rel), tag=op.fid, replace_existing=False)
                except OSError:
                    pass
                continue
            dst_p = _rel_to_path(local_root, op.dst_rel)
            try:
                safe_rename(tmp_p, dst_p, tag=op.fid, replace_existing=op.replace_existing, perms=perms)
                if op.file_type == "video":
                    _move_companion_mediainfo(_rel_to_path(local_root, op.src_rel), dst_p, perms=perms)
                succeeded[op.fid] = op
                prune_dirs.append(_rel_to_path(local_root, op.src_rel).parent)
                emby_raw.append((_parent_rel(op.src_rel), "Deleted"))
                emby_raw.append((_parent_rel(op.dst_rel), "Created"))
                if emby_items is not None:
                    if op.file_type == "video":
                        emby_items.append((op.src_rel, "Deleted", True))
                        emby_items.append((op.dst_rel, "Created", True))
                    else:
                        emby_items.append((_parent_rel(op.src_rel), "Modified", False))
                        emby_items.append((_parent_rel(op.dst_rel), "Modified", False))
            except OSError as exc:
                failed_fids.add(op.fid)
                failed_vacate_keys.add(sk)
                errors.append(f"MOVE(落位) 失败 {op.src_rel} -> {op.dst_rel}: {exc}")
                try:
                    safe_rename(tmp_p, _rel_to_path(local_root, op.src_rel), tag=op.fid, replace_existing=False)
                except OSError:
                    pass

    return succeeded


def _prune_empty_dirs_bounded(start_dirs: list[Path], stop_root: Path, limit: Optional[int]) -> int:
    if limit is None:
        return prune_empty_dirs(start_dirs, stop_root)
    if limit <= 0 or not start_dirs:
        return 0
    prefix = os.path.normcase(os.path.abspath(str(stop_root))).rstrip(os.sep) + os.sep
    all_dirs: dict[str, Path] = {}
    for d in start_dirs:
        cur = d
        while cur and os.path.normcase(os.path.abspath(str(cur))).startswith(prefix):
            k = os.path.normcase(os.path.abspath(str(cur)))
            if k in all_dirs:
                break
            all_dirs[k], cur = cur, cur.parent
    removed = 0
    for cur in sorted(all_dirs.values(), key=lambda p: len(p.parts), reverse=True):
        if removed >= limit:
            break
        try:
            os.rmdir(str(cur))
            removed += 1
        except OSError:
            pass
    return removed


def execute_plan(
    plan: SyncPlan,
    *,
    mapping_id: int,
    run_id: int,
    conn: Optional[sqlite3.Connection],
    api: Optional[P115ApiClient],
    cfg: HubConfig,
    dry_run: bool,
    logger: Optional[LogFn] = None,
    defer_subtitles: bool = False,
    defer_empty_dir_prune: bool = False,
) -> ExecResult:
    """执行（或预览）单个 mapping 的 SyncPlan。dry_run=True 时保证零本地 STRM/字幕/DB 写入。"""
    mcfg = plan.mapping
    res = ExecResult(
        mapping_name=mcfg.name,
        dry_run=dry_run,
        stats=Counter(plan.stats),
        warnings=list(plan.warnings),
        tripped=list(plan.tripped),
    )

    if dry_run:
        if plan.emby_preview_rel_dirs:
            mapped: list[tuple[str, str]] = []
            emby_root_clean = ""
            sep = "/"
            for rdir, ut in plan.emby_preview_rel_dirs:
                ep, emby_root_clean, sep = map_rel_dir_to_emby(rdir, mcfg.local_root, mcfg.emby_root)
                mapped.append((ep, ut))
            res.emby_updates = collapse_emby_updates(
                mapped, emby_root_clean, sep=sep, threshold=cfg.emby.collapse_threshold
            )
        return res

    assert conn is not None
    perms = resolve_file_perms(
        owner=cfg.safety.owner,
        file_mode=cfg.safety.file_mode,
        dir_mode=cfg.safety.dir_mode,
        inherit_from=mcfg.local_root,
    )
    ensure_dir(mcfg.local_root, perms=perms)
    now = utc_now_iso()

    delete_ops = [op for op in plan.ops if op.kind == OpKind.DELETE]
    move_dir_ops = [op for op in plan.ops if op.kind == OpKind.MOVE_DIR]
    move_ops = [op for op in plan.ops if op.kind == OpKind.MOVE]
    write_ops = [op for op in plan.ops if op.kind in (OpKind.REWRITE, OpKind.CREATE)]
    sub_fetch_ops = [op for op in plan.ops if op.kind == OpKind.SUB_FETCH]
    res.pending_meta_ops = [op for op in plan.ops if op.kind == OpKind.META_FETCH]

    prune_candidates: list[Path] = []
    emby_raw_rel: list[tuple[str, str]] = []
    failed_fids: set[str] = set()
    failed_vacate_keys: set[str] = set()
    failed_move_dir_dsts: list[str] = []

    # ---- Step 1: DELETE（max_delete_count==0 执行器入口硬拒绝一切本地文件/目录删除）
    zero_delete_guard = cfg.safety.max_delete_count == 0
    deleted_fids_ok: list[str] = []
    disk_delete_db_fids = {op.fid for op in delete_ops if op.fid and op.delete_db_row}
    for fid in plan.file_deletes:
        if fid not in disk_delete_db_fids:
            deleted_fids_ok.append(fid)

    sub_fetch_fids = {op.fid for op in sub_fetch_ops if op.fid}
    pre_movedir_deletes, post_movedir_deletes, sub_replace_deletes = [], [], {}
    if zero_delete_guard:
        for op in delete_ops:
            if op.src_rel:
                failed_vacate_keys.add(local_key(op.src_rel))
            if op.reason != "subtitle_replaced_at_new_path":
                res.tripped.append(f"零删除护栏 (max_delete_count=0) 拒绝删除: {op.src_rel}")
                res.errors.append(f"ZERO_DELETE_GUARD 拒绝删除: {op.src_rel}")
                res.stats["delete_blocked"] += 1
        res.stats["delete"] = 0
    else:
        for op in delete_ops:
            if op.delete_db_row or op.fid is None:
                pre_movedir_deletes.append(op)
            elif op.reason == "subtitle_replaced_at_new_path" and op.fid in sub_fetch_fids:
                sub_replace_deletes[op.fid] = op
            else:
                post_movedir_deletes.append(op)

    actual_file_deletes = 0
    written_rels: set[str] = set()

    def _delete_companion_mediainfo(strm_path: Path) -> None:
        nonlocal actual_file_deletes
        if zero_delete_guard or not cfg.safety.prune_orphan_mediainfo:
            return
        if not strm_path.name.lower().endswith(".strm"):
            return
        mi_path = strm_path.with_name(strm_path.name[:-5] + "-mediainfo.json")
        if stat_safe(mi_path) is not None:
            try:
                if delete_file_safe(mi_path):
                    actual_file_deletes += 1
                    res.stats["mediainfo_deleted"] += 1
            except OSError:
                pass

    for op in pre_movedir_deletes:
        assert op.src_rel
        p = _rel_to_path(mcfg.local_root, op.src_rel)
        try:
            if delete_file_safe(p):
                actual_file_deletes += 1
            if op.file_type == "video":
                _delete_companion_mediainfo(p)
            if op.delete_db_row and op.fid:
                deleted_fids_ok.append(op.fid)
            prune_candidates.append(p.parent)
            emby_raw_rel.append((_parent_rel(op.src_rel), "Modified"))
            if op.file_type == "video":
                res.emby_items.append((op.src_rel, "Deleted", True))
            else:
                res.emby_items.append((_parent_rel(op.src_rel), "Modified", False))
        except OSError as exc:
            failed_vacate_keys.add(local_key(op.src_rel))
            res.errors.append(f"DELETE 失败 {op.src_rel}: {exc}")

    # ---- Step 2: MOVE_DIR（浅到深）
    for op in move_dir_ops:
        assert op.src_rel and op.dst_rel
        src_p = _rel_to_path(mcfg.local_root, op.src_rel)
        dst_p = _rel_to_path(mcfg.local_root, op.dst_rel)
        try:
            safe_rename(src_p, dst_p, tag=op.cid or "dir", replace_existing=False, perms=perms)
            prune_candidates.append(src_p.parent)
            emby_raw_rel.append((op.src_rel, "Deleted"))
            emby_raw_rel.append((op.dst_rel, "Created"))
            # 修正语义：旧目录自身 Deleted + 新目录自身 Created（不对仍存在的旧父目录发 Deleted）
            res.emby_items.append((op.src_rel, "Deleted", True))
            res.emby_items.append((op.dst_rel, "Created", False))
        except OSError as exc:
            res.errors.append(f"MOVE_DIR 失败 {op.src_rel} -> {op.dst_rel}: {exc}")
            failed_move_dir_dsts.append(op.dst_rel)

    def _blocked_by_failed_movedir(rel: Optional[str]) -> bool:
        if not rel or not failed_move_dir_dsts:
            return False
        rk = local_key(rel)
        return any(rk == local_key(fd) or rk.startswith(local_key(fd) + "/") for fd in failed_move_dir_dsts)

    for op in post_movedir_deletes:
        assert op.src_rel
        if _blocked_by_failed_movedir(op.src_rel):
            continue
        p = _rel_to_path(mcfg.local_root, op.src_rel)
        try:
            if delete_file_safe(p):
                actual_file_deletes += 1
            if op.file_type == "video":
                _delete_companion_mediainfo(p)
            prune_candidates.append(p.parent)
            emby_raw_rel.append((_parent_rel(op.src_rel), "Modified"))
            if op.file_type == "video":
                res.emby_items.append((op.src_rel, "Deleted", True))
            else:
                res.emby_items.append((_parent_rel(op.src_rel), "Modified", False))
        except OSError as exc:
            failed_vacate_keys.add(local_key(op.src_rel))
            res.errors.append(f"DELETE(旧文件清理) 失败 {op.src_rel}: {exc}")

    # ---- Step 3: MOVE（拓扑 + 环暂存 + 失败槽位阻断）
    runnable_moves = []
    for op in move_ops:
        if _blocked_by_failed_movedir(op.src_rel) or _blocked_by_failed_movedir(op.dst_rel):
            if op.fid:
                failed_fids.add(op.fid)
            if op.src_rel:
                failed_vacate_keys.add(local_key(op.src_rel))
            continue
        runnable_moves.append(op)

    moved_ok = _execute_moves_safely(
        runnable_moves,
        mcfg.local_root,
        failed_fids=failed_fids,
        failed_vacate_keys=failed_vacate_keys,
        errors=res.errors,
        prune_dirs=prune_candidates,
        emby_raw=emby_raw_rel,
        emby_items=res.emby_items,
        perms=perms,
    )

    pending_file_upserts: dict[str, dict[str, Any]] = {}

    write_fids = {op.fid for op in write_ops if op.fid}
    for fid, op in moved_ok.items():
        if fid in write_fids or op.remote_file is None or not op.dst_rel:
            continue
        dst_p = _rel_to_path(mcfg.local_root, op.dst_rel)
        st = stat_safe(dst_p)
        if st is None:
            failed_fids.add(fid)
            res.errors.append(f"MOVE 后无法 stat 目标文件: {op.dst_rel}")
            continue
        first_seen = op.prev_row.first_seen_run if op.prev_row is not None else run_id
        pending_file_upserts[fid] = _build_upsert_dict(
            op.remote_file,
            mapping_id=mapping_id,
            run_id=run_id,
            first_seen_run=first_seen,
            local_rel=op.dst_rel,
            local_size=st.st_size,
            local_mtime_ns=st.st_mtime_ns,
            state="synced",
            state_detail=None,
            attempts=0,
            now=now,
        )

    # ---- Step 4: REWRITE / CREATE（POSIX 按目录 dir_fd + 多进程 fork 分片绕开 GIL + 零冗余 stat/fstat/fchown）
    t_wr0 = time.monotonic()
    runnable_ops: list[Op] = []
    missing_parent_rels: set[str] = set()
    known_dirs = plan.known_disk_dirs
    for op in write_ops:
        assert op.fid and op.dst_rel and op.content is not None and op.remote_file is not None
        if op.fid in failed_fids or _blocked_by_failed_movedir(op.dst_rel):
            continue
        if local_key(op.dst_rel) in failed_vacate_keys:
            failed_fids.add(op.fid)
            res.errors.append(f"{op.kind.value.upper()} 阻断（目标槽位未释放）: {op.dst_rel}")
            continue
        runnable_ops.append(op)
        if op.kind == OpKind.CREATE or op.reason == "url_changed_after_move":
            p_rel = _parent_rel(op.dst_rel)
            if p_rel and p_rel not in known_dirs:
                missing_parent_rels.add(p_rel)

    # P1-6 在实际 ensure_dir 建目录写盘「之前」，快照每个 OpKind.CREATE 视频的目标父目录是否原本已存在：
    # - 原本已存在（None）：Emby 库中已有该作品/季节点，按精确文件路径通知 Emby 仅刷这一部作品；
    # - 首次新建目录（返回最近现存祖先 rel）：Emby 尚未收录该新目录，必定向上回溯至最近现存父目录，
    #   因此同属同一现存祖先的新建作品仅发 1 条代表通知，彻底杜绝新入库 N 部片连刷 N 次父目录/库根！
    create_new_ancestor: dict[str, Optional[str]] = {}
    for op in runnable_ops:
        if op.kind == OpKind.CREATE and op.file_type == "video" and op.dst_rel:
            p_rel = _parent_rel(op.dst_rel)
            if p_rel not in create_new_ancestor:
                p_abs = _rel_to_path(mcfg.local_root, p_rel) if p_rel else mcfg.local_root
                if p_abs.is_dir():
                    create_new_ancestor[p_rel] = None
                else:
                    create_new_ancestor[p_rel] = nearest_existing_rel_dir(p_rel, mcfg.local_root)

    # 仅预创建磁盘上尚未存在的父目录（跳过 RealDiskProbe 已见过的全部现存目录）
    for p_rel in sorted(missing_parent_rels, key=lambda s: s.count("/")):
        try:
            ensure_dir(_rel_to_path(mcfg.local_root, p_rel), perms=perms)
        except OSError:
            pass

    use_fsync = bool(cfg.safety.fsync)
    preserve_mtime = bool(cfg.safety.preserve_mtime_on_rewrite)
    pending_inplace_updates: list[dict[str, Any]] = []
    moved_file_fids: list[str] = [fid for fid in moved_ok]

    # 快速结果项统一格式: (op, size, mtime_ns, need_emby, err_msg)
    write_outcomes: list[tuple[Op, int, int, bool, Optional[str]]] = []
    # Emby 删片联动据此辨认「本地缺失后由 Hub115 补回」：只记独占创建成功的；
    # 批量写盘内核不检查目标是否已存在，一律不记
    recreated_fids: set[str] = set()

    if os.name == "posix" and not use_fsync and len(runnable_ops) >= 64:
        root_str = str(mcfg.local_root).rstrip("/")
        by_dir: dict[str, list[tuple[int, str, bytes, bool, Optional[tuple[int, int, int, int, int]]]]] = defaultdict(list)
        all_pure_create = True
        for idx, op in enumerate(runnable_ops):
            assert op.dst_rel and op.content is not None
            rel_s = op.dst_rel.replace("\\", "/").strip("/")
            if "/" in rel_s:
                rel_dir, fname = rel_s.rsplit("/", 1)
            else:
                rel_dir, fname = "", rel_s
            is_create = (op.kind == OpKind.CREATE)
            if not is_create:
                all_pure_create = False
            pst = op.prev_stat
            ost_tuple: Optional[tuple[int, int, int, int, int]] = (
                (pst.st_uid, pst.st_gid, pst.st_mode, pst.st_atime_ns, pst.st_mtime_ns)
                if (pst is not None and stat_mod.S_ISREG(pst.st_mode))
                else None
            )
            by_dir[rel_dir].append((idx, fname, op.content, is_create, ost_tuple))

        dir_groups = list(by_dir.items())
        raw_results: list[tuple[int, int, int, Optional[str]]] = []

        if len(runnable_ops) >= 2000 and len(dir_groups) >= 2:
            n_procs = min(12, max(4, (os.cpu_count() or 4) // 2), len(dir_groups))
            shards = _split_dir_groups(dir_groups, n_procs)
            shard_args = [
                (
                    root_str,
                    sh,
                    perms.uid,
                    perms.gid,
                    perms.file_mode,
                    perms.dir_mode,
                    preserve_mtime,
                    all_pure_create,
                )
                for sh in shards
            ]
            try:
                ctx = multiprocessing.get_context("fork")
                with ctx.Pool(processes=len(shard_args)) as pool:
                    for part_res in pool.map(_fork_write_shard, shard_args):
                        raw_results.extend(part_res)
            except Exception:
                # 若运行环境不允许 fork，无缝回退到多线程 dir_fd 批量写
                with ThreadPoolExecutor(max_workers=min(12, len(shard_args))) as ex:
                    for part_res in ex.map(
                        lambda sh: write_dir_batch_posix(
                            root_str,
                            sh,
                            uid=perms.uid,
                            gid=perms.gid,
                            file_mode=perms.file_mode,
                            dir_mode=perms.dir_mode,
                            preserve_mtime=preserve_mtime,
                            drop_privs=False,
                        ),
                        shards,
                    ):
                        raw_results.extend(part_res)
        else:
            n_thr = min(8, max(2, len(dir_groups)))
            shards = _split_dir_groups(dir_groups, n_thr)
            with ThreadPoolExecutor(max_workers=len(shards)) as ex:
                for part_res in ex.map(
                    lambda sh: write_dir_batch_posix(
                        root_str,
                        sh,
                        uid=perms.uid,
                        gid=perms.gid,
                        file_mode=perms.file_mode,
                        dir_mode=perms.dir_mode,
                        preserve_mtime=preserve_mtime,
                        drop_privs=False,
                    ),
                    shards,
                ):
                    raw_results.extend(part_res)

        for idx, fsize, fmtime_ns, err_msg in raw_results:
            op = runnable_ops[idx]
            preserved_ok = (op.kind == OpKind.REWRITE and preserve_mtime and op.prev_stat is not None)
            same_media_url = (
                op.reason in ("url_changed", "sha1_repaired_url")
                and op.prev_row is not None
                and op.remote_file is not None
                and bool(op.prev_row.sha1)
                and op.prev_row.sha1 == op.remote_file.sha1
                and int(op.prev_row.size or 0) == int(op.remote_file.size or 0)
            )
            need_emby = not (preserved_ok and (op.reason in ("upgrade_legacy_strm", "adopt_existing_strm") or same_media_url))
            write_outcomes.append((op, fsize, fmtime_ns, need_emby, err_msg))
    else:
        def _exec_write_one(op: Op) -> tuple[Op, int, int, bool, Optional[str]]:
            assert op.fid and op.dst_rel and op.content is not None
            dst_p = _rel_to_path(mcfg.local_root, op.dst_rel)
            content = op.content
            try:
                old_st = op.prev_stat if op.prev_stat is not None else stat_safe(dst_p)
                if old_st is not None and stat_mod.S_ISREG(old_st.st_mode) and old_st.st_size == len(content):
                    existing = read_bytes_safe(dst_p, max_bytes=len(content) + 1)
                    if existing == content:
                        return op, old_st.st_size, old_st.st_mtime_ns, False, None
                preserve_ns: Optional[tuple[int, int]] = None
                if op.kind == OpKind.REWRITE and preserve_mtime and old_st is not None:
                    preserve_ns = (old_st.st_atime_ns, old_st.st_mtime_ns)
                st: Optional[os.stat_result] = None
                if old_st is None and op.reason == "recreate_missing" and cfg.emby_delete.enabled and mcfg.emby_delete:
                    try:  # 独占创建成功才算由 Hub115 补回；目标刚出现或不支持硬链接时按原方式写入
                        st = atomic_write_bytes(dst_p, content, tag=op.fid, fsync=use_fsync, perms=perms, replace=False)
                        recreated_fids.add(op.fid)
                    except OSError:
                        pass
                if st is not None:
                    pass
                elif (
                    op.kind == OpKind.REWRITE
                    and old_st is not None
                    and stat_mod.S_ISREG(old_st.st_mode)
                    and not use_fsync
                ):
                    st = fast_rewrite_bytes(
                        dst_p,
                        content,
                        tag=op.fid,
                        old_stat=old_st,
                        perms=perms,
                        preserve_times_ns=preserve_ns,
                    )
                else:
                    st = atomic_write_bytes(
                        dst_p,
                        content,
                        tag=op.fid,
                        fsync=use_fsync,
                        perms=perms,
                        preserve_times_ns=preserve_ns,
                        skip_mkdir=(op.kind == OpKind.REWRITE and old_st is not None),
                    )
                same_media_url = (
                    op.reason in ("url_changed", "sha1_repaired_url")
                    and op.prev_row is not None
                    and op.remote_file is not None
                    and bool(op.prev_row.sha1)
                    and op.prev_row.sha1 == op.remote_file.sha1
                    and int(op.prev_row.size or 0) == int(op.remote_file.size or 0)
                )
                need_emby = not (
                    preserve_ns is not None
                    and (op.reason in ("upgrade_legacy_strm", "adopt_existing_strm") or same_media_url)
                )
                return op, st.st_size, st.st_mtime_ns, need_emby, None
            except OSError as exc:
                return op, 0, 0, False, f"{op.kind.value.upper()} 失败 {op.dst_rel}: {exc}"

        if len(runnable_ops) >= 32:
            workers = min(16, max(4, (os.cpu_count() or 4) * 2))
            with ThreadPoolExecutor(max_workers=workers) as ex:
                write_outcomes = list(ex.map(_exec_write_one, runnable_ops))
        else:
            write_outcomes = [_exec_write_one(op) for op in runnable_ops]

    seen_new_emby_ancestors: set[str] = set()
    new_emby_rep_keys: set[tuple[str, str]] = set()
    for op, fsize, fmtime_ns, need_emby, err_msg in write_outcomes:
        assert op.fid and op.dst_rel and op.remote_file is not None
        if err_msg is not None:
            failed_fids.add(op.fid)
            res.errors.append(err_msg)
            continue
        written_rels.add(op.dst_rel)
        if need_emby:
            utype = "Created" if op.kind == OpKind.CREATE else "Modified"
            p_rel_e = _parent_rel(op.dst_rel)
            emby_raw_rel.append((p_rel_e, utype))
            if op.kind == OpKind.CREATE and op.file_type == "video":
                new_anc = create_new_ancestor.get(p_rel_e)
                if new_anc is None:
                    # 已有作品目录新增/升级文件：精确单文件通知，仅刷该作品本身
                    res.emby_items.append((op.dst_rel, "Created", True))
                elif new_anc not in seen_new_emby_ancestors:
                    # 全新作品目录：同现存父目录（如 movies_new/2024）只发 1 条代表，防 Emby 重复刷屏 N 次
                    seen_new_emby_ancestors.add(new_anc)
                    new_emby_rep_keys.add((local_key(op.dst_rel), "Created"))
                    res.emby_items.append((op.dst_rel, "Created", True))
            else:
                res.emby_items.append((p_rel_e, "Modified", False))
        if op.kind == OpKind.REWRITE and _is_pure_inplace_meta_match(op, mapping_id):
            # 纯原地覆写：走轻量 UPDATE，完全不重建 uq_files_local/uq_files_pc/idx_files_sha1/idx_files_parent
            pending_inplace_updates.append(
                {
                    "fid": op.fid,
                    "local_size": fsize,
                    "local_mtime_ns": fmtime_ns,
                    "state": "synced",
                    "state_detail": None,
                    "attempts": 0,
                    "last_seen_run": run_id,
                    "updated_at": now,
                }
            )
            continue
        first_seen = op.prev_row.first_seen_run if op.prev_row is not None else run_id
        if op.prev_row is not None and op.prev_row.local_key != local_key(op.dst_rel):
            moved_file_fids.append(op.fid)
        pending_file_upserts[op.fid] = _build_upsert_dict(
            op.remote_file,
            mapping_id=mapping_id,
            run_id=run_id,
            first_seen_run=first_seen,
            local_rel=op.dst_rel,
            local_size=fsize,
            local_mtime_ns=fmtime_ns,
            state="synced",
            state_detail="recreated" if op.fid in recreated_fids else None,  # 文件再被改动时规划器会清掉
            attempts=0,
            now=now,
        )
    if logger and len(runnable_ops) >= 100:
        logger(
            f"[hub115] {mcfg.name} STRM 落盘完成 ({time.monotonic() - t_wr0:.2f}s): "
            f"写入 {len(runnable_ops)} 个"
        )

    # 合并纯元数据同步行
    inplace_fids = {r["fid"] for r in pending_inplace_updates}
    for meta in plan.metadata_sync_rows:
        fid = str(meta["fid"])
        if fid in pending_file_upserts or fid in inplace_fids or fid in failed_fids:
            continue
        if _blocked_by_failed_movedir(meta.get("local_rel")):
            continue
        if meta.get("prev_first_seen_run") is not None:
            moved_file_fids.append(fid)
        first_seen = meta["prev_first_seen_run"] if meta["prev_first_seen_run"] is not None else run_id
        pending_file_upserts[fid] = {
            "fid": fid,
            "mapping_id": mapping_id,
            "parent_cid": meta["parent_cid"],
            "pickcode": meta["pickcode"],
            "sha1": meta["sha1"],
            "size": meta["size"],
            "name": meta["name"],
            "ext": meta["ext"],
            "rel_path": meta["rel_path"],
            "mtime": meta["mtime"],
            "file_type": meta["file_type"],
            "local_rel": meta["local_rel"],
            "local_key": meta["local_key"],
            "local_size": meta["local_size"],
            "local_mtime_ns": meta["local_mtime_ns"],
            "state": meta["state"],
            "state_detail": meta["state_detail"],
            "attempts": meta["attempts"],
            "first_seen_run": first_seen,
            "last_seen_run": run_id,
            "updated_at": now,
        }

    # sha1 配对旧 fid 仅在对应 new_fid 未失败时才从 DB 删除（防 MOVE/REWRITE 失败丢记录）
    for new_fid, old_fid in plan.paired_fid_map.items():
        if new_fid not in failed_fids:
            deleted_fids_ok.append(old_fid)
    written_rels.update(op.dst_rel or "" for fid, op in moved_ok.items() if fid not in failed_fids)

    # ---- Step 5: 单事务原子提交 Phase A（差量更新，零冗余索引重建）
    dir_upserts_db = [
        {
            "cid": d["cid"],
            "mapping_id": mapping_id,
            "parent_cid": d["parent_cid"],
            "name": d["name"],
            "rel_path": d["rel_path"],
            "local_rel": d["local_rel"],
            "local_key": d["local_key"],
            "last_seen_run": run_id,
        }
        for d in plan.dir_upserts
        if not _blocked_by_failed_movedir(d["local_rel"])
    ]
    kept_dir_cids = {d["cid"] for d in dir_upserts_db}
    moved_dir_cids = [c for c in plan.dir_moved_cids if c in kept_dir_cids]
    apply_dir_changes(
        conn,
        mapping_id=mapping_id,
        deletes=plan.dir_deletes if not failed_move_dir_dsts else [],
        upserts=dir_upserts_db,
        moved_cids=moved_dir_cids,
    )

    final_deletes = _settle_tombstones(conn, mapping_id, mcfg.local_root, plan.ops, written_rels, list(pending_file_upserts.values()), deleted_fids_ok)
    ingest_batch = None
    if cfg.telegram.enabled and cfg.telegram.ingest:  # 入库汇总：须在提交前比对旧记录
        from . import ingest

        ingest_batch = ingest.collect(
            conn, mapping_id=mapping_id, mapping_name=mcfg.name, deletes=final_deletes, logger=logger,
            created=[op for op in runnable_ops if op.kind == OpKind.CREATE and op.file_type == "video" and op.fid not in failed_fids],
            paired={new_fid: old for new_fid, old in plan.paired_fid_map.items() if new_fid not in failed_fids},
        )

    apply_file_changes(
        conn,
        mapping_id=mapping_id,
        deletes=final_deletes,
        upserts=list(pending_file_upserts.values()),
        inplace_updates=pending_inplace_updates,
        moved_fids=[fid for fid in moved_file_fids if fid in pending_file_upserts],
    )
    if ingest_batch:
        ingest.write(cfg, ingest_batch, logger)

    if plan.noop_touch_fids:
        touch_last_seen_files(conn, plan.noop_touch_fids, run_id)

    # ---- Step 6: SUB_FETCH（支持延后至全库 STRM 落盘后再统一走网盘限速拉取）
    res.failed_vacate_keys = failed_vacate_keys
    res.failed_move_dir_dsts = failed_move_dir_dsts
    res.newly_created_dirs = {d for d, anc in create_new_ancestor.items() if anc is not None}
    res.pending_sub_replace_deletes = dict(sub_replace_deletes)
    res.stats["actual_file_deletes"] = actual_file_deletes
    if defer_subtitles:
        res.pending_sub_ops = list(sub_fetch_ops)
    elif sub_fetch_ops:
        assert api is not None
        sub_emby = execute_subtitles(
            sub_fetch_ops,
            mapping_cfg=mcfg,
            mapping_id=mapping_id,
            run_id=run_id,
            conn=conn,
            api=api,
            cfg=cfg,
            res=res,
            perms=perms,
            logger=logger,
        )
        emby_raw_rel.extend(sub_emby)

    # ---- Step 7: 空目录逐级剪枝（零删除护栏激活时直接硬拒绝任何目录删除）
    if zero_delete_guard:
        if plan.empty_dir_candidates:
            res.stats["delete_blocked"] += len(plan.empty_dir_candidates)
            res.warnings.append(f"零删除护栏 (max_delete_count=0) 跳过 {len(plan.empty_dir_candidates)} 个空目录剪枝")
        prune_candidates.clear()
    else:
        for empty_rel in plan.empty_dir_candidates:
            prune_candidates.append(_rel_to_path(mcfg.local_root, empty_rel))
    if prune_candidates:
        if defer_empty_dir_prune:
            # D4 延迟剪枝：暂留刚被洗空的本地目录壳 5 分钟，让 Emby 只扫空目录即可精准清旧、绝不回溯扫大库根
            seen_dp: set[str] = set()
            for dp in prune_candidates:
                dps = str(dp)
                if dps not in seen_dp and dp != mcfg.local_root:
                    seen_dp.add(dps)
                    res.deferred_prune_dirs.append(dps)
        else:
            used_del = actual_file_deletes + res.stats.get("sub_replace_deleted", 0) + len(res.pending_sub_replace_deletes) + res.pruned_dirs
            prune_limit = None if plan.stats["delete"] > cfg.safety.max_delete_count else max(0, cfg.safety.max_delete_count - used_del)
            res.pruned_dirs += _prune_empty_dirs_bounded(prune_candidates, mcfg.local_root, prune_limit)
            res.stats["pruned_dirs"] = res.pruned_dirs

    # ---- Step 8: 汇总并折叠本 mapping 需刷新 Emby 的局部目录
    # 剔除已被本批非空现存祖先桶（如 movies_new/1980-1989）覆盖的其他非删除冗余子项（顺序无关，保留代表项本身与全部 Deleted 项）
    if seen_new_emby_ancestors and res.emby_items:
        covered_anc_keys = tuple(local_key(a) for a in seen_new_emby_ancestors if a and a.strip("/"))
        if covered_anc_keys:
            res.emby_items = [
                (r_p, r_k, r_f)
                for r_p, r_k, r_f in res.emby_items
                if (
                    r_k == "Deleted"
                    or (local_key(r_p), r_k) in new_emby_rep_keys
                    or not any(
                        local_key(r_p) == ak or local_key(r_p).startswith(ak + "/")
                        for ak in covered_anc_keys
                    )
                )
            ]
    if emby_raw_rel:
        res.emby_updates = _collapse_rel_emby(emby_raw_rel, mcfg, cfg)

    return res


def _collapse_rel_emby(
    emby_raw_rel: list[tuple[str, str]],
    mcfg: Any,
    cfg: HubConfig,
) -> list[tuple[str, str]]:
    mapped_emby: list[tuple[str, str]] = []
    emby_root_clean = ""
    sep = "/"
    for rdir, ut in emby_raw_rel:
        eff_rdir = nearest_existing_rel_dir(rdir, mcfg.local_root)
        ep, emby_root_clean, sep = map_rel_dir_to_emby(eff_rdir, mcfg.local_root, mcfg.emby_root)
        mapped_emby.append((ep, ut))
    return collapse_emby_updates(
        mapped_emby,
        emby_root_clean,
        sep=sep,
        threshold=cfg.emby.collapse_threshold,
    )


def execute_subtitles(
    sub_fetch_ops: list[Op],
    *,
    mapping_cfg: Any,
    mapping_id: int,
    run_id: int,
    conn: sqlite3.Connection,
    api: P115ApiClient,
    cfg: HubConfig,
    res: ExecResult,
    perms: Optional[FilePerms] = None,
    logger: Optional[LogFn] = None,
    newly_created_dirs: Optional[set[str]] = None,
    progress: Optional[Any] = None,
    progress_map_idx: int = 0,
) -> list[tuple[str, str]]:
    """逐个经 api115.read_small_file 拉取外挂字幕（与 STRM 落盘彻底解耦，绝不阻塞全库 STRM 写入）。"""
    if not sub_fetch_ops:
        return []
    if perms is None:
        perms = resolve_file_perms(
            owner=cfg.safety.owner,
            file_mode=cfg.safety.file_mode,
            dir_mode=cfg.safety.dir_mode,
            inherit_from=mapping_cfg.local_root,
        )
    failed_move_dir_dsts = res.failed_move_dir_dsts
    failed_vacate_keys = res.failed_vacate_keys

    def _blocked_md(rel: Optional[str]) -> bool:
        if not rel or not failed_move_dir_dsts:
            return False
        rk = local_key(rel)
        return any(rk == local_key(fd) or rk.startswith(local_key(fd) + "/") for fd in failed_move_dir_dsts)

    sub_ok_cnt = 0
    sub_err_cnt = 0
    sub_batch: list[dict[str, Any]] = []
    emby_raw_rel: list[tuple[str, str]] = []
    sub_prune_dirs: list[Path] = []
    written_rels: set[str] = set()
    total_n = len(sub_fetch_ops)
    if logger and total_n >= 10:
        logger(f"[hub115-sub] {mapping_cfg.name} 开始补齐外挂字幕 (共 {total_n} 个)...")

    def _flush_sub_batch() -> None:
        if sub_batch:
            apply_file_changes(conn, mapping_id=mapping_id, deletes=_settle_tombstones(conn, mapping_id, mapping_cfg.local_root, [], written_rels, sub_batch, []), upserts=sub_batch)
            sub_batch.clear()

    try:
        for idx, op in enumerate(sub_fetch_ops, 1):
            assert op.fid and op.dst_rel and op.remote_file is not None
            if _blocked_md(op.dst_rel):
                if progress is not None:
                    progress.skip(progress_map_idx, "moved")
                continue
            if local_key(op.dst_rel) in failed_vacate_keys:
                sub_err_cnt += 1
                res.errors.append(f"SUB_FETCH 阻断（目标槽位未释放）: {op.dst_rel}")
                if progress is not None:
                    progress.settle(progress_map_idx, "failed")
                continue
            rf = op.remote_file
            dst_p = _rel_to_path(mapping_cfg.local_root, op.dst_rel)
            if progress is not None:
                progress.begin(progress_map_idx, op.dst_rel)
            ok_sub, st, detail = fetch_subtitle(api, rf, dst_p, fsync=cfg.safety.fsync, perms=perms)
            first_seen = op.prev_row.first_seen_run if op.prev_row is not None else run_id
            prev_att = op.prev_row.attempts if op.prev_row is not None else 0
            ts_now = utc_now_iso()
            if ok_sub and st is not None:
                sub_ok_cnt += 1
                if progress is not None:
                    progress.settle(progress_map_idx, "ok", int(st.st_size or 0))
                written_rels.add(op.dst_rel)
                sub_p_rel = _parent_rel(op.dst_rel)
                emby_raw_rel.append((sub_p_rel, "Created"))
                skip_dirs = newly_created_dirs if newly_created_dirs is not None else res.newly_created_dirs
                if not skip_dirs or sub_p_rel not in skip_dirs:
                    res.emby_items.append((sub_p_rel, "Modified", False))
                old_del = res.pending_sub_replace_deletes.pop(op.fid, None)
                if old_del is not None and old_del.src_rel and cfg.safety.max_delete_count > 0 and local_key(old_del.src_rel) != local_key(op.dst_rel):
                    old_p = _rel_to_path(mapping_cfg.local_root, old_del.src_rel)
                    old_st, pr = stat_safe(old_p), old_del.prev_row
                    if old_st is not None and (pr is None or pr.local_size is None or pr.local_mtime_ns is None or (old_st.st_size == pr.local_size and old_st.st_mtime_ns == pr.local_mtime_ns)):
                        try:
                            if delete_file_safe(old_p):
                                written_rels.add(old_del.src_rel)  # 旧路径已删
                                res.stats["sub_replace_deleted"] += 1
                                emby_raw_rel.append((_parent_rel(old_del.src_rel), "Modified"))
                                res.emby_items.append((_parent_rel(old_del.src_rel), "Modified", False))
                                sub_prune_dirs.append(old_p.parent)
                        except OSError as exc:
                            res.errors.append(f"DELETE(旧字幕清理) 失败 {old_del.src_rel}: {exc}")
                sub_batch.append(
                    _build_upsert_dict(
                        rf,
                        mapping_id=mapping_id,
                        run_id=run_id,
                        first_seen_run=first_seen,
                        local_rel=op.dst_rel,
                        local_size=st.st_size,
                        local_mtime_ns=st.st_mtime_ns,
                        state="synced",
                        state_detail=None if detail == "ok" else detail,
                        attempts=0,
                        now=ts_now,
                    )
                )
            else:
                detail_s = str(detail or "")
                is_perm_banned = ("code=50038" in detail_s) or ("违规内容" in detail_s)
                keep_prev = bool(
                    op.prev_row is not None
                    and (op.prev_row.local_rel == op.dst_rel or op.fid in res.pending_sub_replace_deletes)
                )
                if is_perm_banned:
                    res.stats["sub_skip"] += 1
                    if progress is not None:
                        progress.skip(progress_map_idx, "banned")
                    if logger:
                        logger(f"[hub115-sub] 字幕因 115 违规限制永久不可下载（已标记跳过，不阻断全量对账）{op.dst_rel}: {detail_s}")
                    sub_batch.append(
                        _build_upsert_dict(
                            rf,
                            mapping_id=mapping_id,
                            run_id=run_id,
                            first_seen_run=first_seen,
                            local_rel=op.prev_row.local_rel if keep_prev and op.prev_row else None,
                            local_size=op.prev_row.local_size if keep_prev and op.prev_row else None,
                            local_mtime_ns=op.prev_row.local_mtime_ns if keep_prev and op.prev_row else None,
                            state="skipped",
                            state_detail=f"banned:{detail_s[:220]}",
                            attempts=0,
                            now=ts_now,
                        )
                    )
                else:
                    sub_err_cnt += 1
                    if progress is not None:
                        progress.settle(progress_map_idx, "failed")
                    new_att = prev_att + 1
                    if new_att <= 5 and logger:
                        logger(f"[hub115-sub] 字幕拉取失败（已隔离跳过）{op.dst_rel}: {detail}")
                    res.errors.append(f"SUB_FETCH 失败 {op.dst_rel}: {detail}")
                    sub_batch.append(
                        _build_upsert_dict(
                            rf,
                            mapping_id=mapping_id,
                            run_id=run_id,
                            first_seen_run=first_seen,
                            local_rel=op.prev_row.local_rel if keep_prev and op.prev_row else None,
                            local_size=op.prev_row.local_size if keep_prev and op.prev_row else None,
                            local_mtime_ns=op.prev_row.local_mtime_ns if keep_prev and op.prev_row else None,
                            state="error",
                            state_detail=detail[:240],
                            attempts=new_att,
                            now=ts_now,
                        )
                    )
            if len(sub_batch) >= 50:
                _flush_sub_batch()
                if logger and total_n >= 50:
                    logger(f"[hub115-sub] {mapping_cfg.name} 外挂字幕进度: {idx}/{total_n} (成功 {sub_ok_cnt} / 失败 {sub_err_cnt})")
    except BudgetExceededError as exc:
        if progress is not None:
            progress.freeze("budget", str(exc))
        _flush_sub_batch()
        raise
    except (BatchFatalError, KeyboardInterrupt):
        _flush_sub_batch()
        raise
    finally:
        _flush_sub_batch()
        if sub_prune_dirs and cfg.safety.max_delete_count > 0:
            used_sub_del = res.stats.get("actual_file_deletes", 0) + res.stats.get("sub_replace_deleted", 0) + len(res.pending_sub_replace_deletes) + res.pruned_dirs
            sub_lim = max(0, cfg.safety.max_delete_count - used_sub_del)
            res.pruned_dirs += _prune_empty_dirs_bounded(sub_prune_dirs, mapping_cfg.local_root, sub_lim)
            res.stats["pruned_dirs"] = res.pruned_dirs

    res.stats["sub_ok"] += sub_ok_cnt
    res.stats["sub_error"] += sub_err_cnt
    if emby_raw_rel:
        res.emby_updates = _collapse_rel_emby(
            list(emby_raw_rel),
            mapping_cfg,
            cfg,
        ) if not res.emby_updates else list(res.emby_updates) + _collapse_rel_emby(emby_raw_rel, mapping_cfg, cfg)
    return emby_raw_rel


_NO_HARDLINK_ERRNOS = frozenset((errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS))


def execute_metadata(
    tasks: list[tuple[Any, int, str, ExecResult]],
    *,
    conn: sqlite3.Connection,
    api: P115ApiClient,
    cfg: HubConfig,
    logger: Optional[LogFn] = None,
    progress_emit: Optional[Callable[[dict[str, Any]], None]] = None,
) -> None:
    """
    下载本地缺少的元数据文件，tasks 为 (mapping_cfg, mapping_id, scan_cid, exec_res)。须持 A 与 W。
    本地是否存在即全部状态：失败与超额项下次规划时自然重来。单文件失败只记告警，不计入 errors。
    所有映射一起排队：没失败过的在前，失败过的按上次尝试时间排在后面，固定失败项不会长期占住额度。
    """
    from .meta_upload import note_downloaded
    from .progress import StageProgress, make_pause_left_fn

    remaining = cfg.metadata.max_downloads_per_run or None  # 本次运行跨映射共享
    retry_path = cfg.db_path.with_name(f"{cfg.db_path.name}.metadata_retry.json")
    try:
        failed = {str(k): float(v) for k, v in json.loads(retry_path.read_text(encoding="utf-8")).items()}
    except (OSError, ValueError, TypeError, AttributeError):
        failed = {}
    saved = dict(failed)

    per_map = [(mcfg.name, len(res.pending_meta_ops)) for mcfg, _, _, res in tasks]
    queue: list[tuple[float, int, str, str, Op]] = []  # (上次失败时间, 映射序号, dst_rel, 失败记录键, op)
    for n, (mcfg, _, _, res) in enumerate(tasks):
        for op in res.pending_meta_ops:
            key = f"{mcfg.name}/{op.dst_rel}"
            queue.append((failed.get(key, 0.0), n, op.dst_rel or "", key, op))
        res.pending_meta_ops = []
    if not queue:
        return
    queue.sort(key=lambda q: q[:3])

    contexts: dict[int, tuple[Any, FilePerms, str]] = {}
    done_dirs: list[set[str]] = [set() for _ in tasks]
    skipped: set[int] = set()  # 文件系统不支持硬链接的映射
    exhausted = False  # API 预算耗尽
    try:
        with StageProgress(
            "metadata",
            per_map,
            limit=remaining,
            logger=logger,
            emit=progress_emit,
            pause_left=make_pause_left_fn(api),
        ) as prog:
            for _, n, _, key, op in queue:
                mcfg, mapping_id, scan_cid, res = tasks[n]
                assert op.dst_rel and op.remote_file is not None
                if n in skipped:
                    failed[key] = time.time()  # 整个映射排到队尾，下次别再先占额度
                if exhausted or remaining == 0 or n in skipped:
                    res.stats["meta_defer"] += 1
                    prog.defer(n)
                    continue
                if n not in contexts:
                    perms = resolve_file_perms(
                        owner=cfg.safety.owner,
                        file_mode=cfg.safety.file_mode,
                        dir_mode=cfg.safety.dir_mode,
                        inherit_from=mcfg.local_root,
                    )
                    contexts[n] = (load_mapping_dirs(conn, mapping_id), perms, os.path.normcase(os.path.realpath(mcfg.local_root)))
                dirs, perms, root_real = contexts[n]
                rf = op.remote_file
                parent_rel = _parent_rel(op.dst_rel)
                dir_row = dirs.get(rf.pid)
                # 规划后目录可能已改名（面板批量操作、锁间隙）或 MOVE_DIR 失败：以当前库内路径为准
                if parent_rel != ("" if rf.pid == scan_cid else (dir_row.local_rel if dir_row else None)):
                    res.stats["meta_defer"] += 1
                    prog.skip(n, "moved")
                    continue
                dst = _rel_to_path(mcfg.local_root, op.dst_rel)
                if os.path.lexists(dst):
                    failed.pop(key, None)
                    prog.skip(n, "exists")
                    continue
                parent_real = os.path.normcase(os.path.realpath(dst.parent))
                if parent_real != root_real and not parent_real.startswith(os.path.join(root_real, "")):
                    res.stats["meta_error"] += 1
                    res.warnings.append(f"元数据跳过（目录指向映射根目录之外）: {op.dst_rel}")
                    prog.skip(n, "unsafe")
                    continue
                prog.begin(n, op.dst_rel)
                try:
                    data, detail = download_verified(api, rf)
                except BatchFatalError:
                    failed[key] = time.time()
                    raise
                except BudgetExceededError as exc:
                    exhausted = True
                    res.stats["meta_defer"] += 1
                    res.warnings.append(f"API 预算用尽，其余元数据留到下次同步: {exc}")
                    prog.freeze("budget", str(exc))
                    prog.defer(n)
                    continue
                if remaining is not None:
                    remaining -= 1
                if data is not None:
                    try:
                        note_downloaded(cfg, mcfg, dst.name, data)  # 回传开启过时记下来源，避免传回 115
                        atomic_write_bytes(dst, data, tag=f"m{rf.fid}", fsync=cfg.safety.fsync, perms=perms, replace=False)
                    except OSError as exc:
                        if os.path.lexists(dst):
                            failed.pop(key, None)
                            prog.settle(n, "kept")
                            continue  # 下载期间本地出现同名文件：保留本地
                        data, detail = None, f"write_failed:{type(exc).__name__}:{exc}"
                        if exc.errno in _NO_HARDLINK_ERRNOS:
                            skipped.add(n)
                            failed[key] = time.time()
                            res.stats["meta_error"] += 1
                            res.warnings.append(f"元数据写入需要支持硬链接的文件系统，本映射本次跳过: {exc}")
                            prog.settle(n, "failed")
                            prog.drop_map(n)
                            continue
                if data is None:
                    failed[key] = time.time()
                    res.stats["meta_error"] += 1
                    res.warnings.append(f"元数据下载失败 {op.dst_rel}: {detail}")
                    if logger:
                        logger(f"[hub115-meta] 下载失败（已隔离跳过）{op.dst_rel}: {detail}")
                    prog.settle(n, "failed")
                    continue
                failed.pop(key, None)
                res.stats["meta_ok"] += 1
                done_dirs[n].add(parent_rel)
                prog.settle(n, "ok", len(data))
    finally:
        for (mcfg, _, _, res), dirs_n in zip(tasks, done_dirs):
            for d in sorted(dirs_n):
                if d not in res.newly_created_dirs:
                    res.emby_items.append((d, "Modified", False))
            if dirs_n:
                res.emby_updates = list(res.emby_updates) + _collapse_rel_emby(
                    [(d, "Created") for d in sorted(dirs_n)], mcfg, cfg
                )
        if failed != saved:
            try:
                atomic_write_bytes(retry_path, json.dumps(failed, ensure_ascii=False).encode("utf-8"))
            except OSError as exc:
                if logger:
                    logger(f"[hub115-meta] 写入失败记录出错（不影响同步）: {exc}")


__all__ = [
    "ExecResult",
    "execute_metadata",
    "execute_plan",
    "execute_subtitles",
]
