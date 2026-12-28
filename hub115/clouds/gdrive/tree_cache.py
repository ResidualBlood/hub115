# -*- coding: utf-8 -*-
"""
Google Drive 子目录按需内存树缓存（SubtreeCache）：
  - 绝不在点击共享盘根目录（可能含 50 万小文件）时拉取整盘；
  - 仅在用户实际点进具体子目录（深度 >= 1）后启动后台预热：
      1) 先用 6 线程 BFS 快扫前 24 个子目录（单部剧/小目录 <1 秒完成，0 冗余）；
      2) 若待扫子目录超过 24 个且属于共享盘，自动升级为 Gzip fast-list 平铺（1,000 条/页，上限 30 页 = 30,000 项），
         像 ##Emby_Last 这类千级/万级团队盘只需 1~3 次请求（<1 秒）就能一次性建完整棵树并算出全部目录精确大小；
      3) 若超过 30,000 项（例如 50 万文件的巨型归档盘），自动熔断停止并把当前子树已统计的部分大小保留回显（带 + 标记），绝不丢弃数据！
"""

from __future__ import annotations

import itertools
import threading
import time
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Optional

from .api import GDriveClient

_DEFAULT_TREE_TTL = 900.0        # 15 分钟（手动点刷新立即失效）
_MAX_CACHED_SUBTREES = 12        # 最多驻留 12 棵子树/团队盘树
_BFS_UPGRADE_DIRS = 24           # 子目录超过 24 个且在共享盘内 -> 自动升级为 fast-list
_FAST_LIST_MAX_PAGES = 100       # 默认 fast-list 上限 100 页（100,000 项，轻松覆盖百 TB 影视团队盘）
_PERM_FAST_LIST_MAX_PAGES = 250  # 显式设为永久缓存(0)的团队盘放宽至 250 页（250,000 项）并永久落盘
_MY_DRIVE_MAX_DIRS = 400         # 我的云端硬盘/超巨盘子目录 BFS 上限 400 目录
_MY_DRIVE_MAX_ITEMS = 50_000
_PERM_MY_DRIVE_MAX_DIRS = 1200
_PERM_MY_DRIVE_MAX_ITEMS = 200_000
_BUILD_TIMEOUT_SEC = 35.0
_PERM_BUILD_TIMEOUT_SEC = 180.0
_BFS_WORKERS = 6
_PERM_LOCK_WAIT_SEC = 900.0      # 永久大树建树排队等待上限（排队而不是静默丢弃，期间 warming 保持 True）

# 每次构造 / 嫁接出新快照都分配全局单调递增 rev，供前端 cache_rev 对比是否需要重绘
_REV_COUNTER = itertools.count(1)


