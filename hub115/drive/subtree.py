# -*- coding: utf-8 -*-
"""
115 非根目录子目录按需内存树缓存（P115SubtreeCache）：
  - 根目录 cid="0" 严格只走单页列举，绝不拉取整盘；
  - 进入任意非根目录子文件夹后，后台单飞异步检测该目录规模（1 次 get_item_info）：
      * 若文件数 <= 25,000 且子目录数 <= 15,000：调用 115 高倍效平铺接口
        list_dirs_flat (5,000/页) + list_files_flat (1,150/页) 一次性建完子目录内存树；
      * 若超过阈值（如几十万文件的超大媒体库）：立即熔断并记入超大黑名单（15 分钟内不再重试），零浪费 API；
      * 若该目录本身没有子目录且首页已返回全部条目：0 次额外 API 直接原地成树。
  - 成树后，15 分钟内该子树下任意深度的目录跳转、排序、翻页、文件夹大小与详情查询全部 0ms / 0 API；
  - 缓存根治（波次 1）：
      * 每棵树拥有独立 `rev`（修补版本号）、`dirty_cids`（待对账目录）与建树期写日志，彻底取代全局 _gen 互相误杀建树；
      * 写操作一律「先 0 API 原地修补，修补不了的只标脏目录本身 → 单目录对账 / 定点嫁接」，绝不隐式淘汰整棵永久树；
      * 建树只在风控冷却或账号切换时中止；入库前回放建树期间积累的写日志，相交目录标脏后排队对账；
      * `invalidate_cids` 仅供用户显式对树根强制刷新或清缓存调用，并打印观测日志。
"""

from __future__ import annotations

import itertools
import os
import sys
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, Optional

from api115.utils import extract_file_ext

from .sorting import natural_name_sort_key

_DEFAULT_SUBTREE_TTL = 900.0     # 15 分钟
_MAX_CACHED_SUBTREES = 8         # 最多驻留 8 棵 115 子树
_MAX_SUBTREE_FILES = 25_000      # 普通目录默认上限（防误点超大根目录刷 API）
_MAX_SUBTREE_DIRS = 15_000
_PERM_MAX_SUBTREE_FILES = 150_000  # 显式设为永久缓存(0)的静态大归档目录放宽上限（单通道慢速节流拉取）
_PERM_MAX_SUBTREE_DIRS = 50_000
_MAX_CONCURRENT_WARMUPS = 3      # 全局后台子树预热并发上限（含 1 个大目录慢速通道），避免挤占 115 读通道配额
_MAX_PENDING_WARMUPS = 12        # 排队等待预热槽位的线程上限（超过才明确丢弃并打日志）
_ORPHAN_BACKOFF_SEC = 120.0      # 孤儿节点异常放弃入库后的退避时长（防止前端轮询 25 秒内连扫 4 次）
_WARM_LOG_CAP = 200_000          # 单棵建树期写日志去重 cid 上限
_BUSY_WAIT_MAX_SEC = 3600.0      # 外部写入（整理/合并执行中）期间预热最长等待时长


def _norm_node(raw: Mapping[str, Any], default_pid: str) -> Optional[dict[str, Any]]:
    """将 115 列表 / 平铺接口返回的条目规范化为子树内部节点字典。"""
    nid = str(raw.get("id") or raw.get("fid") or raw.get("cid") or "").strip()
    name = str(raw.get("name") or "").strip()
    if not nid or not name:
        return None
    is_dir = bool(raw.get("is_dir"))
    pid = str(raw.get("parent_id") or raw.get("pid") or "").strip()
    if not pid or pid == "0":
        pid = default_pid
    return {
        "id": nid,
        "parent_id": pid,
        "name": name,
        "is_dir": is_dir,
        "size": 0 if is_dir else max(0, int(raw.get("size") or 0)),
        "ctime": max(0, int(raw.get("ctime") or raw.get("ptime") or 0)),
        "mtime": max(0, int(raw.get("mtime") or raw.get("utime") or 0)),
        "pickcode": str(raw.get("pickcode") or ""),
        "sha1": "" if is_dir else str(raw.get("sha1") or "").upper(),
        "ext": "" if is_dir else extract_file_ext(name).lower(),
        "is_top": 1 if int(raw.get("is_top") or 0) else 0,
    }


