# -*- coding: utf-8 -*-
"""
hub115 配置迁移 ID 重映射与跨机路径前缀映射（remap.py）：
  - 新 ID 严格大于全库及历史缓存中出现过的最大 ID（绝不复用已删除 ID，防读取旧云盘缓存或继承旧任务历史）；
  - 完整重映射 backup_rules 端点、dir_cache_policies / drive_pins provider 前缀与 emby_users.assigned_account_id；
  - 跨操作系统（Windows <-> Linux）本地路径最长前缀替换，自动探测需要替换的全部本地路径。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from ..core.config import HubConfig

_WIN_ABS_RE = re.compile(r"^[a-zA-Z]:[\\/]|^\\\\")
_PROV_ID_RE = re.compile(r"^(gd|p115|local|smb|sftp):(\d+)(_page)?$")


@dataclass(slots=True)
class PathRule:
    src_prefix: str
    dst_prefix: str


@dataclass(slots=True)
class IdMaps:
    gd: dict[int, int] = field(default_factory=dict)
    p115: dict[int, int] = field(default_factory=dict)
    mount: dict[int, int] = field(default_factory=dict)
    account: dict[int, int] = field(default_factory=dict)
    gd_names: dict[int, str] = field(default_factory=dict)
    p115_names: dict[int, str] = field(default_factory=dict)
    mount_names: dict[int, str] = field(default_factory=dict)
    mount_kinds: dict[int, str] = field(default_factory=dict)


def is_windows_path(p: str) -> bool:
    return bool(_WIN_ABS_RE.match(str(p or "").strip()))


def is_posix_abs_path(p: str) -> bool:
    s = str(p or "").strip()
    return s.startswith("/") and not s.startswith("//")


def current_os_family() -> str:
    return "windows" if os.name == "nt" else "posix"


def path_os_family(p: str) -> str:
    if is_windows_path(p):
        return "windows"
    if is_posix_abs_path(p):
        return "posix"
    return ""


def _norm_prefix_for_match(p: str, *, case_insensitive: bool) -> str:
    s = str(p or "").strip().replace("\\", "/")
    while len(s) > 1 and s.endswith("/"):
        if len(s) == 3 and s[1] == ":" and s[2] == "/":
            break
        s = s[:-1]
    return s.lower() if case_insensitive else s


def map_path(path: str, rules: Sequence[PathRule], *, target_os: Optional[str] = None) -> str:
    """按最长前缀匹配替换本地路径；未命中规则时原样返回。"""
    raw = str(path or "").strip()
    if not raw or not rules:
        return raw
    tgt_os = target_os or current_os_family()
    win_src = is_windows_path(raw)
    norm_raw = _norm_prefix_for_match(raw, case_insensitive=win_src)

    # 按规范化源前缀长度降序，保证最长前缀优先
    scored: list[tuple[int, PathRule, str]] = []
    for r in rules:
        sp = str(r.src_prefix or "").strip()
        dp = str(r.dst_prefix or "").strip()
        if not sp or not dp:
            continue
        np = _norm_prefix_for_match(sp, case_insensitive=win_src or is_windows_path(sp))
        scored.append((len(np), r, np))
    scored.sort(key=lambda x: x[0], reverse=True)

    raw_slash = raw.replace("\\", "/")
    for _, rule, norm_sp in scored:
        cmp_raw = raw_slash.lower() if (win_src or is_windows_path(rule.src_prefix)) else raw_slash
        if cmp_raw == norm_sp:
            rest = ""
        elif norm_sp == "/":
            if not raw_slash.startswith("/"):
                continue
            rest = raw_slash[1:]
        elif norm_sp.endswith("/"):
            if not cmp_raw.startswith(norm_sp):
                continue
            rest = raw_slash[len(norm_sp) :]
        elif cmp_raw.startswith(norm_sp + "/"):
            rest = raw_slash[len(norm_sp) + 1 :]
        else:
            continue

        dst = str(rule.dst_prefix).strip().replace("\\", "/")
        if len(dst) > 1 and dst.endswith("/") and not (len(dst) == 3 and dst[1] == ":"):
            dst = dst.rstrip("/")
        if not rest:
            joined = dst
        elif dst == "/" or (len(dst) == 3 and dst[1] == ":" and dst[2] == "/"):
            joined = dst + rest
        else:
            joined = dst + "/" + rest
        if tgt_os == "windows" and is_windows_path(joined):
            return joined.replace("/", "\\")
        return joined

    return raw


def parse_path_rules(raw_rules: Any) -> list[PathRule]:
    out: list[PathRule] = []
    if isinstance(raw_rules, Mapping):
        for k, v in raw_rules.items():
            ks, vs = str(k or "").strip(), str(v or "").strip()
            if ks and vs:
                out.append(PathRule(ks, vs))
    elif isinstance(raw_rules, (list, tuple)):
        for it in raw_rules:
            if isinstance(it, PathRule):
                if it.src_prefix.strip() and it.dst_prefix.strip():
                    out.append(PathRule(it.src_prefix.strip(), it.dst_prefix.strip()))
            elif isinstance(it, Mapping):
                ks = str(it.get("from") or it.get("src") or it.get("src_prefix") or "").strip()
                vs = str(it.get("to") or it.get("dst") or it.get("dst_prefix") or "").strip()
                if ks and vs:
                    out.append(PathRule(ks, vs))
    return out


def extract_local_paths(payload: Mapping[str, Any], modules: Sequence[str]) -> list[dict[str, str]]:
    """从载荷中提取全部需要核对/前缀替换的本机绝对路径（供预览向导自动生成替换表）。"""
    mod_set = set(modules)
    found: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(source: str, path_val: Any) -> None:
        p = str(path_val or "").strip()
        if not p:
            return
        key = (source, p)
        if key not in seen:
            seen.add(key)
            found.append({"source": source, "path": p, "os_family": path_os_family(p)})

    cfg = payload.get("config") or {}
    if "mappings" in mod_set:
        for m in cfg.get("mappings") or []:
            if isinstance(m, Mapping):
                _add(f"映射:{m.get('name') or ''}", m.get("local_root"))

    tables = payload.get("tables") or {}
    if "storage_mounts" in mod_set:
        for mt in tables.get("storage_mounts") or []:
            if isinstance(mt, Mapping) and str(mt.get("kind") or "") == "local":
                _add(f"本地挂载:{mt.get('name') or ''}", mt.get("root_path"))

    if "backup_rules" in mod_set:
        for r in tables.get("backup_rules") or []:
            if not isinstance(r, Mapping):
                continue
            opts = r.get("options") if isinstance(r.get("options"), Mapping) else {}
            for role in ("src_endpoint", "dst_endpoint"):
                ep = opts.get(role)
                if isinstance(ep, Mapping) and str(ep.get("kind") or "") == "local" and int(ep.get("mount_id") or 0) <= 0:
                    _add(f"备份规则:{r.get('name') or ''}", ep.get("path") or ep.get("id"))
    return found


def remap_endpoint(
    ep: Mapping[str, Any],
    maps: IdMaps,
    path_rules: Sequence[PathRule] = (),
    *,
    existing_gd: Mapping[int, str] = (),
    existing_p115: Mapping[int, str] = (),
    existing_mounts: Mapping[int, tuple[str, str]] = (),
    allow_existing_fallback: bool = False,
) -> tuple[Optional[dict[str, Any]], str]:
    """
    重映射备份规则端点中的外键 ID 与本地路径。
    跨机导入时 allow_existing_fallback=False，绝不把缺失依赖错绑到本机恰好同号的无关云盘/挂载；
    仅本机快照恢复时允许 allow_existing_fallback=True。
    """
    if not isinstance(ep, Mapping):
        return None, "端点结构缺失"
    out = dict(ep)
    kind = str(out.get("kind") or "").strip().lower()

    if kind == "gdrive":
        old_id = int(out.get("drive_id") or 0)
        new_id = maps.gd.get(old_id)
        if new_id is None:
            if allow_existing_fallback and old_id > 0 and old_id in existing_gd:
                new_id = old_id
            else:
                return None, f"缺少所依赖的 Google Drive 云盘 (原 ID={old_id})"
        out["drive_id"] = int(new_id)
        nm = maps.gd_names.get(new_id) or (existing_gd.get(new_id) if allow_existing_fallback else None)
        if nm:
            out["drive_name"] = nm
        return out, ""

    if kind == "115":
        old_aid = int(out.get("account_id") or 0)
        if old_aid > 0:
            new_aid = maps.p115.get(old_aid)
            if new_aid is None:
                if allow_existing_fallback and old_aid in existing_p115:
                    new_aid = old_aid
                else:
                    return None, f"缺少所依赖的 115 副号 (原 ID={old_aid})"
            out["account_id"] = int(new_aid)
            nm = maps.p115_names.get(new_aid) or (existing_p115.get(new_aid) if allow_existing_fallback else None)
            if nm:
                out["account_name"] = nm
                out["drive_name"] = nm
        return out, ""

    if kind in ("smb", "sftp") or (kind == "local" and int(out.get("mount_id") or 0) > 0):
        old_mid = int(out.get("mount_id") or 0)
        new_mid = maps.mount.get(old_mid)
        if new_mid is None:
            if allow_existing_fallback and old_mid > 0 and old_mid in existing_mounts:
                new_mid = old_mid
            else:
                return None, f"缺少所依赖的存储挂载 (原 ID={old_mid})"
        out["mount_id"] = int(new_mid)
        nm = maps.mount_names.get(new_mid) or (existing_mounts[new_mid][0] if (allow_existing_fallback and new_mid in existing_mounts) else "")
        if nm:
            out["mount_name"] = nm
            out["drive_name"] = nm
        return out, ""

    if kind == "local":
        raw_p = str(out.get("path") or out.get("id") or "").strip()
        mapped = map_path(raw_p, path_rules)
        out["path"] = mapped
        out["id"] = mapped
        return out, ""

    return None, f"不支持的端点类型: {kind!r}"


def remap_provider(
    provider: str,
    maps: IdMaps,
    *,
    existing_gd: Mapping[int, str] = (),
    existing_p115: Mapping[int, str] = (),
    existing_mounts: Mapping[int, tuple[str, str]] = (),
    allow_existing_fallback: bool = False,
) -> Optional[str]:
    """重映射 dir_cache_policies / drive_pins 的 provider 字符串；依赖缺失时返回 None。"""
    p = str(provider or "").strip()
    if p == "115":
        return "115"
    m = _PROV_ID_RE.match(p)
    if not m:
        return None
    prefix, old_s, suffix = m.group(1), m.group(2), m.group(3) or ""
    old_id = int(old_s)
    if prefix == "gd":
        new_id = maps.gd.get(old_id)
        if new_id is None and allow_existing_fallback:
            new_id = old_id if old_id in existing_gd else None
        return f"gd:{new_id}{suffix}" if new_id is not None else None
    if prefix == "p115":
        new_id = maps.p115.get(old_id)
        if new_id is None and allow_existing_fallback:
            new_id = old_id if old_id in existing_p115 else None
        return f"p115:{new_id}{suffix}" if new_id is not None else None
    if prefix in ("local", "smb", "sftp"):
        if suffix:
            return None
        new_id = maps.mount.get(old_id)
        if new_id is None and allow_existing_fallback:
            new_id = old_id if old_id in existing_mounts else None
        if new_id is None:
            return None
        mk = maps.mount_kinds.get(new_id) or (existing_mounts[new_id][1] if (allow_existing_fallback and new_id in existing_mounts) else prefix)
        return f"{mk}:{new_id}"
    return None


def _max_int(conn: sqlite3.Connection, sql: str) -> int:
    try:
        row = conn.execute(sql).fetchone()
        return int(row[0] or 0) if row is not None else 0
    except sqlite3.Error:
        return 0


def _scan_dir_cache_max_ids(cache_dir: Path) -> tuple[int, int]:
    """扫描 data/dir_cache/*.idx.json 中历史出现过的 gd / p115 最大 ID，避免新云盘撞到旧缓存。"""
    max_gd = 0
    max_p115 = 0
    if not cache_dir.is_dir():
        return 0, 0
    try:
        for p in cache_dir.glob("*.idx.json"):
            try:
                obj = json.loads(p.read_text(encoding="utf-8"))
                prov = str(obj.get("provider") or "")
                m = _PROV_ID_RE.match(prov)
                if not m:
                    continue
                k, num = m.group(1), int(m.group(2))
                if k == "gd":
                    max_gd = max(max_gd, num)
                elif k == "p115":
                    max_p115 = max(max_p115, num)
            except Exception:
                continue
    except OSError:
        pass
    return max_gd, max_p115


def _scan_provider_max_ids(conn: sqlite3.Connection) -> tuple[int, int, int]:
    """从 dir_cache_policies 与 drive_pins 扫出历史出现过的 gd / p115 / mount 最大 ID。"""
    max_gd = 0
    max_p115 = 0
    max_mount = 0
    for tbl in ("dir_cache_policies", "drive_pins"):
        try:
            for (prov,) in conn.execute(f"SELECT DISTINCT provider FROM {tbl}"):
                m = _PROV_ID_RE.match(str(prov or ""))
                if not m:
                    continue
                k, num = m.group(1), int(m.group(2))
                if k == "gd":
                    max_gd = max(max_gd, num)
                elif k == "p115":
                    max_p115 = max(max_p115, num)
                elif k in ("local", "smb", "sftp"):
                    max_mount = max(max_mount, num)
        except sqlite3.Error:
            continue
    return max_gd, max_p115, max_mount


def compute_next_safe_ids(conn: sqlite3.Connection, cfg: HubConfig) -> dict[str, int]:
    """
    计算各配置表严格递增的新起始 ID（大于所有现存行与历史外键/缓存记录中的最大 ID），
    杜绝 SQLite 复用已删行的自增 ID 造成旧缓存串号或旧任务历史错挂。
    """
    dc_gd, dc_p115 = _scan_dir_cache_max_ids(cfg.db_path.parent / "dir_cache")
    pr_gd, pr_p115, pr_mt = _scan_provider_max_ids(conn)

    gd_max = max(
        _max_int(conn, "SELECT MAX(id) FROM cloud_drives"),
        _max_int(conn, "SELECT MAX(drive_id) FROM rapid_jobs WHERE drive_id IS NOT NULL"),
        _max_int(conn, "SELECT MAX(drive_id) FROM backup_rules WHERE drive_id IS NOT NULL"),
        dc_gd,
        pr_gd,
    )
    p115_max = max(
        _max_int(conn, "SELECT MAX(id) FROM p115_accounts"),
        dc_p115,
        pr_p115,
    )
    mount_max = max(
        _max_int(conn, "SELECT MAX(id) FROM storage_mounts"),
        pr_mt,
    )
    # 扫描 rapid_jobs.options_json 中可能残留的 mount_id / account_id
    try:
        for (oj,) in conn.execute("SELECT options_json FROM rapid_jobs WHERE options_json LIKE '%mount_id%' OR options_json LIKE '%account_id%'"):
            try:
                o = json.loads(oj or "{}")
                for role in ("src_endpoint", "dst_endpoint"):
                    ep = o.get(role) if isinstance(o, Mapping) else None
                    if not isinstance(ep, Mapping):
                        continue
                    mount_max = max(mount_max, int(ep.get("mount_id") or 0))
                    if str(ep.get("kind") or "") == "115":
                        p115_max = max(p115_max, int(ep.get("account_id") or 0))
                    elif str(ep.get("kind") or "") == "gdrive":
                        gd_max = max(gd_max, int(ep.get("drive_id") or 0))
            except Exception:
                continue
    except sqlite3.Error:
        pass

    rule_max = max(
        _max_int(conn, "SELECT MAX(id) FROM backup_rules"),
        _max_int(conn, "SELECT MAX(rule_id) FROM rapid_jobs WHERE rule_id IS NOT NULL"),
    )
    acc_max = max(
        _max_int(conn, "SELECT MAX(id) FROM accounts"),
        _max_int(conn, "SELECT MAX(account_id) FROM account_files"),
        _max_int(conn, "SELECT MAX(account_id) FROM play_events WHERE account_id IS NOT NULL"),
        _max_int(conn, "SELECT MAX(assigned_account_id) FROM emby_users WHERE assigned_account_id IS NOT NULL"),
        _max_int(conn, "SELECT MAX(last_account_id) FROM emby_users WHERE last_account_id IS NOT NULL"),
    )
    return {
        "gd": gd_max + 1,
        "p115": p115_max + 1,
        "mount": mount_max + 1,
        "rule": rule_max + 1,
        "account": acc_max + 1,
    }


__all__ = [
    "PathRule",
    "IdMaps",
    "is_windows_path",
    "is_posix_abs_path",
    "current_os_family",
    "path_os_family",
    "map_path",
    "parse_path_rules",
    "extract_local_paths",
    "remap_endpoint",
    "remap_provider",
    "compute_next_safe_ids",
]
