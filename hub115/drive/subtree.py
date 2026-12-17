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
  - 任何重命名、移动、删除或手动刷新（force=1）立即按 cid / 祖先链精准失效并递增值版本号，杜绝旧读回填。
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, Optional

from api115.utils import extract_file_ext

_DEFAULT_SUBTREE_TTL = 900.0     # 15 分钟
_MAX_CACHED_SUBTREES = 8         # 最多驻留 8 棵 115 子树
_MAX_SUBTREE_FILES = 25_000      # 普通目录默认上限（防误点超大根目录刷 API）
_MAX_SUBTREE_DIRS = 15_000
_PERM_MAX_SUBTREE_FILES = 150_000  # 显式设为永久缓存(0)的静态大归档目录放宽上限（单通道慢速节流拉取）
_PERM_MAX_SUBTREE_DIRS = 50_000
_MAX_CONCURRENT_WARMUPS = 2      # 全局后台子树预热并发上限，避免挤占 115 读通道配额


class P115SubtreeSnapshot:
    """单棵 115 非根目录子树的只读内存快照，预计算全量文件夹递归大小、文件数与子目录数。"""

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
    ):
        self.root_cid = str(root_cid)
        self.root_path: list[dict[str, str]] = [
            {"cid": str(n.get("cid") or ""), "name": str(n.get("name") or "")}
            for n in (root_path or [])
            if str(n.get("cid") or "").strip()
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

        self.ancestor_cids: set[str] = {n["cid"] for n in self.root_path if n.get("cid")}
        self.ancestor_cids.add(self.root_cid)
        self._op_lock = threading.RLock()

        self.items_by_id: dict[str, dict[str, Any]] = {}
        self.children_by_parent: dict[str, list[str]] = {}
        self.folder_ids: set[str] = {self.root_cid}
        self.orphan_count: int = 0

        raw_dirs: dict[str, dict[str, Any]] = {}
        for d in dirs:
            did = str(d.get("id") or "").strip()
            name = str(d.get("name") or "").strip()
            if not did or not name or did == self.root_cid:
                continue
            pid = str(d.get("parent_id") or "").strip()
            if not pid or pid == "0":
                pid = self.root_cid
            raw_dirs[did] = {
                "id": did,
                "parent_id": pid,
                "name": name,
                "is_dir": True,
                "size": 0,
                "ctime": max(0, int(d.get("ctime") or d.get("ptime") or 0)),
                "mtime": max(0, int(d.get("mtime") or d.get("utime") or 0)),
                "pickcode": str(d.get("pickcode") or ""),
                "sha1": "",
                "ext": "",
            }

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
            fid = str(f.get("id") or "").strip()
            name = str(f.get("name") or "").strip()
            if not fid or not name or bool(f.get("is_dir")):
                continue
            pid = str(f.get("parent_id") or "").strip()
            if not pid or pid == "0":
                pid = self.root_cid
            if pid not in self.folder_ids:
                self.orphan_count += 1
                continue
            norm_f = {
                "id": fid,
                "parent_id": pid,
                "name": name,
                "is_dir": False,
                "size": max(0, int(f.get("size") or 0)),
                "ctime": max(0, int(f.get("ctime") or f.get("ptime") or 0)),
                "mtime": max(0, int(f.get("mtime") or f.get("utime") or 0)),
                "pickcode": str(f.get("pickcode") or ""),
                "sha1": str(f.get("sha1") or "").upper(),
                "ext": extract_file_ext(name).lower(),
            }
            self.items_by_id[fid] = norm_f
            pair = (pid, fid)
            if pair not in seen_child_pairs:
                seen_child_pairs.add(pair)
                self.children_by_parent.setdefault(pid, []).append(fid)

        # folder_stats[cid] = (total_bytes, file_count, folder_count)
        self.folder_stats: dict[str, tuple[int, int, int]] = {}
        # folder_mtime[cid] = 目录自身或子树内最新文件/子目录修改时间（0 API 补齐 list_dirs_flat 缺省时间戳）
        self.folder_mtime: dict[str, int] = {}
        self._compute_folder_stats()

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
                        }
                    )
            return {
                "root_cid": self.root_cid,
                "root_path": [dict(n) for n in self.root_path],
                "root_info": {"name": self.root_name, "ctime": self.root_ctime, "mtime": self.root_mtime},
                "dirs": dirs_out,
                "files": files_out,
            }

    def apply_rename(self, fid: str, new_name: str) -> bool:
        """原地同步重命名（0 API，不触发全量重拉）。"""
        fid_s = str(fid or "").strip()
        nm = str(new_name or "").strip()
        if not fid_s or not nm:
            return False
        changed = False
        with self._op_lock:
            for nd in self.root_path:
                if nd.get("cid") == fid_s:
                    nd["name"] = nm
                    changed = True
            if fid_s == self.root_cid:
                self.root_name = nm
                changed = True
            it = self.items_by_id.get(fid_s)
            if it is not None:
                it["name"] = nm
                if not it["is_dir"]:
                    it["ext"] = extract_file_ext(nm).lower()
                changed = True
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
                    for ch in self.children_by_parent.pop(cur, ()):
                        stack.append(ch)
            if bundle:
                extracted[tid] = bundle
        return extracted, removed_dirs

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
            return True, False, removed_dirs

    def apply_move_within(self, fids: Iterable[str], dst_cid: str) -> bool:
        """同棵子树内部移动：原地调整父子关系并重算目录大小/数量（0 API）。"""
        dst_s = str(dst_cid or "").strip()
        with self._op_lock:
            if dst_s not in self.folder_ids:
                return False
            changed = False
            for raw in fids:
                fid_s = str(raw or "").strip()
                it = self.items_by_id.get(fid_s)
                if it is None or it["parent_id"] == dst_s:
                    continue
                old_pid = it["parent_id"]
                if old_pid in self.children_by_parent:
                    self.children_by_parent[old_pid] = [c for c in self.children_by_parent[old_pid] if c != fid_s]
                it["parent_id"] = dst_s
                lst = self.children_by_parent.setdefault(dst_s, [])
                if fid_s not in lst:
                    lst.append(fid_s)
                changed = True
            if changed:
                self._compute_folder_stats()
            return changed

    def apply_insert_nodes(self, nodes: Sequence[Mapping[str, Any]], dst_cid: str) -> tuple[bool, set[str]]:
        """原地插入移入的单文件或从另一棵已缓存子树移植过来的完整目录子项，并重算目录大小/数量。"""
        dst_s = str(dst_cid or "").strip()
        added_dirs: set[str] = set()
        with self._op_lock:
            if dst_s not in self.folder_ids or not nodes:
                return False, added_dirs
            changed = False
            for raw in nodes:
                nid = str(raw.get("id") or "").strip()
                name = str(raw.get("name") or "").strip()
                if not nid or not name or nid == self.root_cid:
                    continue
                is_dir = bool(raw.get("is_dir"))
                pid = str(raw.get("parent_id") or dst_s).strip() or dst_s
                norm = {
                    "id": nid,
                    "parent_id": pid,
                    "name": name,
                    "is_dir": is_dir,
                    "size": 0 if is_dir else max(0, int(raw.get("size") or 0)),
                    "ctime": max(0, int(raw.get("ctime") or 0)),
                    "mtime": max(0, int(raw.get("mtime") or 0)),
                    "pickcode": str(raw.get("pickcode") or ""),
                    "sha1": "" if is_dir else str(raw.get("sha1") or "").upper(),
                    "ext": "" if is_dir else extract_file_ext(name).lower(),
                }
                if nid in self.items_by_id:
                    old_p = self.items_by_id[nid]["parent_id"]
                    if old_p in self.children_by_parent:
                        self.children_by_parent[old_p] = [c for c in self.children_by_parent[old_p] if c != nid]
                self.items_by_id[nid] = norm
                if is_dir:
                    self.folder_ids.add(nid)
                    added_dirs.add(nid)
                lst = self.children_by_parent.setdefault(pid, [])
                if nid not in lst:
                    lst.append(nid)
                changed = True
            if changed:
                self._compute_folder_stats()
            return changed, added_dirs

    @classmethod
    def from_disk_dict(cls, data: Mapping[str, Any], *, ttl: float, age_sec: float = 0.0) -> "P115SubtreeSnapshot":
        return cls(
            root_cid=str(data.get("root_cid") or ""),
            root_path=data.get("root_path") or [],
            dirs=data.get("dirs") or [],
            files=data.get("files") or [],
            root_info=data.get("root_info") or {},
            ttl=ttl,
            built_at=time.monotonic() - max(0.0, float(age_sec)),
        )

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

        def _sort_key(it: dict[str, Any]) -> Any:
            nm = str(it.get("name") or "").casefold()
            if order == "file_size":
                return (int(it.get("size") or 0), nm)
            if order == "user_utime":
                return (int(it.get("mtime") or 0), nm)
            if order == "file_type":
                return ("" if it["is_dir"] else str(it.get("ext") or ""), nm)
            return nm

        if folders_first:
            dirs = [x for x in raw_items if x["is_dir"]]
            files = [x for x in raw_items if not x["is_dir"]]
            dirs.sort(key=_sort_key, reverse=not asc)
            files.sort(key=_sort_key, reverse=not asc)
            merged = dirs + files
        else:
            merged = list(raw_items)
            merged.sort(key=_sort_key, reverse=not asc)

        total = len(merged)
        off = max(0, int(offset or 0))
        lim = max(1, min(int(limit or 100), 200))
        return {
            "cid": cid_s,
            "count": total,
            "path": anc,
            "items": merged[off : off + lim],
            "offset": off,
            "limit": lim,
        }


