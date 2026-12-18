# -*- coding: utf-8 -*-
"""
115 目录树缓存 0-API 复用桥接层（tidy/tree_cache.py）。

当用户已在云盘面板中对目标目录（或其任意祖先目录，如 /incoming）开启了永久缓存（ttl=0）、
长效磁盘缓存或仍在有效期内的普通内存子树缓存时，媒体整理预览与合并入库预览可直接切片复用该快照，
做到真正 0 次 115 API 请求毫秒级导出目录树；若缓存不存在或已过期，无缝回退 live 拉取。

安全保证：
  - 仅用于只读预览阶段；正式执行（apply）仍严格执行 M1/P1 实盘校验（Fail-Closed）；
  - 面板内任何移动/删除/重命名/合并/整理写入均会实时修补对应内存与磁盘快照；无法原地修补的目录被标记为 dirty_cids
    并排队后台对账（缓存根治后不再删盘）。
  - P1-5 防线：复用前校验树的 dirty_cids / needs_full_rebuild 与本次扫描范围是否相交，相交则拒绝复用、走实时扫描，
    保证「不删盘」之后整理/合并预览 100% 正确。
"""

from __future__ import annotations

import gzip
import json
import os
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from api115.tree import P115TreeSnapshot

from ..core.config import HubConfig
from ..drive.policy import DirCachePolicyStore

STAGED_TREE_FILENAME = "cached_tree.json.gz"


def _fmt_duration(sec: float) -> str:
    s = max(0, int(round(sec)))
    if s < 60:
        return f"{s} 秒"
    if s < 3600:
        return f"{s // 60} 分钟"
    if s < 86400:
        h = s // 3600
        m = (s % 3600) // 60
        return f"{h} 小时 {m} 分钟" if m else f"{h} 小时"
    d = s // 86400
    h = (s % 86400) // 3600
    return f"{d} 天 {h} 小时" if h else f"{d} 天"


def slice_tree_snapshot_from_subtree(
    payload: Mapping[str, Any],
    scan_cid: str,
    *,
    user_id: str = "",
) -> Optional[tuple[P115TreeSnapshot, list[tuple[str, str]]]]:
    """
    从 P115SubtreeSnapshot.to_disk_dict() 格式的完整子树字典中，
    精准切片出以 scan_cid 为根的 P115TreeSnapshot 与完整祖先链 [(cid, name), ...]。
    若 scan_cid 不在该子树范围内，返回 None。
    """
    scan_s = str(scan_cid or "").strip()
    root_cid = str(payload.get("root_cid") or "").strip()
    if not scan_s or scan_s == "0" or not root_cid:
        return None

    raw_dirs = payload.get("dirs") or []
    raw_files = payload.get("files") or []
    root_path_nodes = [
        {"cid": str(n.get("cid") or "").strip(), "name": str(n.get("name") or "").strip()}
        for n in (payload.get("root_path") or [])
        if str(n.get("cid") or "").strip()
    ]
    root_info = payload.get("root_info") or {}
    root_name = (
        root_path_nodes[-1]["name"]
        if root_path_nodes
        else str(root_info.get("name") or root_cid).strip()
    )
    if not root_path_nodes or root_path_nodes[-1]["cid"] != root_cid:
        root_path_nodes = [*root_path_nodes, {"cid": root_cid, "name": root_name}]

    # 建立目录索引与父子邻接表
    dirs_by_id: dict[str, dict[str, str]] = {}
    children_dirs: dict[str, list[dict[str, str]]] = defaultdict(list)
    for d in raw_dirs:
        did = str(d.get("id") or d.get("cid") or "").strip()
        dname = str(d.get("name") or "").strip()
        if not did or not dname or did == root_cid:
            continue
        dpid = str(d.get("parent_id") or d.get("pid") or "").strip()
        if not dpid or dpid == "0":
            dpid = root_cid
        nd = {"cid": did, "pid": dpid, "name": dname}
        dirs_by_id[did] = nd
        children_dirs[dpid].append(nd)

    if scan_s != root_cid and scan_s not in dirs_by_id:
        return None

    # 重建从云盘根到 scan_cid 的完整祖先链 [(cid, name), ...]
    base_anc: list[tuple[str, str]] = [
        (n["cid"], n["name"]) for n in root_path_nodes if n["cid"] != "0" and n["name"]
    ]
    if scan_s == root_cid:
        scan_ancestors = base_anc
        scan_pid = base_anc[-2][0] if len(base_anc) >= 2 else "0"
        scan_name = root_name
    else:
        rel_chain: list[tuple[str, str]] = []
        cur = scan_s
        seen: set[str] = set()
        reached_root = False
        for _ in range(128):
            if cur == root_cid:
                reached_root = True
                break
            if not cur or cur in seen or cur not in dirs_by_id:
                break
            seen.add(cur)
            nd = dirs_by_id[cur]
            rel_chain.append((nd["cid"], nd["name"]))
            cur = nd["pid"]
        if not reached_root:
            return None
        rel_chain.reverse()
        scan_ancestors = [*base_anc, *rel_chain]
        scan_pid = dirs_by_id[scan_s]["pid"]
        scan_name = dirs_by_id[scan_s]["name"]

    scan_path = "/".join(nm for _, nm in scan_ancestors if nm)

    # BFS 仅收集 scan_cid 及其所有后代可达目录
    dir_path_by_cid: dict[str, str] = {scan_s: scan_path}
    dirs_out: list[dict[str, str]] = [
        {"cid": scan_s, "pid": scan_pid, "name": scan_name, "path": scan_path}
    ]
    stack: list[tuple[str, str]] = [(scan_s, scan_path)]
    while stack:
        cur_c, cur_p = stack.pop()
        for ch in children_dirs.get(cur_c, ()):
            cc = ch["cid"]
            if cc in dir_path_by_cid:
                continue
            cp = f"{cur_p}/{ch['name']}" if cur_p else ch["name"]
            dir_path_by_cid[cc] = cp
            dirs_out.append({"cid": cc, "pid": cur_c, "name": ch["name"], "path": cp})
            stack.append((cc, cp))

    # 收集父目录落在 scan_cid 子树内的全部文件
    files_out: list[dict[str, Any]] = []
    for f in raw_files:
        fid = str(f.get("id") or f.get("fid") or "").strip()
        fname = str(f.get("name") or "").strip()
        if not fid or not fname or bool(f.get("is_dir")):
            continue
        fpid = str(f.get("parent_id") or f.get("pid") or "").strip()
        if not fpid or fpid == "0":
            fpid = root_cid
        parent_cloud = dir_path_by_cid.get(fpid)
        if parent_cloud is None:
            continue
        full_cloud = f"{parent_cloud}/{fname}" if parent_cloud else fname
        files_out.append({
            "fid": fid,
            "pid": fpid,
            "name": fname,
            "size": max(0, int(f.get("size") or 0)),
            "sha1": str(f.get("sha1") or "").strip().upper(),
            "pickcode": str(f.get("pickcode") or "").strip(),
            "mtime": max(0, int(f.get("mtime") or f.get("utime") or 0)),
            "path": full_cloud,
        })

    snap = P115TreeSnapshot(
        user_id=str(user_id or ""),
        scan_cid=scan_s,
        scan_path=scan_path,
        out_cid=scan_s,
        out_path=scan_path,
        dirs=dirs_out,
        files=files_out,
        out_dirs=list(dirs_out),
        created_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        files_reported_count=len(files_out),
    )
    return snap, scan_ancestors


