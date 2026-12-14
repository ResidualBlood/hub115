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
import sqlite3
import time
import urllib.error
import urllib.request
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Callable, Optional

from ..core.config import EmbyCfg
from ..core.db import emby_delete_paths, emby_enqueue, emby_list_pending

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


def map_rel_path_to_emby(rel_path: str, local_root: Path, emby_root: str) -> tuple[str, str, str]:
    """将相对 mapping 根的任意文件或目录路径换算为 Emby 路径。"""
    return map_rel_dir_to_emby(rel_path, local_root, emby_root)


def _dir_exceeds_strm_limit(local_dir: str, max_items: int) -> bool:
    """惰性统计本地目录下 .strm 数，超过 max_items 立刻返回 True，绝不遍历整棵超大目录。"""
    if not local_dir or max_items <= 0 or not os.path.isdir(local_dir):
        return False
    cnt = 0
    stack = [local_dir]
    while stack:
        dp = stack.pop()
        try:
            with os.scandir(dp) as it:
                for ent in it:
                    try:
                        if ent.is_dir(follow_symlinks=False):
                            stack.append(ent.path)
                        elif ent.name.lower().endswith(".strm"):
                            cnt += 1
                            if cnt > max_items:
                                return True
                    except OSError:
                        continue
        except OSError:
            continue
    return False


class EmbyQueue:
    """
    持久化 Emby 精准局部刷新队列（基于 SQLite emby_pending，重启不丢）：
      - 新增 STRM 提交文件路径 + Created（确保新建一级目录 Emby 立即入库）；
      - 删除 STRM 提交文件路径 + Deleted；
      - 改写 / 字幕 / 目录变更提交目录 + Modified；
      - 去抖策略：最后一次变更后安静满 delay 秒提交，持续变更时最早条目等满 5*delay 强制提交；
      - 防大扫守卫：单目录 .strm > max_items 跳过该目录（其子目录照常提交），单批超限告警保护，永不扫全库。
    """

    def __init__(
        self,
        emby_cfg: EmbyCfg,
        *,
        delay_seconds: int = 60,
        max_items: int = 1000,
        logger: Optional[LogFn] = None,
    ):
        self.cfg = emby_cfg
        self.delay = max(5, int(delay_seconds))
        self.max_wait = self.delay * 5
        self.max_items = max(50, int(max_items))
        self.logger = logger

    def enqueue_rel_items(
        self,
        conn: sqlite3.Connection,
        items: Sequence[tuple[str, str, bool]],
        *,
        mapping_id: Optional[int],
        local_root: Path,
        emby_root: str,
    ) -> int:
        if not self.cfg.enabled or not items:
            return 0
        rows: list[tuple[str, Optional[int], str, bool, str]] = []
        for rel, kind, is_file in items:
            clean_rel = str(rel or "").replace("\\", "/").strip("/")
            if is_file:
                ep, _, _ = map_rel_path_to_emby(clean_rel, local_root, emby_root)
                lpath = str(local_root.joinpath(*clean_rel.split("/"))) if clean_rel else str(local_root)
            else:
                eff_rel = nearest_existing_rel_dir(clean_rel, local_root)
                ep, _, _ = map_rel_dir_to_emby(eff_rel, local_root, emby_root)
                lpath = str(local_root.joinpath(*eff_rel.split("/"))) if eff_rel else str(local_root)
            rows.append((ep, mapping_id, kind, is_file, lpath))
        return emby_enqueue(conn, rows)

    def flush(
        self,
        conn: sqlite3.Connection,
        *,
        force: bool = False,
        now_ts: Optional[int] = None,
        single_batch: bool = False,
    ) -> tuple[bool, int, str]:
        if not self.cfg.enabled:
            return True, 0, "disabled"
        pending = emby_list_pending(conn)
        if not pending:
            return True, 0, "empty"

        now = int(time.time()) if now_ts is None else int(now_ts)
        if not force:
            first_at = min(int(r["first_at"]) for r in pending)
            last_at = max(int(r["last_at"]) for r in pending)
            quiet_ok = (now - last_at) >= self.delay
            wait_ok = (now - first_at) >= self.max_wait
            if not quiet_ok and not wait_ok:
                return True, 0, f"debouncing({len(pending)})"

        file_rows = [r for r in pending if int(r["is_file"]) == 1]
        dir_rows = [r for r in pending if int(r["is_file"]) == 0]
        drop_paths: list[str] = []
        send_pairs: list[tuple[str, str]] = []
        send_paths: list[str] = []

        # 1. 大批量文件守卫（超过 max_items 放弃提交避免压垮 Emby，交给计划扫库）
        if len(file_rows) > self.max_items:
            if self.logger:
                self.logger(
                    f"[hub115-emby] 告警：待刷新文件数 {len(file_rows)} 超过上限 {self.max_items}，跳过自动刷新防压垮 Emby"
                )
            drop_paths.extend(str(r["path"]) for r in file_rows)
            file_rows = []

        # 2. 目录大目录守卫 + 祖先去重
        max_dirs = max(20, int(self.cfg.batch_size) * 2)
        if len(dir_rows) > max_dirs:
            if self.logger:
                self.logger(
                    f"[hub115-emby] 告警：待刷新目录数 {len(dir_rows)} 超过上限 {max_dirs}，跳过目录刷新防触发大扫"
                )
            drop_paths.extend(str(r["path"]) for r in dir_rows)
            dir_rows = []
        else:
            safe_dirs: list[dict] = []
            for r in dir_rows:
                lpath = str(r.get("local_path") or "")
                if lpath and _dir_exceeds_strm_limit(lpath, self.max_items):
                    if self.logger:
                        self.logger(
                            f"[hub115-emby] 跳过超大目录刷新 (>{self.max_items} STRM): {r['path']}"
                        )
                    drop_paths.append(str(r["path"]))
                    continue
                safe_dirs.append(r)
            # 按路径深度排序做祖先覆盖去重
            safe_dirs.sort(key=lambda x: (str(x["path"]).count("/"), str(x["path"])))
            accepted_dirs: list[str] = []
            for r in safe_dirs:
                p = str(r["path"]).rstrip("/\\") or "/"
                sep = "\\" if _WIN_PATH_RE.match(p) else "/"
                covered = any(p == anc or p.startswith(anc.rstrip("/\\") + sep) for anc in accepted_dirs)
                if covered:
                    drop_paths.append(str(r["path"]))
                    continue
                accepted_dirs.append(p)
                send_pairs.append((str(r["path"]), str(r["kind"])))
                send_paths.append(str(r["path"]))

        for r in file_rows:
            send_pairs.append((str(r["path"]), str(r["kind"])))
            send_paths.append(str(r["path"]))

        if drop_paths:
            emby_delete_paths(conn, drop_paths)

        if not send_pairs:
            return True, 0, "guarded"

        batch_sz = max(1, int(self.cfg.batch_size))
        if single_batch and len(send_pairs) > batch_sz:
            send_pairs = send_pairs[:batch_sz]
            send_paths = send_paths[:batch_sz]

        ok, sent_idx, detail = _notify_emby_chunks(self.cfg, send_pairs, logger=self.logger)
        if sent_idx:
            emby_delete_paths(conn, [send_paths[i] for i in sent_idx])
        return ok, len(sent_idx), detail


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