# fetch_bundle_fn(root_cid, max_files, max_dirs) -> Optional[dict(dirs, files, root_info)]
# 返回 None 表示超过阈值或风控冷却中，跳过平铺；返回字典则构造 P115SubtreeSnapshot
FetchBundleFn = Callable[[str, int, int], Optional[dict[str, Any]]]


class P115SubtreeCache:
    """115 非根目录子目录 LRU + 单飞后台预热缓存。"""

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
        self._warming: dict[str, int] = {}
        self._oversized: dict[str, float] = {}
        self._gen = 0

    def _evict_locked(self, root_cid: str) -> None:
        old = self._trees.pop(root_cid, None)
        if old is not None:
            for c in old.folder_ids:
                if self._cid_to_root.get(c) == root_cid:
                    self._cid_to_root.pop(c, None)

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

    def put_loaded_snapshot(self, root_cid: str, snap: P115SubtreeSnapshot) -> None:
        rcid = str(root_cid or "").strip()
        if not rcid or rcid == "0":
            return
        with self._lock:
            for old_root in list(self._trees.keys()):
                if old_root == rcid or old_root in snap.folder_ids:
                    self._evict_locked(old_root)
            self._trees[rcid] = snap
            self._trees.move_to_end(rcid)
            for c in snap.folder_ids:
                self._cid_to_root[c] = rcid
            self._trim_lru_locked()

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
        """仅淘汰非永久（ttl > 0）的内存子树，永久缓存（ttl=0）与进行中的后台预热不受影响（不递增 _gen 防误杀建树）。"""
        removed = 0
        with self._lock:
            for root_cid in list(self._trees.keys()):
                if self._trees[root_cid].ttl > 0.0:
                    self._evict_locked(root_cid)
                    removed += 1
        return removed

    def patch_rename(self, fid: str, new_name: str) -> list[P115SubtreeSnapshot]:
        """原地同步重命名到所有相关内存子树（0 API），返回发生变更的快照列表供异步/实时覆写磁盘。"""
        modified: list[P115SubtreeSnapshot] = []
        with self._lock:
            self._gen += 1
            for tree in self._trees.values():
                if tree.apply_rename(fid, new_name):
                    modified.append(tree)
        return modified

    def patch_insert(self, nodes: Sequence[Mapping[str, Any]], dst_cid: str) -> list[P115SubtreeSnapshot]:
        """原地同步新增目录/文件到覆盖 dst_cid 的内存子树（0 API），返回变更快照供持久化磁盘同步。"""
        dst_s = str(dst_cid or "0").strip() or "0"
        modified: list[P115SubtreeSnapshot] = []
        with self._lock:
            self._gen += 1
            root_cid = self._cid_to_root.get(dst_s)
            if not root_cid:
                return modified
            tree = self._trees.get(root_cid)
            if tree is None:
                return modified
            ch, added_dirs = tree.apply_insert_nodes(nodes, dst_s)
            if ch:
                for dc in added_dirs:
                    self._cid_to_root[dc] = root_cid
                modified.append(tree)
        return modified

    def patch_delete(self, fids: Sequence[str]) -> tuple[list[P115SubtreeSnapshot], list[str]]:
        """原地同步删除到所有相关内存子树并重算目录大小（0 API）；返回 (已修补的快照, 被整体淘汰的根 cid)。"""
        modified: list[P115SubtreeSnapshot] = []
        evicted: list[str] = []
        with self._lock:
            self._gen += 1
            for root_cid in list(self._trees.keys()):
                tree = self._trees[root_cid]
                ch, root_del, rem_dirs = tree.apply_delete(fids)
                if root_del:
                    self._evict_locked(root_cid)
                    evicted.append(root_cid)
                elif ch:
                    for dc in rem_dirs:
                        if self._cid_to_root.get(dc) == root_cid:
                            self._cid_to_root.pop(dc, None)
                    modified.append(tree)
        return modified, evicted

    def patch_move(
        self,
        moved_items: Sequence[Mapping[str, Any]],
        dst_cid: str,
    ) -> tuple[list[P115SubtreeSnapshot], list[str]]:
        """
        原地同步移动操作到所有相关内存子树（0 API）：
          - 同树内部移动：直接改父子指针并重算大小；
          - 跨已缓存子树移动：从源树摘除整个文件/目录子树并移植到目标树；
          - 从外部移入单文件：直接插入目标树；
          - 仅当从外部未缓存区域移入「未知子内容的目录」或树根本身被移动时，才淘汰对应树回退重拉。
        """
        dst_s = str(dst_cid or "0").strip() or "0"
        fids = [str(it.get("id") or "").strip() for it in moved_items if str(it.get("id") or "").strip()]
        fid_set = set(fids)
        modified_map: dict[str, P115SubtreeSnapshot] = {}
        evicted: list[str] = []
        transplants: dict[str, list[dict[str, Any]]] = {}

        with self._lock:
            self._gen += 1
            # 1) 若某棵缓存树的根或祖先本身被移动，其路径链已变 -> 淘汰该树
            for root_cid in list(self._trees.keys()):
                tree = self._trees[root_cid]
                if root_cid in fid_set or bool(tree.ancestor_cids & fid_set):
                    self._evict_locked(root_cid)
                    evicted.append(root_cid)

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
                        ext_map, rem_dirs = tree._remove_nodes_locked(present)
                        if ext_map:
                            tree._compute_folder_stats()
                    if ext_map:
                        for dc in rem_dirs:
                            if self._cid_to_root.get(dc) == root_cid:
                                self._cid_to_root.pop(dc, None)
                        modified_map[root_cid] = tree
                        for top_id, nodes in ext_map.items():
                            if top_id not in transplants:
                                transplants[top_id] = nodes

            # 3) 处理移入目标树（尚未被同树移动覆盖的缓存树）
            for root_cid in list(self._trees.keys()):
                if root_cid in same_tree_handled:
                    continue
                tree = self._trees[root_cid]
                if dst_s not in tree.folder_ids:
                    continue
                insert_batch: list[dict[str, Any]] = []
                need_evict = False
                for it in moved_items:
                    fid_i = str(it.get("id") or "").strip()
                    if not fid_i:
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
                            insert_batch.append(tn_copy)
                    else:
                        # 外部未缓存目录移入已缓存子树，内部子文件未知 -> 仅淘汰目标树
                        need_evict = True
                        break
                if need_evict:
                    self._evict_locked(root_cid)
                    modified_map.pop(root_cid, None)
                    evicted.append(root_cid)
                elif insert_batch:
                    ok_ins, added_dirs = tree.apply_insert_nodes(insert_batch, dst_s)
                    if ok_ins:
                        for dc in added_dirs:
                            self._cid_to_root[dc] = root_cid
                        modified_map[root_cid] = tree

        return list(modified_map.values()), evicted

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

    def clear_oversized(self, cid: str) -> None:
        """用户手动将某大目录设为永久缓存(0)时解除超大熔断黑名单，允许按慢速模式建树落盘。"""
        cid_s = str(cid or "").strip()
        if not cid_s:
            return
        with self._lock:
            self._oversized.pop(cid_s, None)

    def current_gen(self) -> int:
        with self._lock:
            return self._gen

    def invalidate_cids(self, cids: Iterable[str]) -> int:
        """淘汰任何包含或位于目标 cids 祖先链/条目下的子树，并递增 generation 防止旧预热回填。"""
        targets = {str(c or "").strip() for c in cids if str(c or "").strip()}
        if not targets:
            return 0
        removed = 0
        with self._lock:
            self._gen += 1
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
                    removed += 1
            for t in targets:
                self._warming.pop(t, None)
                self._oversized.pop(t, None)
        return removed

    def clear(self) -> None:
        with self._lock:
            self._gen += 1
            self._trees.clear()
            self._cid_to_root.clear()
            self._warming.clear()
            self._oversized.clear()

    def _release_warming_locked(self, root_cid: str, expected_gen: int) -> None:
        if self._warming.get(root_cid) == expected_gen:
            self._warming.pop(root_cid, None)

    def _store_tree(self, root_cid: str, snap: P115SubtreeSnapshot, expected_gen: int) -> bool:
        with self._lock:
            self._release_warming_locked(root_cid, expected_gen)
            if self._gen != expected_gen:
                return False
            # 若存在被新树完全覆盖的旧子树，先淘汰避免冗余占内存
            for old_root in list(self._trees.keys()):
                if old_root == root_cid or old_root in snap.folder_ids:
                    self._evict_locked(old_root)
            self._trees[root_cid] = snap
            self._trees.move_to_end(root_cid)
            for c in snap.folder_ids:
                self._cid_to_root[c] = root_cid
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
    ) -> bool:
        """
        对刚进入的 115 非根目录子文件夹启动单飞后台预热：
          - 普通目录上限 25,000 文件 / 15,000 子目录（防误点超大目录狂刷 API）；
          - 显式设为永久缓存(0)的目录放宽至 150,000 文件 / 50,000 子目录，并以全局单通道温和节流慢速平铺后永久落盘。
        """
        rcid = str(root_cid or "").strip()
        if not rcid or rcid == "0":
            return False
        eff_ttl = self._ttl if ttl is None else max(0.0, float(ttl))
        eff_max_files = _PERM_MAX_SUBTREE_FILES if is_permanent else self._max_files
        eff_max_dirs = _PERM_MAX_SUBTREE_DIRS if is_permanent else self._max_dirs
        now = time.monotonic()
        with self._lock:
            existing_root = self._cid_to_root.get(rcid)
            if existing_root:
                t = self._trees.get(existing_root)
                if t is not None and not t.is_expired(now):
                    return False
            ov = self._oversized.get(rcid)
            if ov is not None and (now - ov) < self._ttl:
                return False
            if rcid in self._warming:
                return True
            my_gen = self._gen
            self._warming[rcid] = my_gen

        init_list = [dict(it) for it in (initial_items or [])]
        # 零额外 API 快路径：若首页已返回全部条目且不含子目录，直接原地成树！
        if total_count <= len(init_list) and not any(bool(it.get("is_dir")) for it in init_list):
            snap = P115SubtreeSnapshot(
                root_cid=rcid,
                root_path=root_path,
                dirs=[],
                files=init_list,
                ttl=eff_ttl,
            )
            if self._store_tree(rcid, snap, my_gen) and on_stored is not None:
                try:
                    on_stored(snap)
                except Exception:
                    pass
            return False

        # 限制全局同时预热线程数（<=2），避免快速点多个大目录挤占 115 读通道
        if not self._warm_sem.acquire(blocking=False):
            with self._lock:
                self._release_warming_locked(rcid, my_gen)
            return False

        # 记录首页直接子目录的 mtime/ctime（list_dirs_flat 返回的目录不含时间戳，可无损合并）
        dir_meta_by_id = {
            str(it.get("id") or ""): (int(it.get("mtime") or 0), int(it.get("ctime") or 0))
            for it in init_list
            if it.get("is_dir") and it.get("id")
        }
        rpath_copy = [dict(n) for n in (root_path or [])]

        def _worker() -> None:
            try:
                bundle = fetch_bundle_fn(rcid, eff_max_files, eff_max_dirs)
                if bundle is None:
                    with self._lock:
                        self._release_warming_locked(rcid, my_gen)
                        if self._gen == my_gen:
                            self._oversized[rcid] = time.monotonic()
                    return
                if bundle.get("aborted"):
                    with self._lock:
                        self._release_warming_locked(rcid, my_gen)
                    return

                dirs = []
                for d in (bundle.get("dirs") or []):
                    dd = dict(d)
                    dm = dir_meta_by_id.get(str(dd.get("id") or ""))
                    if dm is not None:
                        if not dd.get("mtime"):
                            dd["mtime"] = dm[0]
                        if not dd.get("ctime"):
                            dd["ctime"] = dm[1]
                    dirs.append(dd)

                snap = P115SubtreeSnapshot(
                    root_cid=rcid,
                    root_path=rpath_copy,
                    dirs=dirs,
                    files=bundle.get("files") or [],
                    root_info=bundle.get("root_info"),
                    ttl=eff_ttl,
                )
                # 115 平铺接口偶发夹带极少量幽灵/残留节点（如 5 万项中 3~10 个），已自动剔除；
                # 仅当孤儿数异常偏高（>50 且 >2%）才判为截断不完整放弃入库，避免白白丢弃数万文件快照！
                tot_raw = len(dirs) + len(bundle.get("files") or [])
                if snap.orphan_count > 0:
                    if snap.orphan_count > max(50, int(tot_raw * 0.02)):
                        with self._lock:
                            self._release_warming_locked(rcid, my_gen)
                        if self._logger:
                            self._logger(
                                f"[hub115-drive] 子树快照检测到异常孤儿节点 {snap.orphan_count}/{tot_raw} (cid={rcid})，已放弃入库"
                            )
                        return
                    if self._logger:
                        self._logger(
                            f"[hub115-drive] 子树快照已自动剔除 {snap.orphan_count} 个 115 幽灵孤儿节点 (cid={rcid})，正常入库"
                        )
                if self._store_tree(rcid, snap, my_gen) and on_stored is not None:
                    try:
                        on_stored(snap)
                    except Exception:
                        pass
            except Exception as exc:
                with self._lock:
                    self._release_warming_locked(rcid, my_gen)
                if self._logger:
                    self._logger(f"[hub115-drive] 子树后台缓存预热跳过 (cid={rcid}): {exc}")
            finally:
                self._warm_sem.release()

        try:
            threading.Thread(
                target=_worker,
                name=f"hub115-p115sub-{rcid}",
                daemon=True,
            ).start()
        except Exception:
            self._warm_sem.release()
            with self._lock:
                self._release_warming_locked(rcid, my_gen)
            return False
        return True


__all__ = ["P115SubtreeSnapshot", "P115SubtreeCache"]