class P115SubtreeSnapshot:
    """单棵 115 非根目录子树的内存快照，预计算全量文件夹递归大小、文件数与子目录数；带独立 rev 与脏目录集合。"""

    def __init__(
        self,
        *,
        root_cid: str,
        root_path: Sequence[Mapping[str, str]],
        dirs: Sequence[Mapping[str, Any]],
        files: Sequence[Mapping[str, Any]],
        root_info: Optional[Mapping[str, Any]] = None,
        ttl: float = _DEFAULT_SUBTREE_TTL,
        built_at: Optional[float] = None,
        rev: int = 0,
        dirty_cids: Optional[Iterable[str]] = None,
        needs_full_rebuild: bool = False,
        modified_at: Optional[float] = None,
    ):
        self.root_cid = str(root_cid)
        self.root_path: list[dict[str, str]] = [
            {"cid": str(n.get("cid") or n.get("id") or ""), "name": str(n.get("name") or "")}
            for n in (root_path or [])
            if str(n.get("cid") or n.get("id") or "").strip()
        ]
        self.root_name = (
            self.root_path[-1]["name"]
            if self.root_path
            else str((root_info or {}).get("name") or self.root_cid)
        )
        self.root_ctime = max(0, int((root_info or {}).get("ctime") or 0))
        self.root_mtime = max(0, int((root_info or {}).get("mtime") or 0))
        self.ttl = max(0.0, float(ttl))  # 0.0 表示永久缓存（永不超时，仅手动刷新或写操作失效）
        self.built_at = float(built_at) if built_at is not None else time.monotonic()
        # 独立修补版本号（每次原地修补 / 对账 / 嫁接 +1）与最后修改墙钟时间（跨树新旧比较用）
        self.rev = max(0, int(rev or 0))
        self.modified_at = float(modified_at) if modified_at else time.time()
        self.needs_full_rebuild = bool(needs_full_rebuild)

        self.ancestor_cids: set[str] = {n["cid"] for n in self.root_path if n.get("cid")}
        self.ancestor_cids.add(self.root_cid)
        self._op_lock = threading.RLock()

        self.items_by_id: dict[str, dict[str, Any]] = {}
        self.children_by_parent: dict[str, list[str]] = {}
        self.folder_ids: set[str] = {self.root_cid}
        self.orphan_count: int = 0

        raw_dirs: dict[str, dict[str, Any]] = {}
        for d in dirs:
            nd = _norm_node({**d, "is_dir": True}, self.root_cid)
            if nd is None or nd["id"] == self.root_cid:
                continue
            raw_dirs[nd["id"]] = nd

        # 仅保留从 root_cid 可达的合法子目录，剔除断裂/孤儿子树节点
        reachable_dirs: set[str] = {self.root_cid}
        changed = True
        while changed:
            changed = False
            for did, nd in raw_dirs.items():
                if did not in reachable_dirs and nd["parent_id"] in reachable_dirs:
                    reachable_dirs.add(did)
                    changed = True

        seen_child_pairs: set[tuple[str, str]] = set()
        for did, norm_d in raw_dirs.items():
            if did not in reachable_dirs:
                self.orphan_count += 1
                continue
            self.items_by_id[did] = norm_d
            self.folder_ids.add(did)
            pair = (norm_d["parent_id"], did)
            if pair not in seen_child_pairs:
                seen_child_pairs.add(pair)
                self.children_by_parent.setdefault(norm_d["parent_id"], []).append(did)

        for f in files:
            if bool(f.get("is_dir")):
                continue
            norm_f = _norm_node(f, self.root_cid)
            if norm_f is None:
                continue
            pid = norm_f["parent_id"]
            if pid not in self.folder_ids:
                self.orphan_count += 1
                continue
            fid = norm_f["id"]
            self.items_by_id[fid] = norm_f
            pair = (pid, fid)
            if pair not in seen_child_pairs:
                seen_child_pairs.add(pair)
                self.children_by_parent.setdefault(pid, []).append(fid)

        self.dirty_cids: set[str] = {
            str(c) for c in (dirty_cids or ()) if str(c or "").strip() and str(c) in self.folder_ids
        }

        # folder_stats[cid] = (total_bytes, file_count, folder_count)
        self.folder_stats: dict[str, tuple[int, int, int]] = {}
        # folder_mtime[cid] = 目录自身或子树内最新文件/子目录修改时间（0 API 补齐 list_dirs_flat 缺省时间戳）
        self.folder_mtime: dict[str, int] = {}
        # 筛选有序 ID 缓存：key=(cid, spec.cache_key, order, asc) -> (rev, ordered_fids)，LRU 4，rev 变化即失效
        self._filter_cache: OrderedDict[tuple[Any, ...], tuple[int, tuple[str, ...]]] = OrderedDict()
        self._compute_folder_stats()

    # ------------------------------------------------------------ 基础状态

    def is_expired(self, now: Optional[float] = None) -> bool:
        if self.ttl <= 0.0:
            return False
        t = time.monotonic() if now is None else float(now)
        return (t - self.built_at) > self.ttl

    def remaining_ttl(self, now: Optional[float] = None) -> float:
        if self.ttl <= 0.0:
            return 0.0
        t = time.monotonic() if now is None else float(now)
        return max(0.0, self.ttl - (t - self.built_at))

    def _touch_locked(self) -> None:
        self.rev += 1
        self.modified_at = time.time()
        self._filter_cache.clear()

    def to_disk_dict(self) -> dict[str, Any]:
        with self._op_lock:
            dirs_out = []
            files_out = []
            for it in self.items_by_id.values():
                if it["is_dir"]:
                    dirs_out.append(
                        {
                            "id": it["id"],
                            "parent_id": it["parent_id"],
                            "name": it["name"],
                            "ctime": it["ctime"],
                            "mtime": it["mtime"],
                            "pickcode": it["pickcode"],
                            "is_top": int(it.get("is_top") or 0),
                        }
                    )
                else:
                    files_out.append(
                        {
                            "id": it["id"],
                            "parent_id": it["parent_id"],
                            "name": it["name"],
                            "size": it["size"],
                            "ctime": it["ctime"],
                            "mtime": it["mtime"],
                            "pickcode": it["pickcode"],
                            "sha1": it["sha1"],
                            "is_top": int(it.get("is_top") or 0),
                        }
                    )
            return {
                "root_cid": self.root_cid,
                "root_path": [dict(n) for n in self.root_path],
                "root_info": {"name": self.root_name, "ctime": self.root_ctime, "mtime": self.root_mtime},
                "dirs": dirs_out,
                "files": files_out,
                "rev": self.rev,
                "dirty_cids": sorted(self.dirty_cids),
                "needs_full_rebuild": self.needs_full_rebuild,
                "modified_at": self.modified_at,
            }

    @classmethod
    def from_disk_dict(cls, data: Mapping[str, Any], *, ttl: float, age_sec: float = 0.0) -> "P115SubtreeSnapshot":
        """从磁盘快照恢复（向后兼容旧版缺 rev / dirty_cids / needs_full_rebuild 字段的快照，缺省平滑默认）。"""
        mod_at = data.get("modified_at")
        return cls(
            root_cid=str(data.get("root_cid") or ""),
            root_path=data.get("root_path") or [],
            dirs=data.get("dirs") or [],
            files=data.get("files") or [],
            root_info=data.get("root_info") or {},
            ttl=ttl,
            built_at=time.monotonic() - max(0.0, float(age_sec)),
            rev=int(data.get("rev") or 0),
            dirty_cids=[str(x) for x in (data.get("dirty_cids") or []) if x],
            needs_full_rebuild=bool(data.get("needs_full_rebuild")),
            modified_at=float(mod_at) if mod_at else (time.time() - max(0.0, float(age_sec))),
        )

    # ------------------------------------------------------------ 脏目录

    def mark_dirty(self, cids: Iterable[str]) -> int:
        """把目录本身（或条目所在父目录）标记为待对账；返回新增脏目录数。"""
        added = 0
        with self._op_lock:
            for raw in cids:
                c = str(raw or "").strip()
                if not c:
                    continue
                if c in self.folder_ids:
                    tgt = c
                else:
                    it = self.items_by_id.get(c)
                    if it is None:
                        continue
                    tgt = it["parent_id"]
                if tgt not in self.dirty_cids:
                    self.dirty_cids.add(tgt)
                    added += 1
            if added:
                self._touch_locked()
        return added

    def clear_dirty(self, cids: Iterable[str]) -> int:
        removed = 0
        with self._op_lock:
            for raw in cids:
                c = str(raw or "").strip()
                if c in self.dirty_cids:
                    self.dirty_cids.discard(c)
                    removed += 1
            if removed:
                self._touch_locked()
        return removed

    def is_dirty_within(self, cid: str) -> bool:
        """以 cid 为根的范围内（含自身与全部后代目录）是否存在待对账目录或整树待重建标记。"""
        cid_s = str(cid or "").strip()
        with self._op_lock:
            if self.needs_full_rebuild:
                return True
            if not self.dirty_cids:
                return False
            if cid_s == self.root_cid:
                return True
            for d in self.dirty_cids:
                cur = d
                for _ in range(128):
                    if cur == cid_s:
                        return True
                    if cur == self.root_cid or not cur:
                        break
                    it = self.items_by_id.get(cur)
                    if it is None:
                        break
                    cur = it["parent_id"]
        return False

    def update_root_path(self, new_root_path: Sequence[Mapping[str, str]]) -> None:
        """树根或其祖先被移动后，原地改写根路径链（内容不变，0 API）。"""
        with self._op_lock:
            self.root_path = [
                {"cid": str(n.get("cid") or ""), "name": str(n.get("name") or "")}
                for n in new_root_path
                if str(n.get("cid") or "").strip()
            ]
            if self.root_path:
                self.root_name = self.root_path[-1]["name"]
            self.ancestor_cids = {n["cid"] for n in self.root_path if n.get("cid")}
            self.ancestor_cids.add(self.root_cid)
            self._touch_locked()

    # ------------------------------------------------------------ 原地修补原语

    def apply_rename(self, fid: str, new_name: str, *, touch: bool = True) -> bool:
        """原地同步重命名（0 API，不触发全量重拉）。"""
        fid_s = str(fid or "").strip()
        nm = str(new_name or "").strip()
        if not fid_s or not nm:
            return False
        changed = False
        with self._op_lock:
            for nd in self.root_path:
                if nd.get("cid") == fid_s and nd.get("name") != nm:
                    nd["name"] = nm
                    changed = True
            if fid_s == self.root_cid and self.root_name != nm:
                self.root_name = nm
                changed = True
            it = self.items_by_id.get(fid_s)
            if it is not None and it["name"] != nm:
                it["name"] = nm
                if not it["is_dir"]:
                    it["ext"] = extract_file_ext(nm).lower()
                changed = True
            if changed and touch:
                self._touch_locked()
        return changed

    def _remove_nodes_locked(self, target_ids: Iterable[str]) -> tuple[dict[str, list[dict[str, Any]]], set[str]]:
        """摘除指定条目及其所有后代子项；返回 (top_id -> [被摘除节点字典列表], 被摘除的目录 ID 集合)。"""
        extracted: dict[str, list[dict[str, Any]]] = {}
        removed_dirs: set[str] = set()
        for raw in target_ids:
            tid = str(raw or "").strip()
            if not tid or tid not in self.items_by_id:
                continue
            top_it = self.items_by_id[tid]
            old_pid = top_it["parent_id"]
            if old_pid in self.children_by_parent:
                self.children_by_parent[old_pid] = [c for c in self.children_by_parent[old_pid] if c != tid]

            bundle: list[dict[str, Any]] = []
            stack: list[str] = [tid]
            while stack:
                cur = stack.pop()
                node = self.items_by_id.pop(cur, None)
                if node is None:
                    continue
                bundle.append(dict(node))
                if node["is_dir"]:
                    removed_dirs.add(cur)
                    self.folder_ids.discard(cur)
                    self.folder_stats.pop(cur, None)
                    self.dirty_cids.discard(cur)
                    for ch in self.children_by_parent.pop(cur, ()):
                        stack.append(ch)
            if bundle:
                extracted[tid] = bundle
        return extracted, removed_dirs

    def _is_descendant_or_self_locked(self, cid: str, anc: str) -> bool:
        cur = cid
        for _ in range(256):
            if cur == anc:
                return True
            if not cur or cur == self.root_cid:
                return False
            it = self.items_by_id.get(cur)
            if it is None:
                return False
            cur = it["parent_id"]
        return False

    def _reparent_locked(self, fid_s: str, dst_s: str) -> bool:
        it = self.items_by_id.get(fid_s)
        if it is None or dst_s not in self.folder_ids or it["parent_id"] == dst_s:
            return False
        if it["is_dir"] and self._is_descendant_or_self_locked(dst_s, fid_s):
            return False  # 防止把目录挪进自身子树形成环
        old_pid = it["parent_id"]
        if old_pid in self.children_by_parent:
            self.children_by_parent[old_pid] = [c for c in self.children_by_parent[old_pid] if c != fid_s]
        it["parent_id"] = dst_s
        lst = self.children_by_parent.setdefault(dst_s, [])
        if fid_s not in lst:
            lst.append(fid_s)
        return True

    def apply_delete(self, fids: Iterable[str]) -> tuple[bool, bool, set[str]]:
        """原地同步删除并重算全部祖先目录大小/文件数；返回 (modified, root_affected, removed_dir_ids)。"""
        targets = {str(x or "").strip() for x in fids if str(x or "").strip()}
        if not targets:
            return False, False, set()
        with self._op_lock:
            if self.root_cid in targets or bool(self.ancestor_cids & targets):
                return False, True, set(self.folder_ids)
            extracted, removed_dirs = self._remove_nodes_locked(targets)
            if not extracted:
                return False, False, set()
            self._compute_folder_stats()
            self._touch_locked()
            return True, False, removed_dirs

    def apply_move_within(self, fids: Iterable[str], dst_cid: str, *, recompute: bool = True) -> bool:
        """同棵子树内部移动：原地调整父子关系并重算目录大小/数量（0 API）。"""
        dst_s = str(dst_cid or "").strip()
        with self._op_lock:
            if dst_s not in self.folder_ids:
                return False
            changed = False
            for raw in fids:
                if self._reparent_locked(str(raw or "").strip(), dst_s):
                    changed = True
            if changed and recompute:
                self._compute_folder_stats()
                self._touch_locked()
            return changed

    def apply_insert_nodes(
        self,
        nodes: Sequence[Mapping[str, Any]],
        dst_cid: str,
        *,
        recompute: bool = True,
    ) -> tuple[bool, set[str]]:
        """原地插入移入的单文件或从另一棵已缓存子树移植过来的完整目录子项，并重算目录大小/数量。"""
        dst_s = str(dst_cid or "").strip()
        added_dirs: set[str] = set()
        with self._op_lock:
            if dst_s not in self.folder_ids or not nodes:
                return False, added_dirs
            changed = False
            for raw in nodes:
                norm = _norm_node(raw, dst_s)
                if norm is None or norm["id"] == self.root_cid:
                    continue
                nid = norm["id"]
                pid = norm["parent_id"]
                if nid in self.items_by_id:
                    old_p = self.items_by_id[nid]["parent_id"]
                    if old_p in self.children_by_parent:
                        self.children_by_parent[old_p] = [c for c in self.children_by_parent[old_p] if c != nid]
                self.items_by_id[nid] = norm
                if norm["is_dir"]:
                    self.folder_ids.add(nid)
                    added_dirs.add(nid)
                lst = self.children_by_parent.setdefault(pid, [])
                if nid not in lst:
                    lst.append(nid)
                changed = True
            if changed and recompute:
                self._compute_folder_stats()
                self._touch_locked()
            return changed, added_dirs

    # ------------------------------------------------------------ 对账与嫁接

    def reconcile_dirs(self, listings: Mapping[str, Optional[Sequence[Mapping[str, Any]]]]) -> dict[str, Any]:
        """
        两阶段对账（0 额外 API，仅消费调用方已拉好的单层实时列表）：
          1) 先汇总全部已列目录的实时子项，得到每个子项的「期望父目录」；
          2) 再统一计算：已在树内但父目录变化 -> 原地改挂（保留被移动目录的完整子树）；
             树内不存在 -> 插入（新目录内容未知，标脏等待定点嫁接）；
             已列目录下实时不存在且未被改挂到别处 -> 摘除（连同后代）。
        listings[cid] 为 None 表示该目录在云端已不存在。
        返回 {changed, new_dirs, added, removed, moved, updated, gone_root}。
        """
        res: dict[str, Any] = {
            "changed": False,
            "new_dirs": [],
            "added": 0,
            "removed": 0,
            "moved": 0,
            "updated": 0,
            "gone_root": False,
        }
        with self._op_lock:
            valid: dict[str, list[dict[str, Any]]] = {}
            gone: list[str] = []
            for raw_cid, live in listings.items():
                cid = str(raw_cid or "").strip()
                if not cid or cid not in self.folder_ids:
                    continue
                if live is None:
                    gone.append(cid)
                    continue
                kids: list[dict[str, Any]] = []
                for it in live:
                    nd = _norm_node(it, cid)
                    if nd is None or nd["id"] == self.root_cid:
                        continue
                    nd["parent_id"] = cid
                    kids.append(nd)
                valid[cid] = kids

            desired: dict[str, dict[str, Any]] = {}
            for cid, kids in valid.items():
                for nd in kids:
                    desired[nd["id"]] = nd

            new_dirs: list[str] = []
            for child_id, nd in desired.items():
                cur = self.items_by_id.get(child_id)
                pcid = nd["parent_id"]
                if cur is None:
                    self.items_by_id[child_id] = nd
                    lst = self.children_by_parent.setdefault(pcid, [])
                    if child_id not in lst:
                        lst.append(child_id)
                    if nd["is_dir"]:
                        self.folder_ids.add(child_id)
                        self.dirty_cids.add(child_id)
                        new_dirs.append(child_id)
                    res["added"] += 1
                    continue
                if cur["is_dir"] != nd["is_dir"]:
                    # 类型突变（极罕见）：按删除重建处理
                    self._remove_nodes_locked([child_id])
                    self.items_by_id[child_id] = nd
                    self.children_by_parent.setdefault(pcid, []).append(child_id)
                    if nd["is_dir"]:
                        self.folder_ids.add(child_id)
                        self.dirty_cids.add(child_id)
                        new_dirs.append(child_id)
                    res["added"] += 1
                    continue
                if cur["parent_id"] != pcid:
                    if self._reparent_locked(child_id, pcid):
                        res["moved"] += 1
                    else:
                        self.dirty_cids.add(pcid)
                upd = False
                if nd["name"] and cur["name"] != nd["name"]:
                    cur["name"] = nd["name"]
                    if not cur["is_dir"]:
                        cur["ext"] = nd["ext"]
                    upd = True
                for k in ("ctime", "mtime"):
                    if nd[k] and cur.get(k) != nd[k]:
                        cur[k] = nd[k]
                        upd = True
                if nd["pickcode"] and cur.get("pickcode") != nd["pickcode"]:
                    cur["pickcode"] = nd["pickcode"]
                    upd = True
                if int(cur.get("is_top") or 0) != int(nd.get("is_top") or 0):
                    cur["is_top"] = int(nd.get("is_top") or 0)
                    upd = True
                if not cur["is_dir"]:
                    if cur.get("size") != nd["size"] and (nd["size"] or not cur.get("size")):
                        cur["size"] = nd["size"]
                        upd = True
                    if nd["sha1"] and cur.get("sha1") != nd["sha1"]:
                        cur["sha1"] = nd["sha1"]
                        upd = True
                if upd:
                    res["updated"] += 1

            to_remove: list[str] = []
            for cid, kids in valid.items():
                live_ids = {nd["id"] for nd in kids}
                for ch in list(self.children_by_parent.get(cid, ())):
                    if ch not in live_ids:
                        to_remove.append(ch)
            for g in gone:
                if g == self.root_cid:
                    res["gone_root"] = True
                else:
                    to_remove.append(g)
            if to_remove:
                ext, _rem = self._remove_nodes_locked(to_remove)
                res["removed"] = len(ext)

            dirty_before = len(self.dirty_cids)
            for cid in valid:
                if cid not in new_dirs:
                    self.dirty_cids.discard(cid)
            changed = bool(res["added"] or res["removed"] or res["moved"] or res["updated"])
            if changed:
                self._compute_folder_stats()
            if changed or dirty_before != len(self.dirty_cids) or new_dirs:
                self._touch_locked()
            res["changed"] = changed
            res["new_dirs"] = new_dirs
        return res

    def reconcile_children(self, cid: str, live_children: Optional[Sequence[Mapping[str, Any]]]) -> dict[str, Any]:
        """单目录对账便捷入口（等价于 reconcile_dirs({cid: live_children})）。"""
        return self.reconcile_dirs({str(cid): live_children})

    def replace_subtree(
        self,
        cid: str,
        dirs: Sequence[Mapping[str, Any]],
        files: Sequence[Mapping[str, Any]],
    ) -> Optional[dict[str, Any]]:
        """
        定点嫁接：用该目录的平铺实时结果（list_dirs_flat + list_files_flat 限定 cid）整体替换其全部后代，
        并重算受影响祖先 folder_stats；cid 本身及其在父树中的位置保持不变。
        返回 {added_dirs, removed_dirs, files, dirs, orphans}，cid 不在树内返回 None。
        """
        cid_s = str(cid or "").strip()
        with self._op_lock:
            if cid_s not in self.folder_ids:
                return None
            old_children = list(self.children_by_parent.get(cid_s, ()))
            old_top_ids = {
                nid for nid, item in self.items_by_id.items()
                if int(item.get("is_top") or 0)
            }
            _ext, removed_dirs = self._remove_nodes_locked(old_children)
            self.children_by_parent.pop(cid_s, None)

            raw_dirs: dict[str, dict[str, Any]] = {}
            for d in dirs:
                nd = _norm_node({**d, "is_dir": True}, cid_s)
                if nd is None or nd["id"] in (cid_s, self.root_cid):
                    continue
                if "is_top" not in d and nd["id"] in old_top_ids:
                    nd["is_top"] = 1
                raw_dirs[nd["id"]] = nd
            reach: set[str] = {cid_s}
            changed = True
            while changed:
                changed = False
                for did, nd in raw_dirs.items():
                    if did not in reach and nd["parent_id"] in reach:
                        reach.add(did)
                        changed = True
            orphans = 0
            added_dirs: set[str] = set()
            # 若这些目录/文件此前挂在树内其他位置（期间被移入），先从旧位置摘除，避免重复节点
            stale_elsewhere = [d for d in reach if d != cid_s and d in self.items_by_id]
            for f in files:
                fid = str(f.get("id") or "").strip()
                if fid and fid in self.items_by_id:
                    stale_elsewhere.append(fid)
            if stale_elsewhere:
                self._remove_nodes_locked(stale_elsewhere)
            for did, nd in raw_dirs.items():
                if did not in reach:
                    orphans += 1
                    continue
                self.items_by_id[did] = nd
                self.folder_ids.add(did)
                added_dirs.add(did)
                lst = self.children_by_parent.setdefault(nd["parent_id"], [])
                if did not in lst:
                    lst.append(did)
            n_files = 0
            for f in files:
                if bool(f.get("is_dir")):
                    continue
                nf = _norm_node(f, cid_s)
                if nf is None:
                    continue
                if nf["parent_id"] not in reach:
                    orphans += 1
                    continue
                if "is_top" not in f and nf["id"] in old_top_ids:
                    nf["is_top"] = 1
                self.items_by_id[nf["id"]] = nf
                lst = self.children_by_parent.setdefault(nf["parent_id"], [])
                if nf["id"] not in lst:
                    lst.append(nf["id"])
                n_files += 1
            for d in list(self.dirty_cids):
                if d == cid_s or d in added_dirs:
                    self.dirty_cids.discard(d)
            self._compute_folder_stats()
            self._touch_locked()
            return {
                "added_dirs": added_dirs,
                "removed_dirs": removed_dirs - added_dirs,
                "files": n_files,
                "dirs": len(added_dirs),
                "orphans": orphans,
            }

    def _compute_folder_stats(self) -> None:
        order: list[str] = []
        visited: set[str] = {self.root_cid}
        stack: list[str] = [self.root_cid]
        while stack:
            cur = stack.pop()
            order.append(cur)
            for child_id in self.children_by_parent.get(cur, ()):
                it = self.items_by_id.get(child_id)
                if it is not None and it["is_dir"] and child_id not in visited:
                    visited.add(child_id)
                    stack.append(child_id)

        self.folder_stats = {}
        self.folder_mtime = {}
        for cid in reversed(order):
            tot_bytes = 0
            tot_files = 0
            tot_dirs = 0
            own_it = self.items_by_id.get(cid)
            max_mt = self.root_mtime if cid == self.root_cid else (int(own_it["mtime"] or 0) if own_it else 0)
            for child_id in self.children_by_parent.get(cid, ()):
                it = self.items_by_id.get(child_id)
                if it is None:
                    continue
                if it["is_dir"]:
                    tot_dirs += 1
                    sb, sf, sd = self.folder_stats.get(child_id, (0, 0, 0))
                    tot_bytes += sb
                    tot_files += sf
                    tot_dirs += sd
                    cmt = max(int(it.get("mtime") or 0), int(self.folder_mtime.get(child_id, 0)))
                    if cmt > max_mt:
                        max_mt = cmt
                else:
                    tot_files += 1
                    tot_bytes += it["size"]
                    fmt = int(it.get("mtime") or 0) or int(it.get("ctime") or 0)
                    if fmt > max_mt:
                        max_mt = fmt
            self.folder_stats[cid] = (tot_bytes, tot_files, tot_dirs)
            self.folder_mtime[cid] = max_mt

    # ------------------------------------------------------------ 只读查询

    def _decorate_item(self, it: dict[str, Any]) -> dict[str, Any]:
        out = dict(it)
        if out["is_dir"]:
            sb, sf, sd = self.folder_stats.get(out["id"], (0, 0, 0))
            out["size"] = sb
            out["file_count"] = sf
            out["folder_count"] = sd
            out["size_ready"] = True
            if not out.get("mtime"):
                out["mtime"] = int(self.folder_mtime.get(out["id"], 0))
        elif not out.get("mtime") and out.get("ctime"):
            out["mtime"] = int(out["ctime"])
        return out

    def get_ancestors(self, cid: str) -> list[dict[str, str]]:
        """返回包含 cid 自身的完整路径链 [{cid, name}, ...]。"""
        cid_s = str(cid)
        if cid_s == self.root_cid:
            return [dict(n) for n in self.root_path]
        rel: list[dict[str, str]] = []
        visited: set[str] = set()
        cur = cid_s
        for _ in range(64):
            if not cur or cur in visited or cur == self.root_cid:
                break
            visited.add(cur)
            it = self.items_by_id.get(cur)
            if it is None:
                break
            if it["is_dir"]:
                rel.append({"cid": it["id"], "name": it["name"]})
            cur = it["parent_id"]
        rel.reverse()
        return [dict(n) for n in self.root_path] + rel

    def get_item_info(self, fid: str) -> Optional[dict[str, Any]]:
        """返回与 P115ApiClient.get_item_info() 完全兼容的详情字典（paths 为父级祖先链）。"""
        fid_s = str(fid or "").strip()
        if not fid_s:
            return None
        with self._op_lock:
            if fid_s == self.root_cid:
                sb, sf, sd = self.folder_stats.get(fid_s, (0, 0, 0))
                parent_paths = [dict(n) for n in self.root_path[:-1]] if self.root_path else []
                return {
                    "id": fid_s,
                    "name": self.root_name,
                    "is_dir": True,
                    "size": sb,
                    "size_text": "",
                    "file_count": sf,
                    "folder_count": sd,
                    "size_ready": True,
                    "ctime": self.root_ctime,
                    "mtime": self.root_mtime or int(self.folder_mtime.get(fid_s, 0)),
                    "open_time": 0,
                    "play_long": 0,
                    "pickcode": "",
                    "sha1": "",
                    "paths": parent_paths,
                }
            it = self.items_by_id.get(fid_s)
            if it is None:
                return None
            parent_paths = self.get_ancestors(it["parent_id"])
            if it["is_dir"]:
                sb, sf, sd = self.folder_stats.get(fid_s, (0, 0, 0))
                return {
                    "id": fid_s,
                    "name": it["name"],
                    "is_dir": True,
                    "size": sb,
                    "size_text": "",
                    "file_count": sf,
                    "folder_count": sd,
                    "size_ready": True,
                    "ctime": it["ctime"],
                    "mtime": it["mtime"] or int(self.folder_mtime.get(fid_s, 0)),
                    "open_time": 0,
                    "play_long": 0,
                    "pickcode": it["pickcode"],
                    "sha1": "",
                    "paths": parent_paths,
                }
            return {
                "id": fid_s,
                "name": it["name"],
                "is_dir": False,
                "size": it["size"],
                "size_text": "",
                "file_count": 0,
                "folder_count": 0,
                "ctime": it["ctime"],
                "mtime": it["mtime"],
                "open_time": 0,
                "play_long": 0,
                "pickcode": it["pickcode"],
                "sha1": it["sha1"],
                "paths": parent_paths,
            }

    @staticmethod
    def _sort_items(
        raw_items: list[dict[str, Any]], *, order: str, asc: bool, folders_first: bool
    ) -> list[dict[str, Any]]:
        def _sort_key(it: dict[str, Any]) -> Any:
            nm = natural_name_sort_key(it.get("name") or "")
            if order == "file_size":
                return (int(it.get("size") or 0), nm)
            if order == "user_utime":
                return (int(it.get("mtime") or 0), nm)
            if order == "file_type":
                return ("" if it["is_dir"] else str(it.get("ext") or ""), nm)
            return nm

        def _sort_one(group: list[dict[str, Any]]) -> list[dict[str, Any]]:
            top_g = [x for x in group if int(x.get("is_top") or 0)]
            norm_g = [x for x in group if not int(x.get("is_top") or 0)]
            top_g.sort(key=_sort_key, reverse=not asc)
            norm_g.sort(key=_sort_key, reverse=not asc)
            return top_g + norm_g

        if folders_first:
            dirs = [x for x in raw_items if x["is_dir"]]
            files = [x for x in raw_items if not x["is_dir"]]
            return _sort_one(dirs) + _sort_one(files)
        return _sort_one(list(raw_items))

    def patch_top(self, fids: Sequence[str], *, top: bool) -> bool:
        """原地修补内存子树内指定条目的 is_top 标记（0 API）。"""
        val = 1 if top else 0
        changed = False
        with self._op_lock:
            for fid in fids:
                it = self.items_by_id.get(str(fid))
                if it is not None and int(it.get("is_top") or 0) != val:
                    it["is_top"] = val
                    changed = True
            if changed:
                self.rev += 1
                self.modified_at = time.time()
                self._filter_cache.clear()
        return changed

    def list_folder(
        self,
        cid: str,
        *,
        offset: int = 0,
        limit: int = 100,
        order: str = "file_name",
        asc: bool = True,
        folders_first: bool = True,
        dirs_only: bool = False,
    ) -> dict[str, Any]:
        cid_s = str(cid)
        with self._op_lock:
            cids = self.children_by_parent.get(cid_s, ())
            raw_items = [self._decorate_item(self.items_by_id[c]) for c in cids if c in self.items_by_id]
            anc = self.get_ancestors(cid_s)
        if dirs_only:
            raw_items = [x for x in raw_items if x["is_dir"]]
        merged = self._sort_items(raw_items, order=order, asc=asc, folders_first=folders_first)
        total = len(merged)
        off = max(0, int(offset or 0))
        lim = max(1, int(limit or 100))
        return {
            "cid": cid_s,
            "count": total,
            "path": anc,
            "items": merged[off : off + lim],
            "offset": off,
            "limit": lim,
        }

    def list_folder_all(
        self,
        cid: str,
        *,
        order: str = "file_name",
        asc: bool = True,
        folders_first: bool = True,
        dirs_only: bool = False,
    ) -> Optional[dict[str, Any]]:
        """一次加锁与排序返回指定目录的全部直接子项（供平面显示零重复排序批量遍历）。"""
        cid_s = str(cid)
        with self._op_lock:
            if cid_s not in self.folder_ids:
                return None
            cids = self.children_by_parent.get(cid_s, ())
            raw_items = [self._decorate_item(self.items_by_id[c]) for c in cids if c in self.items_by_id]
            anc = self.get_ancestors(cid_s)
        if dirs_only:
            raw_items = [x for x in raw_items if x["is_dir"]]
        merged = self._sort_items(raw_items, order=order, asc=asc, folders_first=folders_first)
        return {
            "cid": cid_s,
            "count": len(merged),
            "path": anc,
            "items": merged,
        }

    def search_subtree(
        self,
        cid: str,
        keyword: str,
        *,
        offset: int = 0,
        limit: int = 100,
    ) -> Optional[dict[str, Any]]:
        """在已缓存的子树内存快照内做 0-API 递归文件名搜索（忽略大小写，支持空格多关键词与匹配）。"""
        cid_s = str(cid)
        kw_low = str(keyword or "").strip().lower()
        if not kw_low:
            return None
        tokens = [t for t in kw_low.split() if t]
        if not tokens:
            return None
        with self._op_lock:
            if cid_s not in self.folder_ids:
                return None
            matched: list[dict[str, Any]] = []
            queue: deque[str] = deque([cid_s])
            visited: set[str] = {cid_s}
            while queue:
                cur = queue.popleft()
                for child_id in self.children_by_parent.get(cur, ()):
                    it = self.items_by_id.get(child_id)
                    if it is None:
                        continue
                    name_low = str(it.get("name") or "").lower()
                    if all(tok in name_low for tok in tokens):
                        matched.append(self._decorate_item(it))
                    if it.get("is_dir") and child_id not in visited:
                        visited.add(child_id)
                        queue.append(child_id)
            anc = self.get_ancestors(cid_s)
        merged = self._sort_items(matched, order="file_name", asc=True, folders_first=True)
        total = len(merged)
        off = max(0, int(offset or 0))
        lim = max(1, int(limit or 100))
        return {
            "cid": cid_s,
            "count": total,
            "path": anc,
            "items": merged[off : off + lim],
            "offset": off,
            "limit": lim,
        }

    def filter_files(
        self,
        cid: str,
        spec: Any,
        *,
        offset: int = 0,
        limit: int = 100,
        order: str = "file_name",
        asc: bool = True,
    ) -> Optional[dict[str, Any]]:
        """在已缓存的子树内存快照内做 0-API 递归文件筛选，带 rev 绑定的 LRU(4) 排序缓存与去重 rel_nodes。"""
        cid_s = str(cid)
        eff_order = str(order or "file_name").strip()
        if eff_order not in ("file_name", "file_size", "user_utime", "file_type"):
            eff_order = "file_name"
        off = max(0, int(offset or 0))
        lim = max(1, int(limit or 100))
        cache_key = (cid_s, spec.cache_key, eff_order, bool(asc))

        with self._op_lock:
            if cid_s not in self.folder_ids:
                return None
            hit = self._filter_cache.get(cache_key)
            if hit is not None and hit[0] == self.rev:
                self._filter_cache.move_to_end(cache_key)
                ordered_ids = hit[1]
            else:
                matched: list[dict[str, Any]] = []
                queue: deque[str] = deque([cid_s])
                visited: set[str] = {cid_s}
                while queue:
                    cur = queue.popleft()
                    for child_id in self.children_by_parent.get(cur, ()):
                        it = self.items_by_id.get(child_id)
                        if it is None:
                            continue
                        if it.get("is_dir"):
                            if child_id not in visited:
                                visited.add(child_id)
                                queue.append(child_id)
                        elif spec.matches(it.get("name") or "", is_dir=False):
                            matched.append(self._decorate_item(it))
                sorted_items = self._sort_items(matched, order=eff_order, asc=bool(asc), folders_first=False)
                ordered_ids = tuple(x["id"] for x in sorted_items)
                self._filter_cache[cache_key] = (self.rev, ordered_ids)
                self._filter_cache.move_to_end(cache_key)
                while len(self._filter_cache) > 4:
                    self._filter_cache.popitem(last=False)

            anc = self.get_ancestors(cid_s)
            total = len(ordered_ids)
            page_ids = ordered_ids[off : off + lim]
            rel_cache: dict[str, list[dict[str, str]]] = {cid_s: []}
            page_items: list[dict[str, Any]] = []
            for fid in page_ids:
                it = self.items_by_id.get(fid)
                if it is None:
                    continue
                dec = self._decorate_item(it)
                pid = str(dec.get("parent_id") or cid_s)
                if pid not in rel_cache:
                    full_anc = self.get_ancestors(pid)
                    idx_r = next((i for i, nd in enumerate(full_anc) if nd.get("cid") == cid_s), -1)
                    rel_cache[pid] = [dict(nd) for nd in full_anc[idx_r + 1 :]] if idx_r >= 0 else []
                dec["rel_nodes"] = [dict(nd) for nd in rel_cache[pid]]
                page_items.append(dec)

        next_off = off + len(page_items)
        return {
            "cid": cid_s,
            "count": total,
            "path": anc,
            "items": page_items,
            "offset": off,
            "limit": lim,
            "next_offset": next_off,
            "has_more": next_off < total,
        }