class SubtreeSnapshot:
    """单棵 GD 子目录（或已通过 fast-list 拉平的中小型共享盘）的只读内存树，自带全量目录递归大小。"""

    def __init__(
        self,
        *,
        drive_id: int,
        root_folder_id: str,
        root_name: str,
        root_path: list[dict[str, str]],
        shared_drive_id: str,
        items: list[dict[str, Any]],
        ttl: float = _DEFAULT_TREE_TTL,
        built_at: Optional[float] = None,
    ):
        self.drive_id = int(drive_id)
        self.root_folder_id = str(root_folder_id)
        self.root_name = str(root_name or root_folder_id)
        self.root_path = [dict(n) for n in (root_path or [])]
        self.shared_drive_id = str(shared_drive_id or "")
        self.ttl = max(0.0, float(ttl))  # 0.0 表示永久缓存（除非手动强制刷新）
        self.built_at = float(built_at) if built_at is not None else time.monotonic()
        self.rev = next(_REV_COUNTER)

        self.items_by_id: dict[str, dict[str, Any]] = {}
        self.children_by_parent: dict[str, list[str]] = {}
        self.folder_ids: set[str] = {self.root_folder_id}

        for it in items:
            if it.get("trashed"):
                continue
            fid = str(it.get("id") or "").strip()
            if not fid:
                continue
            self.items_by_id[fid] = dict(it)
            if it.get("is_dir"):
                self.folder_ids.add(fid)
            for p in (it.get("parents") or []):
                ps = str(p).strip()
                if ps:
                    self.children_by_parent.setdefault(ps, []).append(fid)

        self.folder_stats: dict[str, tuple[int, int, int]] = {}
        self._filter_lock = threading.Lock()
        self._filter_cache: OrderedDict[tuple[Any, ...], tuple[str, ...]] = OrderedDict()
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
        return {
            "drive_id": self.drive_id,
            "root_folder_id": self.root_folder_id,
            "root_name": self.root_name,
            "root_path": self.root_path,
            "shared_drive_id": self.shared_drive_id,
            "items": list(self.items_by_id.values()),
        }

    @classmethod
    def from_disk_dict(cls, data: dict[str, Any], *, ttl: float, age_sec: float = 0.0) -> "SubtreeSnapshot":
        return cls(
            drive_id=int(data.get("drive_id") or 0),
            root_folder_id=str(data.get("root_folder_id") or ""),
            root_name=str(data.get("root_name") or ""),
            root_path=data.get("root_path") or [],
            shared_drive_id=str(data.get("shared_drive_id") or ""),
            items=data.get("items") or [],
            ttl=ttl,
            built_at=time.monotonic() - max(0.0, float(age_sec)),
        )

    def _compute_folder_stats(self) -> None:
        order: list[str] = []
        visited: set[str] = {self.root_folder_id}
        stack: list[str] = [self.root_folder_id]
        while stack:
            cur = stack.pop()
            order.append(cur)
            for cid in self.children_by_parent.get(cur, ()):
                it = self.items_by_id.get(cid)
                if it is not None and it.get("is_dir") and cid not in visited:
                    visited.add(cid)
                    stack.append(cid)

        for fid in reversed(order):
            tot_bytes = 0
            tot_files = 0
            tot_dirs = 0
            for cid in self.children_by_parent.get(fid, ()):
                it = self.items_by_id.get(cid)
                if it is None:
                    continue
                if it.get("is_dir"):
                    tot_dirs += 1
                    sb, sf, sd = self.folder_stats.get(cid, (0, 0, 0))
                    tot_bytes += sb
                    tot_files += sf
                    tot_dirs += sd
                else:
                    tot_files += 1
                    tot_bytes += max(0, int(it.get("size") or 0))
            self.folder_stats[fid] = (tot_bytes, tot_files, tot_dirs)

    def _decorate_item(self, it: dict[str, Any]) -> dict[str, Any]:
        out = dict(it)
        if out.get("is_dir"):
            sb, sf, sd = self.folder_stats.get(str(out["id"]), (0, 0, 0))
            out["size"] = sb
            out["file_count"] = sf
            out["folder_count"] = sd
            out["size_ready"] = True
            out["size_partial"] = False
        return out

    def get_ancestors(self, folder_id: str) -> list[dict[str, str]]:
        fid = str(folder_id)
        if fid == self.root_folder_id:
            return [dict(n) for n in self.root_path]
        rel_chain: list[dict[str, str]] = []
        visited: set[str] = set()
        cur = fid
        for _ in range(64):
            if not cur or cur in visited or cur == self.root_folder_id:
                break
            visited.add(cur)
            it = self.items_by_id.get(cur)
            if it is None:
                break
            rel_chain.append({"id": str(it["id"]), "name": str(it.get("name") or cur)})
            parents = it.get("parents") or []
            cur = str(parents[0]) if parents else ""
        rel_chain.reverse()
        return [dict(n) for n in self.root_path] + rel_chain

    def get_item(self, file_id: str) -> Optional[dict[str, Any]]:
        fid = str(file_id or "")
        if fid == self.root_folder_id:
            sb, sf, sd = self.folder_stats.get(fid, (0, 0, 0))
            return {
                "id": fid,
                "name": self.root_name,
                "is_dir": True,
                "mime": "application/vnd.google-apps.folder",
                "size": sb,
                "file_count": sf,
                "folder_count": sd,
                "size_ready": True,
                "size_partial": False,
                "sha1": "",
                "mtime": 0,
                "parents": [],
                "drive_id": self.shared_drive_id,
                "can_rapid": False,
                "path": [dict(n) for n in self.root_path],
            }
        it = self.items_by_id.get(fid)
        if it is None:
            return None
        res = self._decorate_item(it)
        res["path"] = self.get_ancestors(fid)
        return res

    def list_folder(
        self,
        folder_id: str,
        *,
        offset: int = 0,
        limit: int = 100,
        order: str = "name",
        asc: bool = True,
    ) -> dict[str, Any]:
        fid = str(folder_id)
        cids = self.children_by_parent.get(fid, [])
        raw_items = [self._decorate_item(self.items_by_id[c]) for c in cids if c in self.items_by_id]

        dirs = [x for x in raw_items if x.get("is_dir")]
        files = [x for x in raw_items if not x.get("is_dir")]

        def _sort_key(it: dict[str, Any]) -> Any:
            if order == "size":
                return (int(it.get("size") or 0), str(it.get("name") or "").casefold())
            if order == "time":
                return (int(it.get("mtime") or 0), str(it.get("name") or "").casefold())
            return str(it.get("name") or "").casefold()

        dirs.sort(key=_sort_key, reverse=not asc)
        files.sort(key=_sort_key, reverse=not asc)
        merged = dirs + files
        total = len(merged)
        off = max(0, int(offset or 0))
        lim = max(1, int(limit or 100))
        page_items = merged[off : off + lim]
        next_off = off + len(page_items)
        next_tok = f"mem:{next_off}" if next_off < total else ""
        return {
            "items": page_items,
            "total": total,
            "next_page_token": next_tok,
            "path": self.get_ancestors(fid),
        }

    def filter_files(
        self,
        folder_id: str,
        spec: Any,
        *,
        offset: int = 0,
        limit: int = 100,
        order: str = "name",
        asc: bool = True,
    ) -> Optional[dict[str, Any]]:
        """在已缓存的 GD 子树快照内做 0-API 递归文件筛选，复用 mem:N 游标并附带去重 rel_nodes。"""
        fid = str(folder_id)
        if fid not in self.folder_ids:
            return None
        ord_key = str(order or "name").strip().lower()
        if ord_key not in ("name", "size", "time"):
            ord_key = "name"
        cache_key = (fid, spec.cache_key, ord_key, bool(asc))

        with self._filter_lock:
            ordered_ids = self._filter_cache.get(cache_key)
            if ordered_ids is not None:
                self._filter_cache.move_to_end(cache_key)

        if ordered_ids is None:
            matched: list[dict[str, Any]] = []
            seen_files: set[str] = set()
            visited_dirs: set[str] = {fid}
            queue: deque[str] = deque([fid])
            while queue:
                cur = queue.popleft()
                for cid in self.children_by_parent.get(cur, ()):
                    it = self.items_by_id.get(cid)
                    if it is None:
                        continue
                    if it.get("is_dir"):
                        if cid not in visited_dirs:
                            visited_dirs.add(cid)
                            queue.append(cid)
                    else:
                        if cid in seen_files:
                            continue
                        seen_files.add(cid)
                        if spec.matches(
                            it.get("name") or "",
                            is_dir=False,
                            mime=str(it.get("mime") or ""),
                            shortcut_target_mime=str(it.get("shortcut_target_mime") or ""),
                        ):
                            matched.append(it)

            def _sort_key(item: dict[str, Any]) -> Any:
                nm = str(item.get("name") or "").casefold()
                if ord_key == "size":
                    return (int(item.get("size") or 0), nm)
                if ord_key == "time":
                    return (int(item.get("mtime") or 0), nm)
                return nm

            matched.sort(key=_sort_key, reverse=not asc)
            ordered_ids = tuple(str(x["id"]) for x in matched)
            with self._filter_lock:
                self._filter_cache[cache_key] = ordered_ids
                self._filter_cache.move_to_end(cache_key)
                while len(self._filter_cache) > 4:
                    self._filter_cache.popitem(last=False)

        total = len(ordered_ids)
        off = max(0, int(offset or 0))
        lim = max(1, int(limit or 100))
        page_ids = ordered_ids[off : off + lim]
        rel_cache: dict[str, list[dict[str, str]]] = {fid: []}
        page_items: list[dict[str, Any]] = []
        for item_id in page_ids:
            it = self.items_by_id.get(item_id)
            if it is None:
                continue
            dec = self._decorate_item(it)
            parents = dec.get("parents") or []
            pid = str(dec.get("parent_id") or (parents[0] if parents else "") or fid)
            dec["parent_id"] = pid
            if pid not in rel_cache:
                full_anc = self.get_ancestors(pid)
                idx_r = next((i for i, nd in enumerate(full_anc) if str(nd.get("id") or "") == fid), -1)
                if idx_r >= 0:
                    rel_cache[pid] = [
                        {"cid": str(nd.get("id") or ""), "id": str(nd.get("id") or ""), "name": str(nd.get("name") or "")}
                        for nd in full_anc[idx_r + 1 :]
                        if nd.get("name")
                    ]
                else:
                    rel_cache[pid] = []
            dec["rel_nodes"] = [dict(nd) for nd in rel_cache[pid]]
            page_items.append(dec)

        next_off = off + len(page_items)
        next_tok = f"mem:{next_off}" if next_off < total else ""
        return {
            "items": page_items,
            "total": total,
            "next_page_token": next_tok,
            "next_offset": next_off,
            "has_more": next_off < total,
            "path": self.get_ancestors(fid),
        }

    def with_replaced_folder(self, folder_id: str, items: list[dict[str, Any]]) -> Optional["SubtreeSnapshot"]:
        """
        写时复制嫁接：用 folder_id 子树的最新全量节点（items，均为其后代）替换旧后代，返回新快照（旧快照保持不变继续服务）。
        folder_id 不在本树内时返回 None。
        """
        fid = str(folder_id)
        if fid not in self.folder_ids:
            return None
        removed: set[str] = set()
        stack: list[str] = [fid]
        seen_dirs: set[str] = {fid}
        while stack:
            cur = stack.pop()
            for cid in self.children_by_parent.get(cur, ()):
                if cid in removed:
                    continue
                removed.add(cid)
                it = self.items_by_id.get(cid)
                if it is not None and it.get("is_dir") and cid not in seen_dirs:
                    seen_dirs.add(cid)
                    stack.append(cid)
        fresh: dict[str, dict[str, Any]] = {}
        for it in items:
            if it.get("trashed"):
                continue
            nid = str(it.get("id") or "").strip()
            if nid and nid != self.root_folder_id:
                fresh[nid] = dict(it)
        merged = [it for k, it in self.items_by_id.items() if k not in removed and k not in fresh]
        merged.extend(fresh.values())
        return SubtreeSnapshot(
            drive_id=self.drive_id,
            root_folder_id=self.root_folder_id,
            root_name=self.root_name,
            root_path=self.root_path,
            shared_drive_id=self.shared_drive_id,
            items=merged,
            ttl=self.ttl,
            built_at=self.built_at,  # 局部嫁接不延长整树 TTL
        )