def _dirty_hits_in_slice(payload: Mapping[str, Any], snap: P115TreeSnapshot) -> int:
    """返回快照 payload 的待对账目录与切片范围（扫描根及其全部后代目录）的交集大小；整树待重建返回 -1。"""
    if payload.get("needs_full_rebuild"):
        return -1
    dirty = {str(c) for c in (payload.get("dirty_cids") or []) if c}
    if not dirty:
        return 0
    in_scope = {str(d.get("cid") or "") for d in (snap.dirs or [])}
    return len(dirty & in_scope)


def stage_memory_tree_cache(
    drive_svc: Any,
    scan_cid: str,
    *,
    user_id: str = "",
) -> Optional[bytes]:
    """
    在 Web 进程创建预览作业前（不持 SQLite 写锁），若 DriveService.subtree_cache 已有覆盖 scan_cid
    且尚未过期的内存子树（含永久缓存、自定义长效缓存和默认 15 分钟缓存），立即切片并序列化为 gzip 字节。
    """
    if drive_svc is None or not getattr(drive_svc, "subtree_cache", None):
        return None
    scan_s = str(scan_cid or "").strip()
    if not scan_s or scan_s == "0":
        return None
    try:
        tree = drive_svc.subtree_cache.find_tree(scan_s)
        if tree is None:
            return None
        # P1-5：扫描范围内存在待对账目录（或整树待重建）时拒绝复用，交由预览作业实时扫描
        dirty_fn = getattr(tree, "is_dirty_within", None)
        if dirty_fn is not None and dirty_fn(scan_s):
            return None
        disk_dict = tree.to_disk_dict()
        sliced = slice_tree_snapshot_from_subtree(disk_dict, scan_s, user_id=user_id)
        if sliced is None:
            return None
        snap, anc = sliced
        ttl_f = float(getattr(tree, "ttl", 0.0) or 0.0)
        rem_f = float(tree.remaining_ttl()) if ttl_f > 0.0 else 0.0
        age_f = max(0.0, time.monotonic() - float(getattr(tree, "built_at", time.monotonic())))
        now_wall = time.time()
        envelope = {
            "v": 1,
            "source": "memory_subtree",
            "user_id": str(user_id or ""),
            "scan_cid": scan_s,
            "cache_root_cid": str(tree.root_cid),
            "cache_root_name": str(tree.root_name or ""),
            "is_permanent": ttl_f <= 0.0,
            "ttl_sec": ttl_f,
            "age_sec": round(age_f, 1),
            "expires_at": 0.0 if ttl_f <= 0.0 else (now_wall + rem_f),
            "ancestors": [[c, n] for c, n in anc],
            "snapshot": {
                "schema_version": snap.schema_version,
                "created_at": snap.created_at,
                "user_id": snap.user_id,
                "scan_cid": snap.scan_cid,
                "scan_path": snap.scan_path,
                "out_cid": snap.out_cid,
                "out_path": snap.out_path,
                "dirs": snap.dirs,
                "files": snap.files,
                "files_reported_count": snap.files_reported_count,
            },
        }
        raw = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return gzip.compress(raw, compresslevel=1)
    except Exception:
        return None