# fetch_bundle_fn(root_cid, max_files, max_dirs) -> Optional[dict(dirs, files, root_info)]
# 返回 None 表示超过阈值，跳过平铺；返回 {"aborted": True} 表示风控冷却等临时中止；返回字典则构造 P115SubtreeSnapshot
FetchBundleFn = Callable[[str, int, int], Optional[dict[str, Any]]]


class P115SubtreeCache:
    """115 非根目录子目录 LRU + 单飞后台预热缓存（每树独立 rev / dirty / 写日志）。"""

    def __init__(
        self,
        *,
        ttl: float = _DEFAULT_SUBTREE_TTL,
        max_subtrees: int = _MAX_CACHED_SUBTREES,
        max_files: int = _MAX_SUBTREE_FILES,
        max_dirs: int = _MAX_SUBTREE_DIRS,
        logger: Optional[Callable[[str], None]] = None,
    ):
        self._ttl = max(60.0, float(ttl))
        self._max = max(2, int(max_subtrees))
        self._max_files = max(500, int(max_files))
        self._max_dirs = max(200, int(max_dirs))
        self._logger = logger

        self._lock = threading.Lock()
        self._warm_sem = threading.Semaphore(_MAX_CONCURRENT_WARMUPS)
        self._large_warm_lock = threading.Lock()  # 全局同时最多 1 个 >2.5万文件的永久缓存大目录慢速平铺
        self._trees: OrderedDict[str, P115SubtreeSnapshot] = OrderedDict()
        self._cid_to_root: dict[str, str] = {}
        # 进行中的建树：root_cid -> token；以及每棵建树独立写日志（期间写操作触及的 cid 集合）
        self._warming: dict[str, int] = {}
        self._warm_logs: dict[str, set[str]] = {}
        self._warm_tokens = itertools.count(1)
        self._warm_pending = 0
        self._oversized: dict[str, float] = {}
        self._orphan_backoff: dict[str, float] = {}
        # 仅在 clear()（账号切换 / 全量清缓存）时递增：中止此前发起的全部建树，绝不因普通写操作递增
        self._gen = 0
        self._busy_fn: Optional[Callable[[], bool]] = None

    def _log(self, msg: str) -> None:
        if self._logger:
            try:
                self._logger(msg)
            except Exception:
                pass

    def set_busy_fn(self, fn: Optional[Callable[[], bool]]) -> None:
        """注入外部写入感知（如 tidy_runner.is_cloud_writing）：整理/合并执行期间新建树排队等待，保持 warming 状态。"""
        self._busy_fn = fn

    def is_external_busy(self) -> bool:
        fn = self._busy_fn
        if fn is None:
            return False
        try:
            return bool(fn())
        except Exception:
            return False

    # ------------------------------------------------------------ 内部索引维护

    def _evict_locked(self, root_cid: str) -> None:
        old = self._trees.pop(root_cid, None)
        if old is not None:
            orphaned = [c for c in old.folder_ids if self._cid_to_root.get(c) == root_cid]
            for c in orphaned:
                self._cid_to_root.pop(c, None)
            # 嵌套场景：被淘汰的是父树时，把仍由其他内存树覆盖的目录重新指回该树
            if orphaned and self._trees:
                for r, t in self._trees.items():
                    for c in orphaned:
                        if c in t.folder_ids and c not in self._cid_to_root:
                            self._cid_to_root[c] = r

    def _reindex_tree_locked(self, root_cid: str) -> None:
        tree = self._trees.get(root_cid)
        if tree is None:
            return
        for c in [c for c, r in self._cid_to_root.items() if r == root_cid and c not in tree.folder_ids]:
            self._cid_to_root.pop(c, None)
        for c in tree.folder_ids:
            cur = self._cid_to_root.get(c)
            if cur is None or cur not in self._trees or cur == root_cid:
                self._cid_to_root[c] = root_cid
            else:
                # 嵌套：优先指向范围更大的父树
                other = self._trees.get(cur)
                if other is not None and len(tree.folder_ids) > len(other.folder_ids):
                    self._cid_to_root[c] = root_cid

    def _record_write_locked(self, cids: Iterable[str]) -> None:
        if not self._warm_logs:
            return
        clean = {str(c) for c in cids if str(c or "").strip() and str(c) != "0"}
        if not clean:
            return
        for log in self._warm_logs.values():
            if len(log) < _WARM_LOG_CAP:
                log.update(clean)

    def record_external_write(self, cids: Iterable[str]) -> None:
        """记录一次外部写入（整理/合并/秒传/面板写失败兜底等）触及的 cid，供进行中的建树入库前回放标脏。"""
        with self._lock:
            self._record_write_locked(cids)

    # ------------------------------------------------------------ 查询

    def find_tree(self, cid: str) -> Optional[P115SubtreeSnapshot]:
        cid_s = str(cid or "").strip()
        if not cid_s or cid_s == "0":
            return None
        now = time.monotonic()
        with self._lock:
            root_cid = self._cid_to_root.get(cid_s)
            if not root_cid:
                return None
            tree = self._trees.get(root_cid)
            if tree is None:
                self._cid_to_root.pop(cid_s, None)
                return None
            if tree.is_expired(now):
                self._evict_locked(root_cid)
                return None
            self._trees.move_to_end(root_cid)
            return tree

    def get_tree_by_root(self, root_cid: str) -> Optional[P115SubtreeSnapshot]:
        r = str(root_cid or "").strip()
        with self._lock:
            t = self._trees.get(r)
            if t is not None and t.is_expired():
                self._evict_locked(r)
                return None
            return t

    def find_trees_containing(self, cid: str) -> list[P115SubtreeSnapshot]:
        """返回所有包含该目录或条目的内存树（含嵌套父树）。"""
        c = str(cid or "").strip()
        if not c or c == "0":
            return []
        with self._lock:
            trees = list(self._trees.values())
        return [t for t in trees if c in t.folder_ids or c in t.items_by_id]

    def all_trees(self) -> list[P115SubtreeSnapshot]:
        with self._lock:
            return list(self._trees.values())

    def find_item(self, fid: str) -> Optional[dict[str, Any]]:
        fid_s = str(fid or "").strip()
        if not fid_s or fid_s == "0":
            return None
        now = time.monotonic()
        with self._lock:
            trees = list(self._trees.values())
        for tree in reversed(trees):
            if tree.is_expired(now):
                continue
            hit = tree.get_item_info(fid_s)
            if hit is not None:
                return hit
        return None

    def find_root_cid_for(self, cid: str) -> str:
        cid_s = str(cid or "").strip()
        with self._lock:
            return self._cid_to_root.get(cid_s, "")

    # ------------------------------------------------------------ 装载 / 入库

    def put_loaded_snapshot(self, root_cid: str, snap: P115SubtreeSnapshot) -> P115SubtreeSnapshot:
        """
        装载磁盘快照到内存（带版本校验，防旧盘覆写新内存）：
          - 内存已有同根树：保留内存版本（内存永远不旧于其落盘版本），返回内存树；
          - 内存已有覆盖该根的父树：返回父树，不重复装载子树；
          - 内存中被该快照覆盖的子树若比快照更新（modified_at 更晚），先把子树内容嫁接进快照再淘汰子树。
        """
        rcid = str(root_cid or "").strip()
        if not rcid or rcid == "0":
            return snap
        grafts: list[P115SubtreeSnapshot] = []
        with self._lock:
            existing = self._trees.get(rcid)
            if existing is not None and not existing.is_expired():
                self._trees.move_to_end(rcid)
                return existing
            parent_root = self._cid_to_root.get(rcid)
            if parent_root and parent_root != rcid:
                parent = self._trees.get(parent_root)
                if parent is not None and not parent.is_expired() and rcid in parent.folder_ids:
                    return parent
            for old_root in list(self._trees.keys()):
                if old_root == rcid:
                    self._evict_locked(old_root)
                elif old_root in snap.folder_ids:
                    child = self._trees[old_root]
                    if child.modified_at > snap.modified_at:
                        grafts.append(child)
                    self._evict_locked(old_root)
        for child in grafts:
            try:
                with child._op_lock:
                    payload = child.to_disk_dict()
                snap.replace_subtree(child.root_cid, payload["dirs"], payload["files"])
                if child.dirty_cids:
                    snap.mark_dirty(child.dirty_cids)
            except Exception:
                snap.mark_dirty([child.root_cid])
        with self._lock:
            existing = self._trees.get(rcid)
            if existing is not None:
                return existing
            self._trees[rcid] = snap
            self._trees.move_to_end(rcid)
            self._reindex_tree_locked(rcid)
            self._trim_lru_locked()
        return snap

    def update_ttl_for_cid(self, cid: str, new_ttl: float) -> Optional[P115SubtreeSnapshot]:
        cid_s = str(cid or "").strip()
        eff = max(0.0, float(new_ttl))
        with self._lock:
            # 仅当该目录本身就是某棵内存子树的根时直接更新其 TTL，避免修改子目录时误影响更上层祖先子树
            tree = self._trees.get(cid_s)
            if tree is None:
                return None
            tree.ttl = eff
            return tree

    def clear_volatile(self) -> int:
        """仅淘汰非永久（ttl > 0）的内存子树，永久缓存（ttl=0）与进行中的后台预热不受影响。"""
        removed = 0
        with self._lock:
            for root_cid in list(self._trees.keys()):
                if self._trees[root_cid].ttl > 0.0:
                    self._evict_locked(root_cid)
                    removed += 1
        return removed

    # ------------------------------------------------------------ 原地修补（每树独立 rev，绝不递增全局版本号）

    def patch_rename(self, fid: str, new_name: str) -> list[P115SubtreeSnapshot]:
        """原地同步重命名到所有相关内存子树（0 API），返回发生变更的快照列表供防抖覆写磁盘。"""
        modified: list[P115SubtreeSnapshot] = []
        with self._lock:
            self._record_write_locked([fid])
            for tree in self._trees.values():
                if tree.apply_rename(fid, new_name):
                    modified.append(tree)
        return modified

    def patch_insert(self, nodes: Sequence[Mapping[str, Any]], dst_cid: str) -> list[P115SubtreeSnapshot]:
        """原地同步新增目录/文件到所有包含 dst_cid 的内存子树（含嵌套父树，0 API）。"""
        dst_s = str(dst_cid or "0").strip() or "0"
        modified: list[P115SubtreeSnapshot] = []
        with self._lock:
            self._record_write_locked([dst_s, *(str(n.get("id") or "") for n in nodes)])
            for root_cid, tree in list(self._trees.items()):
                if dst_s not in tree.folder_ids:
                    continue
                ch, _added = tree.apply_insert_nodes(nodes, dst_s)
                if ch:
                    self._reindex_tree_locked(root_cid)
                    modified.append(tree)
        return modified

    def patch_delete(self, fids: Sequence[str]) -> tuple[list[P115SubtreeSnapshot], list[str]]:
        """原地同步删除到所有相关内存子树并重算目录大小（0 API）；返回 (已修补的快照, 树根本身在云端被删除的根 cid)。"""
        modified: list[P115SubtreeSnapshot] = []
        evicted: list[str] = []
        with self._lock:
            parents: set[str] = set()
            for t in self._trees.values():
                for f in fids:
                    it = t.items_by_id.get(str(f))
                    if it is not None:
                        parents.add(it["parent_id"])
            self._record_write_locked([*fids, *parents])
            for root_cid in list(self._trees.keys()):
                tree = self._trees[root_cid]
                ch, root_del, _rem_dirs = tree.apply_delete(fids)
                if root_del:
                    self._evict_locked(root_cid)
                    evicted.append(root_cid)
                    self._log(f"[hub115-cache] 树根或其祖先已在云端被删除，淘汰内存树 root={root_cid}")
                elif ch:
                    self._reindex_tree_locked(root_cid)
                    modified.append(tree)
        return modified, evicted

    def patch_move(
        self,
        moved_items: Sequence[Mapping[str, Any]],
        dst_cid: str,
        *,
        dst_path_nodes: Optional[Sequence[Mapping[str, str]]] = None,
    ) -> tuple[list[P115SubtreeSnapshot], list[str]]:
        """
        原地同步移动操作到所有相关内存子树（0 API）：
          - 同树内部移动：直接改父子指针并重算大小；
          - 跨已缓存子树移动：从源树摘除整个文件/目录子树并移植到目标树；
          - 从外部移入单文件：直接插入目标树；
          - 从外部未缓存区域移入目录：插入目录节点 + 标脏（排队定点嫁接其内容），**不再淘汰整树**；
          - 树根或其祖先被移动：按 dst_path_nodes 原地改写根路径链（未提供时仅从内存移除该树，绝不删盘）。
        返回 (已修补快照, 仅从内存移除的根 cid 列表)。
        """
        dst_s = str(dst_cid or "0").strip() or "0"
        fids = [str(it.get("id") or "").strip() for it in moved_items if str(it.get("id") or "").strip()]
        fid_set = set(fids)
        modified_map: dict[str, P115SubtreeSnapshot] = {}
        mem_evicted: list[str] = []
        transplants: dict[str, list[dict[str, Any]]] = {}

        with self._lock:
            src_parents: set[str] = set()
            for t in self._trees.values():
                for f in fids:
                    it = t.items_by_id.get(f)
                    if it is not None:
                        src_parents.add(it["parent_id"])
            for it in moved_items:
                if it.get("parent_id"):
                    src_parents.add(str(it["parent_id"]))
            self._record_write_locked([dst_s, *fids, *src_parents])

            # 1) 若某棵缓存树的根或祖先本身被移动，其路径链已变 -> 原地改写根路径（内容依然有效）
            moved_tree_roots: dict[str, P115SubtreeSnapshot] = {}
            for root_cid in list(self._trees.keys()):
                tree = self._trees[root_cid]
                hit_ids = (tree.ancestor_cids & fid_set) | ({root_cid} & fid_set)
                if not hit_ids:
                    continue
                if root_cid in fid_set:
                    moved_tree_roots[root_cid] = tree
                if dst_path_nodes is not None:
                    rp = list(tree.root_path)
                    idx = next((i for i, n in enumerate(rp) if n.get("cid") in fid_set), None)
                    if idx is None:
                        tail = [{"cid": tree.root_cid, "name": tree.root_name}]
                    else:
                        tail = rp[idx:]
                    tree.update_root_path([*[dict(n) for n in dst_path_nodes], *tail])
                    modified_map[root_cid] = tree
                else:
                    self._evict_locked(root_cid)
                    mem_evicted.append(root_cid)

            # 2) 处理同树移动与移出源树（顺带收集完整子树节点用于跨树移植）
            same_tree_handled: set[str] = set()
            for root_cid, tree in list(self._trees.items()):
                present = [f for f in fids if f in tree.items_by_id]
                if not present:
                    continue
                if dst_s in tree.folder_ids:
                    if tree.apply_move_within(present, dst_s):
                        modified_map[root_cid] = tree
                    same_tree_handled.add(root_cid)
                else:
                    with tree._op_lock:
                        ext_map, _rem_dirs = tree._remove_nodes_locked(present)
                        if ext_map:
                            tree._compute_folder_stats()
                            tree._touch_locked()
                    if ext_map:
                        self._reindex_tree_locked(root_cid)
                        modified_map[root_cid] = tree
                        for top_id, nodes in ext_map.items():
                            if top_id not in transplants:
                                transplants[top_id] = nodes

            # 2b) 被移动的目录本身就是某棵独立缓存树的根：其完整内容可直接移植进目标父树
            for mroot, mtree in moved_tree_roots.items():
                if mroot in transplants:
                    continue
                with mtree._op_lock:
                    bundle = [
                        {
                            "id": mroot,
                            "parent_id": dst_s,
                            "name": mtree.root_name,
                            "is_dir": True,
                            "ctime": mtree.root_ctime,
                            "mtime": mtree.root_mtime,
                        }
                    ]
                    bundle.extend(dict(v) for v in mtree.items_by_id.values())
                transplants[mroot] = bundle

            # 3) 处理移入目标树（尚未被同树移动覆盖的缓存树）
            for root_cid in list(self._trees.keys()):
                if root_cid in same_tree_handled:
                    continue
                tree = self._trees[root_cid]
                if dst_s not in tree.folder_ids:
                    continue
                insert_batch: list[dict[str, Any]] = []
                unknown_dirs: list[str] = []
                for it in moved_items:
                    fid_i = str(it.get("id") or "").strip()
                    if not fid_i or fid_i == root_cid:
                        continue
                    if not it.get("is_dir"):
                        nd = dict(it)
                        nd["parent_id"] = dst_s
                        insert_batch.append(nd)
                    elif fid_i in transplants:
                        for tn in transplants[fid_i]:
                            tn_copy = dict(tn)
                            if tn_copy.get("id") == fid_i:
                                tn_copy["parent_id"] = dst_s
                                if it.get("name"):
                                    tn_copy["name"] = it.get("name")
                            insert_batch.append(tn_copy)
                    else:
                        # 外部未缓存目录移入：插入目录节点（内容未知）+ 标脏排队嫁接，不再整树淘汰
                        nd = dict(it)
                        nd["parent_id"] = dst_s
                        nd["is_dir"] = True
                        insert_batch.append(nd)
                        unknown_dirs.append(fid_i)
                if insert_batch:
                    ok_ins, _added = tree.apply_insert_nodes(insert_batch, dst_s)
                    if unknown_dirs:
                        tree.mark_dirty(unknown_dirs)
                    if ok_ins:
                        self._reindex_tree_locked(root_cid)
                        modified_map[root_cid] = tree

            # 4) 已被完整移植进父树的独立子树根：从内存移除（其内容已由父树承载）
            for mroot in moved_tree_roots:
                if mroot in self._trees and any(
                    mroot in t.folder_ids for r, t in self._trees.items() if r != mroot
                ):
                    self._evict_locked(mroot)
                    modified_map.pop(mroot, None)
                    mem_evicted.append(mroot)

        return list(modified_map.values()), mem_evicted

    def replay_ops(
        self,
        ops: Sequence[Mapping[str, Any]],
        *,
        out_dirty: Optional[dict[str, set[str]]] = None,
    ) -> tuple[list[P115SubtreeSnapshot], list[str]]:
        """
        0 API 批量回放整理/合并执行器的 ops 摘要（统计只在批末每棵树重算一次，避免数千条 op 各自重算 4 万节点）：
          op = {"op": "rename"|"move"|"delete"|"mkdir", "fid", "pid"(新父目录), "name", "is_dir"?}
          - 树内可解析的 op 原地修补；目标在树内但源条目未缓存的移动 -> 目标目录标脏（随后单目录对账）；
          - 删除树根本身（如清理空源目录恰好是独立树根）-> 返回于 evicted（目录确已不存在）。
        返回 (被修改的快照列表, 被删除的根 cid 列表)。
        """
        modified: dict[str, P115SubtreeSnapshot] = {}
        evicted: list[str] = []
        touched: set[str] = set()
        with self._lock:
            for op in ops:
                kind = str(op.get("op") or "")
                fid = str(op.get("fid") or "").strip()
                if not fid or fid == "0":
                    continue
                pid = str(op.get("pid") or "").strip()
                name = str(op.get("name") or "").strip()
                touched.add(fid)
                if pid:
                    touched.add(pid)
                if kind == "rename":
                    for root_cid, tree in self._trees.items():
                        if name and tree.apply_rename(fid, name, touch=False):
                            modified[root_cid] = tree
                elif kind == "delete":
                    for root_cid in list(self._trees.keys()):
                        tree = self._trees[root_cid]
                        if fid == root_cid or fid in tree.ancestor_cids:
                            self._evict_locked(root_cid)
                            modified.pop(root_cid, None)
                            evicted.append(root_cid)
                            continue
                        if fid in tree.items_by_id:
                            with tree._op_lock:
                                par = tree.items_by_id[fid]["parent_id"]
                                touched.add(par)
                                tree._remove_nodes_locked([fid])
                                # rmdir 等「先记意图后执行」的记录：父目录标脏由对账 1 次 API 复核真实结果
                                if op.get("verify") and par in tree.folder_ids:
                                    tree.dirty_cids.add(par)
                                    if out_dirty is not None:
                                        out_dirty.setdefault(root_cid, set()).add(par)
                            modified[root_cid] = tree
                elif kind == "mkdir":
                    if not pid or not name:
                        continue
                    for root_cid, tree in self._trees.items():
                        if pid in tree.folder_ids and fid not in tree.items_by_id:
                            ok, _ = tree.apply_insert_nodes(
                                [{"id": fid, "parent_id": pid, "name": name, "is_dir": True,
                                  "ctime": int(op.get("ts") or 0), "mtime": int(op.get("ts") or 0)}],
                                pid,
                                recompute=False,
                            )
                            if ok:
                                modified[root_cid] = tree
                elif kind == "move":
                    if not pid:
                        continue
                    bundle: Optional[list[dict[str, Any]]] = None
                    for root_cid, tree in self._trees.items():
                        if fid not in tree.items_by_id:
                            continue
                        with tree._op_lock:
                            touched.add(tree.items_by_id[fid]["parent_id"])
                            if pid in tree.folder_ids:
                                if tree._reparent_locked(fid, pid):
                                    modified[root_cid] = tree
                            else:
                                ext_map, _ = tree._remove_nodes_locked([fid])
                                if ext_map:
                                    modified[root_cid] = tree
                                    if bundle is None:
                                        bundle = ext_map.get(fid)
                        if name and tree.apply_rename(fid, name, touch=False):
                            modified[root_cid] = tree
                    for root_cid, tree in self._trees.items():
                        if pid not in tree.folder_ids or fid in tree.items_by_id:
                            continue
                        if bundle:
                            nodes = []
                            for nd in bundle:
                                cp = dict(nd)
                                if cp.get("id") == fid:
                                    cp["parent_id"] = pid
                                    if name:
                                        cp["name"] = name
                                nodes.append(cp)
                            ok, _ = tree.apply_insert_nodes(nodes, pid, recompute=False)
                            if ok:
                                modified[root_cid] = tree
                        else:
                            with tree._op_lock:
                                if pid not in tree.dirty_cids:
                                    tree.dirty_cids.add(pid)
                                if out_dirty is not None:
                                    out_dirty.setdefault(root_cid, set()).add(pid)
                            modified[root_cid] = tree
            for root_cid, tree in modified.items():
                with tree._op_lock:
                    tree._compute_folder_stats()
                    tree._touch_locked()
                self._reindex_tree_locked(root_cid)
            self._record_write_locked(touched)
        return list(modified.values()), evicted

    def mark_dirty(self, cids: Iterable[str]) -> list[P115SubtreeSnapshot]:
        """把目录（或条目所在父目录）在所有包含它的内存树中标脏，并记入进行中建树的写日志。"""
        clean = [str(c).strip() for c in cids if str(c or "").strip() and str(c).strip() != "0"]
        out: list[P115SubtreeSnapshot] = []
        if not clean:
            return out
        with self._lock:
            self._record_write_locked(clean)
            trees = list(self._trees.values())
        for t in trees:
            if t.mark_dirty(clean):
                out.append(t)
        return out

    def reconcile(
        self, root_cid: str, listings: Mapping[str, Optional[Sequence[Mapping[str, Any]]]]
    ) -> Optional[dict[str, Any]]:
        """对指定内存树执行两阶段单层对账并维护 cid -> root 索引。"""
        tree = self.get_tree_by_root(root_cid)
        if tree is None:
            return None
        res = tree.reconcile_dirs(listings)
        with self._lock:
            if self._trees.get(tree.root_cid) is tree:
                self._reindex_tree_locked(tree.root_cid)
        return res

    def graft(
        self,
        root_cid: str,
        cid: str,
        dirs: Sequence[Mapping[str, Any]],
        files: Sequence[Mapping[str, Any]],
    ) -> Optional[dict[str, Any]]:
        """定点嫁接：替换指定树内某子目录的全部后代并维护索引。"""
        tree = self.get_tree_by_root(root_cid)
        if tree is None:
            return None
        res = tree.replace_subtree(cid, dirs, files)
        with self._lock:
            if self._trees.get(tree.root_cid) is tree:
                self._reindex_tree_locked(tree.root_cid)
        return res

    # ------------------------------------------------------------ LRU / 状态

    def _trim_lru_locked(self) -> None:
        while len(self._trees) > self._max:
            # 优先淘汰非永久子树，避免普通浏览挤掉用户设为永久(0)的大目录
            evict_k = next((k for k, t in self._trees.items() if t.ttl > 0.0), None)
            if evict_k is not None:
                self._evict_locked(evict_k)
            elif len(self._trees) > self._max * 3:
                oldest_k = next(iter(self._trees.keys()))
                self._evict_locked(oldest_k)
            else:
                break

    def is_warming(self, cid: str) -> bool:
        cid_s = str(cid or "").strip()
        with self._lock:
            return cid_s in self._warming

    def is_oversized(self, cid: str) -> bool:
        cid_s = str(cid or "").strip()
        now = time.monotonic()
        with self._lock:
            ov = self._oversized.get(cid_s)
            return ov is not None and (now - ov) < self._ttl

    def clear_oversized(self, cid: str) -> None:
        """用户手动将某大目录设为永久缓存(0)时解除超大熔断黑名单，允许按慢速模式建树落盘。"""
        cid_s = str(cid or "").strip()
        if not cid_s:
            return
        with self._lock:
            self._oversized.pop(cid_s, None)
            self._orphan_backoff.pop(cid_s, None)

    def current_gen(self) -> int:
        with self._lock:
            return self._gen

    def invalidate_cids(self, cids: Iterable[str], *, reason: str = "") -> int:
        """
        淘汰任何包含或位于目标 cids 祖先链/条目下的内存子树（不删盘）。
        仅限用户显式对树根强制刷新 / 清缓存调用；每次淘汰打印 root / 原因 / 调用方观测日志。
        """
        targets = {str(c or "").strip() for c in cids if str(c or "").strip()}
        if not targets:
            return 0
        removed_roots: list[str] = []
        with self._lock:
            for root_cid in list(self._trees.keys()):
                tree = self._trees[root_cid]
                hit = (
                    root_cid in targets
                    or bool(tree.folder_ids & targets)
                    or bool(tree.ancestor_cids & targets)
                    or any(t in tree.items_by_id for t in targets)
                )
                if hit:
                    self._evict_locked(root_cid)
                    removed_roots.append(root_cid)
            for t in targets:
                self._oversized.pop(t, None)
                self._orphan_backoff.pop(t, None)
        if removed_roots:
            try:
                frm: Any = sys._getframe(1)
                caller = f"{os.path.basename(frm.f_code.co_filename)}:{frm.f_code.co_name}:{frm.f_lineno}"
            except Exception:
                caller = "?"
            self._log(
                f"[hub115-cache] 整树淘汰内存子树 roots={','.join(removed_roots)} 原因={reason or '未注明'} | 调用方: {caller}"
            )
        return len(removed_roots)

    def clear(self) -> None:
        with self._lock:
            self._gen += 1
            self._trees.clear()
            self._cid_to_root.clear()
            self._warming.clear()
            self._warm_logs.clear()
            self._oversized.clear()
            self._orphan_backoff.clear()

    def _release_warming_locked(self, root_cid: str, token: int) -> Optional[set[str]]:
        if self._warming.get(root_cid) == token:
            self._warming.pop(root_cid, None)
            return self._warm_logs.pop(root_cid, None)
        return None

    def _store_tree(self, root_cid: str, snap: P115SubtreeSnapshot, token: int, start_gen: int) -> bool:
        with self._lock:
            log = self._release_warming_locked(root_cid, token)
            if self._gen != start_gen:
                return False
            # 回放建树期间积累的写日志：与新树相交的目录（或条目所在父目录）标脏，随后排队对账
            if log:
                hits = [c for c in log if c in snap.folder_ids or c in snap.items_by_id]
                if hits:
                    snap.mark_dirty(hits)
                    self._log(
                        f"[hub115-cache] 建树期间发生 {len(log)} 处写入，其中 {len(hits)} 处与新树相交，已标脏待对账 (root={root_cid})"
                    )
            # 若存在被新树完全覆盖的旧子树（含同根旧树），先淘汰避免冗余占内存
            for old_root in list(self._trees.keys()):
                if old_root == root_cid or old_root in snap.folder_ids:
                    self._evict_locked(old_root)
            self._trees[root_cid] = snap
            self._trees.move_to_end(root_cid)
            self._reindex_tree_locked(root_cid)
            self._trim_lru_locked()
            return True

    def trigger_warmup(
        self,
        root_cid: str,
        root_path: Sequence[Mapping[str, str]],
        *,
        initial_items: Optional[Sequence[Mapping[str, Any]]] = None,
        total_count: int = 0,
        fetch_bundle_fn: FetchBundleFn,
        ttl: Optional[float] = None,
        is_permanent: bool = False,
        on_stored: Optional[Callable[[P115SubtreeSnapshot], None]] = None,
        force_rebuild: bool = False,
    ) -> bool:
        """
        对 115 非根目录子文件夹启动单飞后台预热（返回 True 表示建树进行中 / 已排队）：
          - 普通目录上限 25,000 文件 / 15,000 子目录（防误点超大目录狂刷 API）；
          - 显式设为永久缓存(0)的目录放宽至 150,000 文件 / 50,000 子目录，全局单通道温和节流慢速平铺后永久落盘；
          - force_rebuild=True：即使已有该树也后台全量重建（期间继续用旧树服务，建完原子替换）；
          - 并发槽位忙时排队等待（不静默丢弃）；外部整理/合并写入期间排队暂停；孤儿放弃后退避 120 秒。
        """
        rcid = str(root_cid or "").strip()
        if not rcid or rcid == "0":
            return False
        eff_ttl = self._ttl if ttl is None else max(0.0, float(ttl))
        eff_max_files = _PERM_MAX_SUBTREE_FILES if is_permanent else self._max_files
        eff_max_dirs = _PERM_MAX_SUBTREE_DIRS if is_permanent else self._max_dirs
        now = time.monotonic()
        with self._lock:
            if not force_rebuild:
                existing_root = self._cid_to_root.get(rcid)
                if existing_root:
                    t = self._trees.get(existing_root)
                    if t is not None and not t.is_expired(now):
                        return False
            ov = self._oversized.get(rcid)
            if ov is not None and (now - ov) < self._ttl:
                return False
            ob = self._orphan_backoff.get(rcid)
            if ob is not None and (now - ob) < _ORPHAN_BACKOFF_SEC:
                return False
            if rcid in self._warming:
                return True
            token = next(self._warm_tokens)
            start_gen = self._gen
            self._warming[rcid] = token
            self._warm_logs[rcid] = set()

        # 零额外 API 快路径：若首页已返回全部条目且不含子目录，直接原地成树！（仅当调用方提供了首页条目）
        if initial_items is not None and not force_rebuild:
            init_list = [dict(it) for it in initial_items]
            if total_count <= len(init_list) and not any(bool(it.get("is_dir")) for it in init_list):
                snap = P115SubtreeSnapshot(
                    root_cid=rcid,
                    root_path=root_path,
                    dirs=[],
                    files=init_list,
                    ttl=eff_ttl,
                )
                if self._store_tree(rcid, snap, token, start_gen) and on_stored is not None:
                    try:
                        on_stored(snap)
                    except Exception:
                        pass
                return False
        else:
            init_list = [dict(it) for it in (initial_items or [])]

        with self._lock:
            if self._warm_pending >= _MAX_PENDING_WARMUPS:
                self._release_warming_locked(rcid, token)
                self._log(f"[hub115-drive] 子树预热排队已满（{_MAX_PENDING_WARMUPS}），本次跳过 (cid={rcid})")
                return False
            self._warm_pending += 1

        # 记录首页直接子目录的 mtime/ctime/is_top（list_dirs_flat 返回的目录不含时间戳与置顶标记，可无损合并）
        dir_meta_by_id = {
            str(it.get("id") or ""): (
                int(it.get("mtime") or 0),
                int(it.get("ctime") or 0),
                1 if int(it.get("is_top") or 0) else 0,
            )
            for it in init_list
            if it.get("is_dir") and it.get("id")
        }
        old_top_ids: set[str] = set()
        with self._lock:
            prev_tree = self._trees.get(rcid)
            if prev_tree is not None:
                old_top_ids = {
                    nid for nid, item in prev_tree.items_by_id.items()
                    if int(item.get("is_top") or 0)
                }
        rpath_copy = [dict(n) for n in (root_path or [])]

        def _still_mine() -> bool:
            with self._lock:
                return self._warming.get(rcid) == token and self._gen == start_gen

        def _worker() -> None:
            acquired = False
            try:
                # 外部整理/合并正在写云盘：排队等待其结束再建树（防读到挪动中的不一致数据），保持 warming 状态
                waited = 0.0
                while self.is_external_busy():
                    if waited >= _BUSY_WAIT_MAX_SEC or not _still_mine():
                        with self._lock:
                            self._release_warming_locked(rcid, token)
                        return
                    time.sleep(3.0)
                    waited += 3.0
                # 并发槽位忙时排队等待（最长 30 分钟），绝不静默丢弃
                queued = 0.0
                while not acquired:
                    acquired = self._warm_sem.acquire(timeout=5.0)
                    if not acquired:
                        queued += 5.0
                        if queued >= 1800.0 or not _still_mine():
                            with self._lock:
                                self._release_warming_locked(rcid, token)
                            return
                if not _still_mine():
                    return
                bundle = fetch_bundle_fn(rcid, eff_max_files, eff_max_dirs)
                if bundle is None:
                    with self._lock:
                        self._release_warming_locked(rcid, token)
                        if self._gen == start_gen:
                            self._oversized[rcid] = time.monotonic()
                    return
                if bundle.get("aborted"):
                    with self._lock:
                        self._release_warming_locked(rcid, token)
                    return

                dirs = []
                for d in (bundle.get("dirs") or []):
                    dd = dict(d)
                    did_s = str(dd.get("id") or "")
                    dm = dir_meta_by_id.get(did_s)
                    if dm is not None:
                        if not dd.get("mtime"):
                            dd["mtime"] = dm[0]
                        if not dd.get("ctime"):
                            dd["ctime"] = dm[1]
                        if "is_top" not in dd:
                            dd["is_top"] = dm[2]
                    elif "is_top" not in dd and did_s in old_top_ids:
                        dd["is_top"] = 1
                    dirs.append(dd)

                files_in = []
                for f in (bundle.get("files") or []):
                    if "is_top" not in f and str(f.get("id") or "") in old_top_ids:
                        ff = dict(f)
                        ff["is_top"] = 1
                        files_in.append(ff)
                    else:
                        files_in.append(f)

                snap = P115SubtreeSnapshot(
                    root_cid=rcid,
                    root_path=rpath_copy,
                    dirs=dirs,
                    files=files_in,
                    root_info=bundle.get("root_info"),
                    ttl=eff_ttl,
                )
                # 115 平铺接口偶发夹带极少量幽灵/残留节点（如 5 万项中 3~10 个），已自动剔除；
                # 仅当孤儿数异常偏高（>50 且 >2%）才判为截断不完整放弃入库，并对该 cid 退避 120 秒防连扫
                tot_raw = len(dirs) + len(bundle.get("files") or [])
                if snap.orphan_count > 0:
                    if snap.orphan_count > max(50, int(tot_raw * 0.02)):
                        with self._lock:
                            self._release_warming_locked(rcid, token)
                            self._orphan_backoff[rcid] = time.monotonic()
                        self._log(
                            f"[hub115-drive] 子树快照检测到异常孤儿节点 {snap.orphan_count}/{tot_raw} (cid={rcid})，"
                            f"已放弃入库并退避 {int(_ORPHAN_BACKOFF_SEC)} 秒"
                        )
                        return
                    self._log(
                        f"[hub115-drive] 子树快照已自动剔除 {snap.orphan_count} 个 115 幽灵孤儿节点 (cid={rcid})，正常入库"
                    )
                if self._store_tree(rcid, snap, token, start_gen) and on_stored is not None:
                    try:
                        on_stored(snap)
                    except Exception as exc_s:
                        self._log(f"[hub115-drive] 子树入库回调异常 (cid={rcid}): {exc_s}")
            except Exception as exc:
                with self._lock:
                    self._release_warming_locked(rcid, token)
                self._log(f"[hub115-drive] 子树后台缓存预热跳过 (cid={rcid}): {exc}")
            finally:
                if acquired:
                    self._warm_sem.release()
                with self._lock:
                    self._warm_pending = max(0, self._warm_pending - 1)

        try:
            threading.Thread(
                target=_worker,
                name=f"hub115-p115sub-{rcid}",
                daemon=True,
            ).start()
        except Exception:
            with self._lock:
                self._warm_pending = max(0, self._warm_pending - 1)
                self._release_warming_locked(rcid, token)
            return False
        return True


__all__ = ["P115SubtreeSnapshot", "P115SubtreeCache"]