class SubtreeCache:
    """按进入的子目录异步预热（BFS -> 超 24 子目录且为共享盘自动升级 Gzip fast-list，巨盘优雅降级不丢部分统计）。"""

    def __init__(
        self,
        *,
        ttl: float = _DEFAULT_TREE_TTL,
        max_subtrees: int = _MAX_CACHED_SUBTREES,
    ):
        self._ttl = max(60.0, float(ttl))
        self._max = max(2, int(max_subtrees))
        self._lock = threading.Lock()
        self._large_perm_lock = threading.Lock()
        self._trees: OrderedDict[tuple[int, str], SubtreeSnapshot] = OrderedDict()
        self._folder_to_root: dict[tuple[int, str], str] = {}
        self._warming: dict[tuple[int, str], int] = {}
        self._oversized: dict[tuple[int, str], float] = {}
        # 版本隔离（替代旧全局 _gen 互相误杀建树）：
        #   _epoch       仅 clear()（服务关闭）递增，终止全部在途建树；
        #   _drive_epoch 仅 invalidate(drive_id) 整盘淘汰（改/删云盘配置）递增，只影响该盘；
        #   _ver         按 (drive_id, root_id) 隔离，只有显式淘汰该树根才递增。
        self._epoch = 0
        self._drive_epoch: dict[int, int] = {}
        self._ver: dict[tuple[int, str], int] = {}
        # (drive_id, folder_id) -> 所属树根：子文件夹强制刷新的后台局部重扫嫁接（单飞）
        self._grafting: dict[tuple[int, str], str] = {}

    def _token_locked(self, key: tuple[int, str]) -> tuple[int, int, int]:
        return (self._epoch, self._drive_epoch.get(int(key[0]), 0), self._ver.get(key, 0))

    def get_tree(self, drive_id: int, root_folder_id: str) -> Optional[SubtreeSnapshot]:
        """按树根精确取内存树（未过期）。"""
        key = (int(drive_id), str(root_folder_id))
        with self._lock:
            tree = self._trees.get(key)
            if tree is None:
                return None
            if tree.is_expired():
                self._evict_locked(key)
                return None
            self._trees.move_to_end(key)
            return tree

    def is_refreshing(self, drive_id: int, root_folder_id: str) -> bool:
        """该树根正在后台全量重建（继续用旧树服务）或有子文件夹局部重扫嫁接进行中。"""
        did = int(drive_id)
        r = str(root_folder_id)
        with self._lock:
            if (did, r) in self._warming:
                return True
            return any(k[0] == did and v == r for k, v in self._grafting.items())

    def is_grafting(self, drive_id: int, root_folder_id: str) -> bool:
        did = int(drive_id)
        r = str(root_folder_id)
        with self._lock:
            return any(k[0] == did and v == r for k, v in self._grafting.items())

    def has_warming(self, drive_id: int) -> bool:
        did = int(drive_id)
        with self._lock:
            return any(k[0] == did for k in self._warming) or any(k[0] == did for k in self._grafting)

    def find_tree_for_folder(self, drive_id: int, folder_id: str) -> Optional[SubtreeSnapshot]:
        did = int(drive_id)
        fid = str(folder_id)
        now = time.monotonic()
        with self._lock:
            root_id = self._folder_to_root.get((did, fid))
            if not root_id:
                return None
            key = (did, root_id)
            tree = self._trees.get(key)
            if tree is None:
                self._folder_to_root.pop((did, fid), None)
                return None
            if tree.is_expired(now):
                self._evict_locked(key)
                return None
            self._trees.move_to_end(key)
            return tree

    def find_item(self, drive_id: int, file_id: str) -> Optional[dict[str, Any]]:
        did = int(drive_id)
        fid = str(file_id)
        now = time.monotonic()
        with self._lock:
            trees = list(self._trees.items())
        for key, tree in reversed(trees):
            if key[0] != did or tree.is_expired(now):
                continue
            hit = tree.get_item(fid)
            if hit is not None:
                return hit
        return None

    def find_root_folder_for(self, drive_id: int, folder_id: str) -> str:
        with self._lock:
            return self._folder_to_root.get((int(drive_id), str(folder_id)), "")

    def put_loaded_snapshot(self, drive_id: int, root_folder_id: str, snap: SubtreeSnapshot) -> SubtreeSnapshot:
        """
        把磁盘回灌的快照装入内存；若内存中已有同根未过期的树（建树 / 嫁接更新，比磁盘更新），
        保留内存版本并返回它，绝不用旧盘数据覆盖。返回实际生效的快照。
        """
        key = (int(drive_id), str(root_folder_id))
        with self._lock:
            cur = self._trees.get(key)
            if cur is not None and not cur.is_expired():
                self._trees.move_to_end(key)
                return cur
            self._evict_locked(key)
            self._trees[key] = snap
            self._trees.move_to_end(key)
            for f in snap.folder_ids:
                self._folder_to_root[(key[0], f)] = key[1]
            self._trim_lru_locked()
            return snap

    def update_ttl_for_folder(self, drive_id: int, folder_id: str, new_ttl: float) -> Optional[SubtreeSnapshot]:
        did = int(drive_id)
        fid = str(folder_id)
        eff = max(0.0, float(new_ttl))
        with self._lock:
            tree = self._trees.get((did, fid))
            if tree is None:
                return None
            tree.ttl = eff
            return tree

    def _trim_lru_locked(self) -> None:
        while len(self._trees) > self._max:
            ev_k = next((k for k, t in self._trees.items() if t.ttl > 0.0), None)
            if ev_k is not None:
                self._evict_locked(ev_k)
            elif len(self._trees) > self._max * 3:
                old_k = next(iter(self._trees.keys()))
                self._evict_locked(old_k)
            else:
                break

    def _evict_locked(self, key: tuple[int, str]) -> None:
        old = self._trees.pop(key, None)
        if old is not None:
            did = key[0]
            for f in old.folder_ids:
                if self._folder_to_root.get((did, f)) == key[1]:
                    self._folder_to_root.pop((did, f), None)

    def is_oversized(self, drive_id: int, folder_id: str, shared_drive_id: str = "") -> bool:
        did = int(drive_id)
        now = time.monotonic()
        with self._lock:
            for fid_c in (str(folder_id), str(shared_drive_id or "")):
                if not fid_c:
                    continue
                ov = self._oversized.get((did, fid_c))
                if ov is not None and (now - ov) < self._ttl:
                    return True
        return False

    def clear_oversized(self, drive_id: int, folder_id: Optional[str] = None) -> None:
        did = int(drive_id)
        with self._lock:
            if folder_id:
                self._oversized.pop((did, str(folder_id).strip()), None)
            else:
                for k in [k for k in self._oversized if k[0] == did]:
                    self._oversized.pop(k, None)

    def invalidate(self, drive_id: int, folder_id: Optional[str] = None) -> None:
        """
        仅淘汰内存（绝不触碰磁盘快照，磁盘仍可回灌）：
          - 指定 folder_id：只递增其所属树根的版本并淘汰该树，不影响同盘其他树的在途建树；
          - 不指定：整盘淘汰（改 / 删云盘配置），只递增该盘 epoch。
        """
        did = int(drive_id)
        with self._lock:
            if folder_id:
                fid = str(folder_id)
                root_id = self._folder_to_root.get((did, fid)) or fid
                for k in {(did, root_id), (did, fid)}:
                    self._ver[k] = self._ver.get(k, 0) + 1
                self._evict_locked((did, root_id))
                self._warming.pop((did, root_id), None)
                self._warming.pop((did, fid), None)
                self._oversized.pop((did, root_id), None)
                self._oversized.pop((did, fid), None)
                for gk in [gk for gk, r in self._grafting.items() if gk[0] == did and r == root_id]:
                    self._grafting.pop(gk, None)
            else:
                self._drive_epoch[did] = self._drive_epoch.get(did, 0) + 1
                for k in [k for k in self._trees if k[0] == did]:
                    self._evict_locked(k)
                for k in [k for k in self._warming if k[0] == did]:
                    self._warming.pop(k, None)
                for k in [k for k in self._oversized if k[0] == did]:
                    self._oversized.pop(k, None)
                for k in [k for k in self._grafting if k[0] == did]:
                    self._grafting.pop(k, None)

    def clear(self) -> None:
        with self._lock:
            self._epoch += 1
            self._trees.clear()
            self._folder_to_root.clear()
            self._warming.clear()
            self._oversized.clear()
            self._grafting.clear()

    def trigger_warmup(
        self,
        drive_id: int,
        root_folder_id: str,
        root_name: str,
        root_path: list[dict[str, str]],
        shared_drive_id: str,
        shared_drive_name: str,
        cli: GDriveClient,
        *,
        initial_items: Optional[list[dict[str, Any]]] = None,
        initial_complete: bool = False,
        on_partial_stats=None,
        ttl: Optional[float] = None,
        on_stored=None,
        force: bool = False,
    ) -> bool:
        """
        对刚进入的非根目录子文件夹启动后台轻量建树（单飞防重）。
        force=True：用户对树根显式强制刷新——即使内存已有该树也后台重建，期间旧树继续服务，建完原子替换。
        若当前子目录属于共享盘且子文件夹数 > 24，自动升级为 Gzip fast-list（1,000 项/页，上限 30 页），
        1 秒内建完中小型团队盘全量树；超大盘超 30 页熔断并回调 on_partial_stats 保留已统计大小。
        """
        did = int(drive_id)
        rfid = str(root_folder_id)
        key = (did, rfid)
        eff_ttl = self._ttl if ttl is None else max(0.0, float(ttl))
        is_perm = eff_ttl == 0.0
        eff_fast_pages = _PERM_FAST_LIST_MAX_PAGES if is_perm else _FAST_LIST_MAX_PAGES
        eff_max_dirs = _PERM_MY_DRIVE_MAX_DIRS if is_perm else _MY_DRIVE_MAX_DIRS
        eff_max_items = _PERM_MY_DRIVE_MAX_ITEMS if is_perm else _MY_DRIVE_MAX_ITEMS
        eff_timeout = _PERM_BUILD_TIMEOUT_SEC if is_perm else _BUILD_TIMEOUT_SEC
        now = time.monotonic()

        with self._lock:
            if not force:
                if (did, rfid) in self._folder_to_root:
                    existing_root = self._folder_to_root[(did, rfid)]
                    t = self._trees.get((did, existing_root))
                    if t is not None and not t.is_expired(now):
                        return False
                ov = self._oversized.get(key)
                if ov is not None and (now - ov) < self._ttl:
                    return False
            if key in self._warming:
                return True
            my_gen = self._token_locked(key)
            self._warming[key] = my_gen

        def _stale() -> bool:
            with self._lock:
                return self._token_locked(key) != my_gen

        if initial_complete and initial_items is not None and not any(it.get("is_dir") for it in initial_items):
            snap = SubtreeSnapshot(
                drive_id=did,
                root_folder_id=rfid,
                root_name=root_name,
                root_path=root_path,
                shared_drive_id=shared_drive_id,
                items=list(initial_items),
                ttl=eff_ttl,
            )
            if self._store_tree(key, snap, my_gen) and on_stored is not None:
                try:
                    on_stored(snap)
                except Exception:
                    pass
            return False

        def _worker_body() -> None:
            t0 = time.monotonic()
            corpus = "shared_drive" if shared_drive_id else "my_drive"
            collected: list[dict[str, Any]] = []
            seen_dirs: set[str] = {rfid}
            queue: deque[str] = deque()
            scanned_dirs = 0

            if initial_complete and initial_items is not None:
                scanned_dirs = 1
                for it in initial_items:
                    if it.get("trashed"):
                        continue
                    collected.append(dict(it))
                    if it.get("is_dir"):
                        cid_s = str(it.get("id") or "")
                        if cid_s and cid_s not in seen_dirs:
                            seen_dirs.add(cid_s)
                            queue.append(cid_s)
            else:
                queue.append(rfid)

            def _emit_partial_tree_stats(pool_items: list[dict[str, Any]]) -> None:
                """巨盘超限熔断时，利用已拉回来的全部节点一次性汇总当前目录及所有直接子目录的部分大小（带 + 号），绝不白扫。"""
                if on_partial_stats is None or not pool_items:
                    return
                try:
                    # 合并 initial_items 确保 rfid 的直接子文件夹一定在节点集合内，且以 rfid 为根做局部聚合
                    merged_by_id: dict[str, dict[str, Any]] = {}
                    for it0 in (initial_items or ()):
                        if not it0.get("trashed") and it0.get("id"):
                            merged_by_id[str(it0["id"])] = it0
                    for it1 in pool_items:
                        if not it1.get("trashed") and it1.get("id"):
                            merged_by_id[str(it1["id"])] = it1
                    tmp_snap = SubtreeSnapshot(
                        drive_id=did,
                        root_folder_id=rfid,
                        root_name=root_name,
                        root_path=root_path,
                        shared_drive_id=shared_drive_id,
                        items=list(merged_by_id.values()),
                        ttl=eff_ttl,
                    )
                    targets = [rfid]
                    for cid_sub in tmp_snap.children_by_parent.get(rfid, ()):
                        sub_it = tmp_snap.items_by_id.get(cid_sub)
                        if sub_it and sub_it.get("is_dir"):
                            targets.append(cid_sub)
                    for tid in targets:
                        sb, sf, sd = tmp_snap.folder_stats.get(tid, (0, 0, 0))
                        if sb > 0 or sf > 0 or sd > 0:
                            on_partial_stats(
                                did,
                                tid,
                                {
                                    "size": int(sb),
                                    "file_count": int(sf),
                                    "folder_count": int(sd),
                                    "size_ready": True,
                                    "size_partial": True,
                                },
                            )
                except Exception:
                    pass

            def _try_fast_list_shared_drive() -> bool:
                """返回 True 表示已通过 fast-list 完整建成整盘树；False 表示超出页数上限（超巨盘）。"""
                if not shared_drive_id:
                    return False
                sd_key = (did, shared_drive_id)
                with self._lock:
                    ov_sd = self._oversized.get(sd_key)
                    if ov_sd is not None and (time.monotonic() - ov_sd) < self._ttl:
                        return False
                with self._lock:
                    sd_gen = self._token_locked(sd_key)
                all_items: list[dict[str, Any]] = []
                pt = ""
                pages = 0
                while pages < eff_fast_pages:
                    with self._lock:
                        if self._token_locked(key) != my_gen or self._token_locked(sd_key) != sd_gen:
                            return True  # 已失效，静默退出
                    pg = cli.list_drive_flat_page(shared_drive_id, page_token=pt, page_size=1000)
                    pages += 1
                    all_items.extend(pg["items"])
                    pt = str(pg.get("next_page_token") or "")
                    if is_perm and pt:
                        time.sleep(0.12)
                    if not pt:
                        snap = SubtreeSnapshot(
                            drive_id=did,
                            root_folder_id=shared_drive_id,
                            root_name=shared_drive_name or shared_drive_id,
                            root_path=[{"id": shared_drive_id, "name": shared_drive_name or shared_drive_id}],
                            shared_drive_id=shared_drive_id,
                            items=all_items,
                            ttl=eff_ttl,
                        )
                        if (
                            self._store_tree(sd_key, snap, sd_gen, extra_warming_key=key, extra_warming_gen=my_gen)
                            and on_stored is not None
                        ):
                            try:
                                on_stored(snap)
                            except Exception:
                                pass
                        return True
                # 超过上限的 50W 级超巨盘：保留已拉取的数据按子树汇总回填部分大小，绝不白扔！
                _emit_partial_tree_stats(all_items)
                with self._lock:
                    self._oversized[sd_key] = time.monotonic()
                return False

            def _fetch_dir(fid_c: str) -> list[dict[str, Any]]:
                out_c: list[dict[str, Any]] = []
                pt = ""
                while True:
                    pg = cli.list_folder(
                        fid_c,
                        drive_id=shared_drive_id,
                        corpus_kind=corpus,
                        page_token=pt,
                        page_size=1000,
                        order_by="",
                    )
                    out_c.extend(pg["items"])
                    pt = str(pg.get("next_page_token") or "")
                    if not pt or len(out_c) > eff_max_items:
                        break
                return out_c

            oversized = False
            held_large_lock = False
            try:
                if is_perm:
                    # 永久大树串行建树：排队等待而不是静默丢弃（期间 warming 保持 True，前端继续轮询）
                    t_wait = time.monotonic()
                    while not self._large_perm_lock.acquire(timeout=2.0):
                        if _stale() or (time.monotonic() - t_wait) > _PERM_LOCK_WAIT_SEC:
                            with self._lock:
                                if self._warming.get(key) == my_gen:
                                    self._warming.pop(key, None)
                            return
                    held_large_lock = True
                    t0 = time.monotonic()
                # 若一开始子目录数就超过 24 且属于共享盘，直接一跳 fast-list（1~2 次请求搞定，不再发上百次 BFS！）
                if shared_drive_id and len(queue) >= _BFS_UPGRADE_DIRS:
                    if _try_fast_list_shared_drive():
                        return
                    t0 = time.monotonic()

                with ThreadPoolExecutor(max_workers=_BFS_WORKERS, thread_name_prefix=f"hub115-gdsub-{did}") as pool:
                    while queue:
                        if _stale():
                            with self._lock:
                                if self._warming.get(key) == my_gen:
                                    self._warming.pop(key, None)
                            return
                        if shared_drive_id and (scanned_dirs + len(queue)) >= _BFS_UPGRADE_DIRS:
                            if _try_fast_list_shared_drive():
                                return
                            t0 = time.monotonic()
                        if (
                            scanned_dirs >= eff_max_dirs
                            or len(collected) >= eff_max_items
                            or (time.monotonic() - t0) > eff_timeout
                        ):
                            oversized = True
                            break
                        batch: list[str] = []
                        while queue and len(batch) < _BFS_WORKERS and (scanned_dirs + len(batch)) < eff_max_dirs:
                            batch.append(queue.popleft())
                        if not batch:
                            break
                        futs = [pool.submit(_fetch_dir, fc) for fc in batch]
                        scanned_dirs += len(batch)
                        for f in futs:
                            items_c = f.result()
                            for it in items_c:
                                if it.get("trashed"):
                                    continue
                                collected.append(it)
                                if it.get("is_dir"):
                                    cid_s = str(it.get("id") or "")
                                    if cid_s and cid_s not in seen_dirs:
                                        seen_dirs.add(cid_s)
                                        queue.append(cid_s)
                            if len(collected) >= eff_max_items:
                                oversized = True
                                break
                        if oversized:
                            break
            except Exception:
                with self._lock:
                    if self._warming.get(key) == my_gen:
                        self._warming.pop(key, None)
                return
            finally:
                if held_large_lock:
                    self._large_perm_lock.release()

            if oversized:
                # 巨型子目录熔断时按子树聚合回填当前目录及各直接子目录的已统计大小（带 + 号），绝不白扫
                _emit_partial_tree_stats(collected)
                with self._lock:
                    if self._warming.get(key) == my_gen:
                        self._warming.pop(key, None)
                    self._oversized[key] = time.monotonic()
                return

            snap = SubtreeSnapshot(
                drive_id=did,
                root_folder_id=rfid,
                root_name=root_name,
                root_path=root_path,
                shared_drive_id=shared_drive_id,
                items=collected,
                ttl=eff_ttl,
            )
            if self._store_tree(key, snap, my_gen) and on_stored is not None:
                try:
                    on_stored(snap)
                except Exception:
                    pass

        def _worker() -> None:
            try:
                _worker_body()
            finally:
                # 兜底：任何退出路径（含 fast-list 被中止静默返回）都释放本轮 warming 标记，避免前端永远轮询
                with self._lock:
                    if self._warming.get(key) == my_gen:
                        self._warming.pop(key, None)

        t = threading.Thread(target=_worker, name=f"hub115-gdwarm-{did}", daemon=True)
        t.start()
        return True

    def _store_tree(
        self,
        key: tuple[int, str],
        snap: SubtreeSnapshot,
        expected_gen: tuple[int, int, int],
        *,
        extra_warming_key: Optional[tuple[int, str]] = None,
        extra_warming_gen: Optional[tuple[int, int, int]] = None,
    ) -> bool:
        """原子替换入库：只校验本树根自己的版本，同盘其他树的写入 / 淘汰绝不误杀本次建树。"""
        did, rfid = key
        with self._lock:
            if self._warming.get(key) == expected_gen:
                self._warming.pop(key, None)
            if extra_warming_key and self._warming.get(extra_warming_key) == (
                extra_warming_gen if extra_warming_gen is not None else expected_gen
            ):
                self._warming.pop(extra_warming_key, None)
            if self._token_locked(key) != expected_gen:
                return False
            self._evict_locked(key)
            # 新树完整覆盖的旧子树（如子目录树被整盘 fast-list 树包含）一并淘汰，避免陈旧子树残留
            for k in [
                k for k in self._trees
                if k[0] == did and k[1] != rfid and k[1] in snap.folder_ids and k not in self._warming
            ]:
                self._evict_locked(k)
            self._trees[key] = snap
            self._trees.move_to_end(key)
            for f in snap.folder_ids:
                self._folder_to_root[(did, f)] = rfid
            self._trim_lru_locked()
            return True

    def trigger_graft(
        self,
        drive_id: int,
        root_folder_id: str,
        folder_id: str,
        cli: GDriveClient,
        *,
        shared_drive_id: str = "",
        on_stored=None,
        on_fallback=None,
    ) -> bool:
        """
        子文件夹强制刷新：后台只重扫 folder_id 这一子树（6 线程有界 BFS），写时复制嫁接回所属树根并回调 on_stored 落盘；
        嫁接完成前旧树继续服务，绝不删盘、绝不淘汰整棵父树。
        子树超出 BFS 上限时回调 on_fallback()（由调用方降级为「后台整树重建 + 旧树继续服务」）。
        返回是否已在后台进行。
        """
        did = int(drive_id)
        root = str(root_folder_id)
        fid = str(folder_id)
        rkey = (did, root)
        gkey = (did, fid)
        with self._lock:
            tree0 = self._trees.get(rkey)
            if tree0 is None or fid not in tree0.folder_ids:
                return False
            if gkey in self._grafting:
                return True
            my_gen = self._token_locked(rkey)
            self._grafting[gkey] = root
            is_perm = tree0.ttl == 0.0
        max_dirs = _PERM_MY_DRIVE_MAX_DIRS if is_perm else _MY_DRIVE_MAX_DIRS
        max_items = _PERM_MY_DRIVE_MAX_ITEMS if is_perm else _MY_DRIVE_MAX_ITEMS
        timeout = _PERM_BUILD_TIMEOUT_SEC if is_perm else _BUILD_TIMEOUT_SEC

        def _stale() -> bool:
            with self._lock:
                return self._token_locked(rkey) != my_gen or self._grafting.get(gkey) != root

        def _worker() -> None:
            fallback = False
            stored: Optional[SubtreeSnapshot] = None
            try:
                collected = _bfs_collect(
                    cli,
                    fid,
                    shared_drive_id=shared_drive_id,
                    max_dirs=max_dirs,
                    max_items=max_items,
                    timeout_sec=timeout,
                    abort_fn=_stale,
                    thread_prefix=f"hub115-gdgraft-{did}",
                )
                if collected is None:
                    fallback = not _stale()
                    return
                for _ in range(4):
                    with self._lock:
                        if self._token_locked(rkey) != my_gen:
                            return
                        cur = self._trees.get(rkey)
                    if cur is None:
                        return
                    new_snap = cur.with_replaced_folder(fid, collected)
                    if new_snap is None:
                        return
                    with self._lock:
                        if self._token_locked(rkey) != my_gen:
                            return
                        if self._trees.get(rkey) is not cur:
                            continue  # 期间被整树重建 / 其他嫁接替换：基于最新树重试
                        self._trees[rkey] = new_snap
                        self._trees.move_to_end(rkey)
                        for f in cur.folder_ids - new_snap.folder_ids:
                            if self._folder_to_root.get((did, f)) == root:
                                self._folder_to_root.pop((did, f), None)
                        for f in new_snap.folder_ids:
                            self._folder_to_root[(did, f)] = root
                    stored = new_snap
                    break
            except Exception:
                return
            finally:
                with self._lock:
                    if self._grafting.get(gkey) == root:
                        self._grafting.pop(gkey, None)
                if stored is not None and on_stored is not None:
                    try:
                        on_stored(stored)
                    except Exception:
                        pass
                if fallback and on_fallback is not None:
                    try:
                        on_fallback()
                    except Exception:
                        pass

        threading.Thread(target=_worker, name=f"hub115-gdgraft-{did}", daemon=True).start()
        return True