def write_staged_tree_cache(job_dir: Path, gz_bytes: Optional[bytes]) -> Optional[Path]:
    """将预压缩的内存子树缓存原子写入 job_dir/cached_tree.json.gz。"""
    if not gz_bytes:
        return None
    job_dir.mkdir(parents=True, exist_ok=True)
    target = job_dir / STAGED_TREE_FILENAME
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(gz_bytes)
        os.replace(tmp, target)
        return target
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return None


def _load_staged_file(
    staged_path: Path,
    scan_cid: str,
    user_id: str,
) -> Optional[tuple[P115TreeSnapshot, list[tuple[str, str]], dict[str, Any]]]:
    if not staged_path.is_file():
        return None
    try:
        env = json.loads(gzip.decompress(staged_path.read_bytes()).decode("utf-8"))
        if not isinstance(env, dict) or str(env.get("scan_cid") or "") != str(scan_cid):
            return None
        env_uid = str(env.get("user_id") or "").strip()
        if env_uid and user_id and env_uid != user_id:
            return None
        is_perm = bool(env.get("is_permanent"))
        exp_at = float(env.get("expires_at") or 0.0)
        now_wall = time.time()
        if not is_perm and exp_at > 0.0 and now_wall > exp_at:
            return None
        raw = env.get("snapshot") or {}
        dirs_l = list(raw.get("dirs") or [])
        files_l = list(raw.get("files") or [])
        snap = P115TreeSnapshot(
            user_id=str(user_id or raw.get("user_id") or ""),
            scan_cid=str(raw.get("scan_cid") or scan_cid),
            scan_path=str(raw.get("scan_path") or ""),
            out_cid=str(raw.get("out_cid") or scan_cid),
            out_path=str(raw.get("out_path") or raw.get("scan_path") or ""),
            dirs=dirs_l,
            files=files_l,
            out_dirs=list(dirs_l),
            created_at=str(raw.get("created_at") or ""),
            files_reported_count=int(raw.get("files_reported_count") or len(files_l)),
            schema_version=int(raw.get("schema_version") or 1),
        )
        anc = [(str(pair[0]), str(pair[1])) for pair in (env.get("ancestors") or []) if len(pair) >= 2]
        meta = {
            "source": "memory_subtree",
            "is_permanent": is_perm,
            "cache_root_cid": str(env.get("cache_root_cid") or scan_cid),
            "cache_root_name": str(env.get("cache_root_name") or ""),
            "age_sec": float(env.get("age_sec") or 0.0),
            "remaining_sec": 0.0 if is_perm else max(0.0, exp_at - now_wall),
        }
        return snap, anc, meta
    except Exception:
        return None


