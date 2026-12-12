# -*- coding: utf-8 -*-
"""
可选 Emby（兼容 Jellyfin）精准局部目录刷新客户端（100% 纯标准库 urllib.request）。

原则：
  - 绝不触发全库扫描；
  - 将本地变更目录按 local_root -> emby_root 换算为 Emby 可见路径；
  - 同一父目录下变更子目录超过 collapse_threshold（默认 20）时向上合并到该父目录，但不越过 mapping 根；
  - 分批（batch_size=50，批间 1s）POST {url}/Library/Media/Updated，任意异常仅告警，不阻断主同步。
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Callable, Optional

from ..core.config import EmbyCfg

LogFn = Callable[[str], None]

_WIN_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]|^\\\\")
_TYPE_PRIORITY = {"Deleted": 1, "Created": 2, "Modified": 3}


def _detect_sep(emby_root: str) -> str:
    return "\\" if _WIN_PATH_RE.match(str(emby_root or "").strip()) else "/"


def _join_emby(root: str, rel_parts: Sequence[str], sep: str) -> str:
    base = root.rstrip("/\\")
    if not rel_parts:
        return base or sep
    return base + sep + sep.join(rel_parts)


def _parent_emby(path: str, sep: str) -> str:
    idx = path.rfind(sep)
    if idx <= 0:
        return ""
    return path[:idx]


def map_rel_dir_to_emby(rel_dir: str, local_root: Path, emby_root: str) -> tuple[str, str, str]:
    """
    将相对 mapping 根的目录路径（'' 表示 mapping 根本身）换算为 Emby 路径。
    返回 (emby_dir_path, emby_root_clean, sep)。
    """
    eff_root = str(emby_root or "").strip() or str(local_root)
    sep = _detect_sep(eff_root)
    clean_root = eff_root.rstrip("/\\") or sep
    parts = [p for p in str(rel_dir or "").replace("\\", "/").strip("/").split("/") if p]
    return _join_emby(clean_root, parts, sep), clean_root, sep


def nearest_existing_rel_dir(rel_dir: str, local_root: Path) -> str:
    """对于因空目录剪枝已不存在的相对目录，逐级回退至最近的仍存在祖先目录（止于 '' 即 mapping 根）。"""
    parts = [p for p in str(rel_dir or "").replace("\\", "/").strip("/").split("/") if p]
    while parts:
        cand = local_root.joinpath(*parts)
        if os.path.isdir(cand):
            return "/".join(parts)
        parts.pop()
    return ""


def collapse_emby_updates(
    updates: Iterable[tuple[str, str]],
    emby_root_clean: str,
    *,
    sep: str = "/",
    threshold: int = 20,
) -> list[tuple[str, str]]:
    """
    对单个 mapping 的 (emby_path, update_type) 列表执行去重、父目录合并（不越过 emby_root_clean）与祖先覆盖消除。
    """
    root_norm = emby_root_clean.rstrip("/\\") or sep
    root_prefix = root_norm if root_norm.endswith(sep) else root_norm + sep

    def _within_root(p: str) -> bool:
        return p == root_norm or p.startswith(root_prefix)

    # 1. 去重并保留更高优先级 UpdateType
    merged: dict[str, str] = {}
    for raw_p, utype in updates:
        p = str(raw_p or "").rstrip("/\\") or sep
        if not _within_root(p):
            p = root_norm
        prev = merged.get(p)
        if prev is None or _TYPE_PRIORITY.get(utype, 0) > _TYPE_PRIORITY.get(prev, 0):
            merged[p] = utype

    if not merged:
        return []

    # 2. 按父目录聚合，由深到浅超过 threshold 时折叠到父目录（止于 root_norm）
    limit = max(1, int(threshold))
    changed = True
    while changed:
        changed = False
        by_parent: dict[str, list[str]] = {}
        for p in merged:
            if p == root_norm:
                continue
            par = _parent_emby(p, sep)
            if par and _within_root(par):
                by_parent.setdefault(par, []).append(p)
        # 深层父目录优先
        for par in sorted(by_parent, key=lambda x: x.count(sep), reverse=True):
            kids = by_parent[par]
            if len(kids) > limit:
                for k in kids:
                    merged.pop(k, None)
                merged[par] = "Modified"
                changed = True
                break

    # 3. 剔除已被祖先覆盖的子路径
    kept: list[tuple[str, str]] = []
    sorted_paths = sorted(merged.keys(), key=lambda x: (x.count(sep), x))
    accepted: list[str] = []
    for p in sorted_paths:
        covered = any(p == anc or p.startswith((anc if anc.endswith(sep) else anc + sep)) for anc in accepted)
        if covered:
            continue
        accepted.append(p)
        kept.append((p, merged[p]))
    return kept


def notify_emby(
    emby_cfg: EmbyCfg,
    updates: Sequence[tuple[str, str]],
    *,
    logger: Optional[LogFn] = None,
) -> tuple[bool, int, str]:
    """
    分批调用 Emby `POST /Library/Media/Updated`。
    返回 (ok, sent_count, detail)；任意网络/HTTP 错误均被捕获，不阻断主流程。
    """
    if not emby_cfg.enabled:
        return True, 0, "disabled"
    if not updates:
        return True, 0, "no_changes"

    endpoint = emby_cfg.url.rstrip("/") + "/Library/Media/Updated"
    batch_size = max(1, int(emby_cfg.batch_size))
    sent = 0
    errors: list[str] = []

    for idx in range(0, len(updates), batch_size):
        chunk = updates[idx : idx + batch_size]
        payload = {
            "Updates": [{"Path": p, "UpdateType": ut} for p, ut in chunk],
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            endpoint,
            data=body,
            headers={
                "X-Emby-Token": emby_cfg.api_key,
                "Content-Type": "application/json; charset=utf-8",
                "User-Agent": "hub115/0.1",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=emby_cfg.timeout) as resp:
                status = getattr(resp, "status", 200) or 200
                if status >= 400:
                    errors.append(f"HTTP {status}")
                else:
                    sent += len(chunk)
        except urllib.error.HTTPError as exc:
            errors.append(f"HTTP {exc.code}: {exc.reason}")
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {exc}")

        if idx + batch_size < len(updates):
            time.sleep(1.0)

    if errors:
        msg = "; ".join(errors[:3])
        if logger:
            logger(f"[hub115-emby] 告警：局部刷新部分或全部失败（不影响同步结果）: {msg}")
        return False, sent, msg
    if logger:
        logger(f"[hub115-emby] 已精准提交 {sent} 个局部目录刷新至 {emby_cfg.url}")
    return True, sent, "ok"


__all__ = [
    "map_rel_dir_to_emby",
    "nearest_existing_rel_dir",
    "collapse_emby_updates",
    "notify_emby",
]