def _bfs_collect(
    cli: GDriveClient,
    start_folder_id: str,
    *,
    shared_drive_id: str,
    max_dirs: int,
    max_items: int,
    timeout_sec: float,
    abort_fn=None,
    thread_prefix: str = "hub115-gdbfs",
) -> Optional[list[dict[str, Any]]]:
    """6 线程有界 BFS 收集 start_folder_id 的全部后代节点；超限 / 被中止返回 None（调用方保留旧数据）。"""
    corpus = "shared_drive" if shared_drive_id else "my_drive"
    t0 = time.monotonic()
    collected: list[dict[str, Any]] = []
    seen_dirs: set[str] = {str(start_folder_id)}
    queue: deque[str] = deque([str(start_folder_id)])
    scanned = 0

    def _fetch_dir(fid_c: str) -> list[dict[str, Any]]:
        out_c: list[dict[str, Any]] = []
        pt = ""
        while True:
            pg = cli.list_folder(
                fid_c,
                drive_id=shared_drive_id,
                corpus_kind=corpus,
                page_token=pt,
                page_size=1000,
                order_by="",
            )
            out_c.extend(pg["items"])
            pt = str(pg.get("next_page_token") or "")
            if not pt or len(out_c) > max_items:
                break
        return out_c

    with ThreadPoolExecutor(max_workers=_BFS_WORKERS, thread_name_prefix=thread_prefix) as pool:
        while queue:
            if abort_fn is not None and abort_fn():
                return None
            if scanned >= max_dirs or len(collected) >= max_items or (time.monotonic() - t0) > timeout_sec:
                return None
            batch: list[str] = []
            while queue and len(batch) < _BFS_WORKERS:
                batch.append(queue.popleft())
            futs = [pool.submit(_fetch_dir, fc) for fc in batch]
            scanned += len(batch)
            for fut in futs:
                for it in fut.result():
                    if it.get("trashed"):
                        continue
                    collected.append(it)
                    if it.get("is_dir"):
                        cid_s = str(it.get("id") or "")
                        if cid_s and cid_s not in seen_dirs:
                            seen_dirs.add(cid_s)
                            queue.append(cid_s)
            if len(collected) >= max_items:
                return None
    return collected


__all__ = ["SubtreeSnapshot", "SubtreeCache"]