def try_load_cached_tree_snapshot(
    cfg: HubConfig,
    scan_cid: str,
    *,
    ancestors: Optional[Sequence[tuple[str, str]]] = None,
    user_id: str = "",
    job_dir: Optional[Path] = None,
    emit: Optional[Callable[[str], None]] = None,
) -> Optional[tuple[P115TreeSnapshot, list[tuple[str, str]], dict[str, Any]]]:
    """
    尝试 0 请求从本地有效缓存加载 scan_cid 的完整 P115TreeSnapshot：
      1) 优先读取 job_dir/cached_tree.json.gz（Web 进程未过期内存子树切片，含 15 分钟普通缓存与永久缓存）；
      2) 其次按「当前目录 -> 由近到远祖先目录」查询 data/dir_cache/ 中的永久(0)或未过期长效(>=1h)磁盘快照；
      3) 命中返回 (P115TreeSnapshot, ancestors, cache_meta)；未命中或已过期返回 None。
    """
    scan_s = str(scan_cid or "").strip()
    if not scan_s or scan_s == "0":
        return None

    # 1) 优先命中 Web 进程预存的未过期内存子树切片
    if job_dir is not None:
        staged = _load_staged_file(job_dir / STAGED_TREE_FILENAME, scan_s, user_id)
        if staged is not None:
            snap, anc, meta = staged
            if emit:
                mode_lbl = "永久缓存" if meta["is_permanent"] else f"未过期缓存(剩余 {_fmt_duration(meta['remaining_sec'])})"
                root_hint = f"，复用根={meta['cache_root_name']}" if meta["cache_root_cid"] != scan_s and meta["cache_root_name"] else ""
                emit(
                    f"[目录树缓存命中] 0 请求复用{mode_lbl} (/{snap.scan_path}{root_hint}) | "
                    f"目录 {len(snap.dirs)} | 文件 {len(snap.files)}"
                )
            return snap, anc, meta

    # 2) 检索当前目录及所有祖先目录的永久/长效磁盘快照（data/dir_cache/*.json.gz）
    #    P1-8：多个候选同时命中时，优先选用最新（age_sec 最小）的快照，避免陈旧子快照盖过更新的父快照
    anc_list = [(str(c).strip(), str(n).strip()) for c, n in (ancestors or ()) if str(c).strip()]
    anc_nodes = [{"cid": c, "name": n} for c, n in anc_list]

    cand_cids: list[str] = [scan_s]
    for c, _ in reversed(anc_list):
        if c and c != "0" and c not in cand_cids:
            cand_cids.append(c)

    policies = DirCachePolicyStore(lambda: cfg)
    best_pick: Optional[tuple[float, int, P115TreeSnapshot, list[tuple[str, str]], dict[str, Any]]] = None
    for idx_c, cand_cid in enumerate(cand_cids):
        sub_nodes: list[dict[str, str]] = []
        for nd in anc_nodes:
            if nd["cid"] == cand_cid:
                break
            sub_nodes.append(nd)
        pol = policies.resolve("115", cand_cid, sub_nodes if sub_nodes else None, default_ttl=900)
        if not DirCachePolicyStore.should_persist_disk(int(pol["effective_ttl"]), str(pol["source"])):
            continue
        hit = policies.load_disk_snapshot("115", cand_cid, effective_ttl=int(pol["effective_ttl"]))
        if hit is None:
            continue
        payload, age_sec = hit
        if best_pick is not None and float(age_sec) >= best_pick[0]:
            continue
        sliced = slice_tree_snapshot_from_subtree(payload, scan_s, user_id=user_id)
        if sliced is None:
            continue
        snap, resolved_anc = sliced
        # P1-5：该磁盘快照在本次扫描范围内存在待对账目录（写后尚未对账完成）-> 拒绝复用，走实时扫描
        d_hits = _dirty_hits_in_slice(payload, snap)
        if d_hits != 0:
            if emit:
                why = "整树待后台重建" if d_hits < 0 else f"扫描范围内有 {d_hits} 个目录待对账"
                emit(f"[目录树缓存跳过] 缓存树（根={cand_cid}）{why}，为保证正确性改走实时扫描")
            continue
        is_perm = bool(pol["is_permanent"])
        eff_ttl = int(pol["effective_ttl"])
        rem_sec = 0.0 if is_perm else max(0.0, float(eff_ttl) - float(age_sec))
        root_nm = str((payload.get("root_info") or {}).get("name") or "")
        meta = {
            "source": "disk_cache",
            "is_permanent": is_perm,
            "cache_root_cid": cand_cid,
            "cache_root_name": root_nm,
            "age_sec": round(float(age_sec), 1),
            "remaining_sec": round(rem_sec, 1),
        }
        best_pick = (float(age_sec), idx_c, snap, resolved_anc, meta)

    if best_pick is not None:
        age_sec, idx_c, snap, resolved_anc, meta = best_pick
        if emit:
            mode_lbl = (
                f"永久磁盘缓存(缓存于 {_fmt_duration(age_sec)}前)"
                if meta["is_permanent"]
                else f"长效磁盘缓存(剩余 {_fmt_duration(meta['remaining_sec'])})"
            )
            root_hint = f"，切片自祖先={meta['cache_root_name']}" if idx_c > 0 and meta["cache_root_name"] else ""
            emit(
                f"[目录树缓存命中] 0 请求复用{mode_lbl} (/{snap.scan_path}{root_hint}) | "
                f"目录 {len(snap.dirs)} | 文件 {len(snap.files)}"
            )
        return snap, resolved_anc, meta

    return None


__all__ = [
    "STAGED_TREE_FILENAME",
    "slice_tree_snapshot_from_subtree",
    "stage_memory_tree_cache",
    "write_staged_tree_cache",
    "try_load_cached_tree_snapshot",
]