def _notify_emby_chunks(
    emby_cfg: EmbyCfg,
    updates: Sequence[tuple[str, str]],
    *,
    logger: Optional[LogFn] = None,
) -> tuple[bool, list[int], str]:
    """
    分批调用 Emby `POST /Library/Media/Updated`，精确返回成功提交的元素下标列表，
    防止多批次中间某批失败时误删未发送项或保留已发送项。
    """
    if not emby_cfg.enabled:
        return True, [], "disabled"
    if not updates:
        return True, [], "no_changes"

    endpoint = emby_cfg.url.rstrip("/") + "/Library/Media/Updated"
    batch_size = max(1, int(emby_cfg.batch_size))
    sent_indices: list[int] = []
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
                    sent_indices.extend(range(idx, idx + len(chunk)))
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
        return False, sent_indices, msg
    if logger:
        logger(f"[hub115-emby] 已精准提交 {len(sent_indices)} 个局部目录刷新至 {emby_cfg.url}")
    return True, sent_indices, "ok"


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
    ok, sent_idx, detail = _notify_emby_chunks(emby_cfg, updates, logger=logger)
    return ok, len(sent_idx), detail


__all__ = [
    "map_rel_dir_to_emby",
    "map_rel_path_to_emby",
    "nearest_existing_rel_dir",
    "collapse_emby_updates",
    "notify_emby",
    "EmbyQueue",
]
