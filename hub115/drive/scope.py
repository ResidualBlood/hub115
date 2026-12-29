# -*- coding: utf-8 -*-
"""
Emby 映射受控范围判定、映射根保护与本地 STRM 删除影响评估（全程 0 次 115 API 请求）。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Optional

from api115.utils import extract_file_ext

from ..core.config import HubConfig, MappingCfg
from ..core.db import load_mapping_row
from ..sync.remote import dir_parts_excluded, peek_tree_cache_meta


@dataclass(frozen=True, slots=True)
class MappingScopeInfo:
    name: str
    label: str
    enabled: bool
    cloud_cid: str
    cloud_path: str
    db_id: Optional[int]
    has_baseline: bool


def _norm_cloud_path(p: str) -> str:
    s = str(p or "").strip().replace("\\", "/")
    s = "/" + s.strip("/") if s.strip("/") else "/"
    return s


def load_mapping_scopes(conn: Optional[sqlite3.Connection], cfg: HubConfig) -> list[MappingScopeInfo]:
    """收集全部配置映射的云端根 cid / 路径与基线就绪状态（0 次 115 API）。"""
    out: list[MappingScopeInfo] = []
    for m in cfg.mappings:
        db_m = load_mapping_row(conn, m.name) if conn is not None else None
        cid = db_m.cloud_cid if db_m is not None and db_m.cloud_cid else ""
        cpath = db_m.cloud_path if db_m is not None and db_m.cloud_path else ""
        has_base = False
        if db_m is not None and cid:
            has_base = True
        if not cid:
            meta = peek_tree_cache_meta(cfg, m.name)
            if meta and meta.get("scan_cid"):
                cid = str(meta["scan_cid"])
                has_base = True
        if not cid:
            raw_c = str(m.cloud or "").strip()
            if raw_c.isdigit():
                cid = raw_c
        if not cpath:
            raw_c = str(m.cloud or "").strip()
            if raw_c.startswith("/"):
                cpath = raw_c.strip("/")
        out.append(
            MappingScopeInfo(
                name=m.name,
                label=m.display_name,
                enabled=bool(m.enabled),
                cloud_cid=str(cid),
                cloud_path=_norm_cloud_path(cpath) if cpath else "",
                db_id=db_m.id if db_m is not None else None,
                has_baseline=has_base,
            )
        )
    return out


def resolve_dir_scope(
    scopes: Sequence[MappingScopeInfo],
    cfg: HubConfig,
    cid: str,
    path_nodes: Sequence[Mapping[str, str]],
) -> dict[str, Any]:
    """
    依据 115 返回的完整面包屑 path_nodes 与已启用映射根，判断某目录是否受 Emby 实时监控（0 API）。
    返回 {controlled, mapping, label, excluded, is_root, has_baseline, rel_parts}。
    """
    enabled_by_cid = {s.cloud_cid: s for s in scopes if s.enabled and s.cloud_cid}
    cid_s = str(cid or "0").strip() or "0"
    nodes = [{"cid": str(n.get("cid") or ""), "name": str(n.get("name") or "")} for n in path_nodes if n.get("cid")]

    for idx, node in enumerate(nodes):
        hit = enabled_by_cid.get(node["cid"])
        if hit is not None:
            rel_parts = [n["name"] for n in nodes[idx + 1 :]]
            excl = dir_parts_excluded(rel_parts, cfg)
            return {
                "controlled": not excl,
                "mapping": hit.name,
                "label": hit.label,
                "excluded": excl,
                "is_root": idx == len(nodes) - 1 and cid_s == hit.cloud_cid,
                "has_baseline": hit.has_baseline,
                "rel_parts": rel_parts,
            }

    hit_direct = enabled_by_cid.get(cid_s)
    if hit_direct is not None:
        return {
            "controlled": True,
            "mapping": hit_direct.name,
            "label": hit_direct.label,
            "excluded": False,
            "is_root": True,
            "has_baseline": hit_direct.has_baseline,
            "rel_parts": [],
        }

    return {
        "controlled": False,
        "mapping": "",
        "label": "",
        "excluded": False,
        "is_root": False,
        "has_baseline": False,
        "rel_parts": [],
    }


def check_protected_node(
    scopes: Sequence[MappingScopeInfo],
    *,
    cid: str,
    full_path: str = "",
    is_dir: bool = True,
) -> Optional[str]:
    """
    硬锁校验：禁止删除、移动或重命名任何已启用 Emby 映射的根目录或其祖先目录。
    若命中保护返回中文原因，否则返回 None。
    """
    if not is_dir:
        return None
    cid_s = str(cid or "").strip()
    if cid_s == "0":
        return "不能操作网盘根目录"
    norm_p = _norm_cloud_path(full_path) if full_path else ""
    prefix = (norm_p.rstrip("/") + "/") if norm_p and norm_p != "/" else ""

    for s in scopes:
        if not s.enabled:
            continue
        if s.cloud_cid and cid_s == s.cloud_cid:
            return f"该目录是已启用 Emby 映射「{s.label}」的根目录，请先在 STRM 同步中停用该映射后再操作"
        if prefix and s.cloud_path and s.cloud_path != "/":
            if s.cloud_path == norm_p or s.cloud_path.startswith(prefix):
                return f"该目录包含已启用 Emby 映射「{s.label}」，请先停用该映射后再操作"
    return None


def decorate_page_items(
    scopes: Sequence[MappingScopeInfo],
    cfg: HubConfig,
    parent_cid: str,
    path_nodes: Sequence[Mapping[str, str]],
    items: Sequence[Mapping[str, Any]],
    *,
    is_search: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """为当前页条目附带 Emby 受控标记（ctrl: root|in|-）、锁定状态与扩展名。"""
    dir_scope = resolve_dir_scope(scopes, cfg, parent_cid, path_nodes)
    enabled_root_cids = {s.cloud_cid: s for s in scopes if s.enabled and s.cloud_cid}
    base_path = "/" + "/".join(str(n.get("name") or "") for n in path_nodes if n.get("name"))
    if base_path == "/":
        base_path = ""

    out: list[dict[str, Any]] = []
    rel_scope_cache: dict[str, dict[str, Any]] = {}
    for it in items:
        fid = str(it.get("id") or "")
        name = str(it.get("name") or "")
        is_dir = bool(it.get("is_dir"))
        eff_pid = str(it.get("parent_id") or parent_cid or "0")
        raw_rel = it.get("rel_nodes")
        rel_nodes = (
            [{"cid": str(n.get("cid") or ""), "name": str(n.get("name") or "")} for n in raw_rel if n.get("name")]
            if isinstance(raw_rel, Sequence) and not isinstance(raw_rel, (str, bytes))
            else None
        )
        # 搜索/筛选结果条目位于任意深度子树：仅在拥有可信 rel_nodes（0-API 子树命中）时拼精确路径与精确 ctrl，否则不拼假路径
        if rel_nodes is not None:
            rel_base = "/" + "/".join(
                [*(str(n.get("name") or "") for n in path_nodes if n.get("name")), *(n["name"] for n in rel_nodes)]
            )
            item_path = f"{rel_base.rstrip('/')}/{name}" if name else rel_base
        else:
            item_path = "" if is_search else (f"{base_path}/{name}" if name else base_path)
        lock_reason = check_protected_node(scopes, cid=fid, full_path=item_path, is_dir=is_dir)
        if is_dir and fid in enabled_root_cids:
            ctrl = "root"
        elif is_search and rel_nodes is not None:
            if eff_pid not in rel_scope_cache:
                eff_nodes = [*path_nodes, *rel_nodes]
                rel_scope_cache[eff_pid] = resolve_dir_scope(scopes, cfg, eff_pid, eff_nodes)
            item_sc = rel_scope_cache[eff_pid]
            if item_sc["controlled"]:
                ctrl = "in"
                if is_dir and dir_parts_excluded([*item_sc["rel_parts"], name], cfg):
                    ctrl = "-"
            else:
                ctrl = "-"
        elif dir_scope["controlled"]:
            ctrl = "in"
            if not is_search and is_dir and dir_parts_excluded([*dir_scope["rel_parts"], name], cfg):
                ctrl = "-"
        else:
            ctrl = "-"
        row: dict[str, Any] = {
            "id": fid,
            "parent_id": eff_pid,
            "name": name,
            "is_dir": is_dir,
            "size": int(it.get("size") or 0),
            "mtime": int(it.get("mtime") or 0),
            "ext": "" if is_dir else extract_file_ext(name).lower(),
            "pickcode": str(it.get("pickcode") or ""),
            "sha1": str(it.get("sha1") or ""),
            "ctrl": ctrl,
            "is_top": 1 if int(it.get("is_top") or 0) else 0,
            "locked": bool(lock_reason),
            "lock_reason": lock_reason or "",
        }
        if "is_star" in it and it.get("is_star") is not None:
            row["is_star"] = 1 if int(it["is_star"]) else 0
        if int(it.get("star_time") or 0) > 0:
            row["star_time"] = int(it["star_time"])
        if rel_nodes is not None:
            row["rel_nodes"] = rel_nodes
        if is_dir and it.get("size_ready"):
            row["size_ready"] = True
            row["file_count"] = int(it.get("file_count") or 0)
            row["folder_count"] = int(it.get("folder_count") or 0)
        out.append(row)
    return dir_scope, out


def preview_delete_impact(
    conn: Optional[sqlite3.Connection],
    cfg: HubConfig,
    scopes: Sequence[MappingScopeInfo],
    items: Sequence[Mapping[str, Any]],
    from_cid: str,
    path_nodes: Sequence[Mapping[str, str]],
    *,
    path_by_pid: Optional[Mapping[str, Sequence[Mapping[str, str]]]] = None,
) -> dict[str, Any]:
    """
    0 API 预估删除/移出操作将同步移除多少个本地 STRM 文件，按每个条目真实 parent_id 逐项检查根保护与受控范围。
    """
    default_scope = resolve_dir_scope(scopes, cfg, from_cid, path_nodes)
    scope_by_name = {s.name: s for s in scopes}

    blocked: list[dict[str, str]] = []
    by_mapping: dict[str, int] = {}
    total_strm = 0
    mapping_totals: dict[str, int] = {}

    for it in items:
        fid = str(it.get("id") or "")
        name = str(it.get("name") or "")
        is_dir = bool(it.get("is_dir"))
        eff_pid = str(it.get("parent_id") or from_cid or "0")
        p_nodes = (path_by_pid.get(eff_pid) if path_by_pid is not None and eff_pid in path_by_pid else path_nodes) or ()
        base_p = "/" + "/".join(str(n.get("name") or "") for n in p_nodes if n.get("name"))
        item_path = (base_p.rstrip("/") + "/" + name) if base_p != "/" else ("/" + name)

        lock_r = check_protected_node(scopes, cid=fid, full_path=item_path, is_dir=is_dir)
        if lock_r:
            blocked.append({"fid": fid, "name": name, "reason": lock_r})
            continue

        item_scope = resolve_dir_scope(scopes, cfg, eff_pid, p_nodes)
        if not item_scope["controlled"] or conn is None:
            continue
        mname = item_scope["mapping"]
        ms = scope_by_name.get(mname)
        if ms is None or ms.db_id is None:
            continue

        cnt = 0
        try:
            if not is_dir:
                row = conn.execute(
                    "SELECT COUNT(*) FROM master_files WHERE mapping_id = ? AND fid = ? "
                    "AND file_type = 'video' AND state IN ('synced', 'legacy')",
                    (ms.db_id, fid),
                ).fetchone()
                cnt = int(row[0] or 0) if row else 0
            else:
                # 使用递归 CTE 沿 master_dirs(parent_cid) 索引统计整棵子树受管视频数，零低估
                row = conn.execute(
                    "WITH RECURSIVE sub(cid) AS ("
                    "  SELECT ? "
                    "  UNION ALL "
                    "  SELECT d.cid FROM master_dirs d JOIN sub s ON d.parent_cid = s.cid WHERE d.mapping_id = ?"
                    ") "
                    "SELECT COUNT(*) FROM master_files "
                    "WHERE mapping_id = ? AND file_type = 'video' AND state IN ('synced', 'legacy') "
                    "AND parent_cid IN (SELECT cid FROM sub)",
                    (fid, ms.db_id, ms.db_id),
                ).fetchone()
                cnt = int(row[0] or 0) if row else 0
        except sqlite3.OperationalError:
            cnt = 0

        if cnt > 0:
            by_mapping[mname] = by_mapping.get(mname, 0) + cnt
            total_strm += cnt
            if mname not in mapping_totals:
                try:
                    trow = conn.execute(
                        "SELECT COUNT(*) FROM master_files WHERE mapping_id = ? AND file_type = 'video' "
                        "AND state IN ('synced', 'legacy')",
                        (ms.db_id,),
                    ).fetchone()
                    mapping_totals[mname] = int(trow[0] or 0) if trow else 0
                except sqlite3.OperationalError:
                    mapping_totals[mname] = 0

    need_typed = False
    if total_strm > cfg.safety.max_delete_count:
        need_typed = True
    else:
        for mname, cnt in by_mapping.items():
            tot_m = mapping_totals.get(mname, 0)
            if tot_m >= 20 and (cnt / tot_m) > cfg.safety.max_delete_ratio:
                need_typed = True
                break

    return {
        "blocked": blocked,
        "local": {"strm": total_strm, "by_mapping": by_mapping},
        "need_typed": need_typed,
        "scope": default_scope,
    }


__all__ = [
    "MappingScopeInfo",
    "load_mapping_scopes",
    "resolve_dir_scope",
    "check_protected_node",
    "decorate_page_items",
    "preview_delete_impact",
]
