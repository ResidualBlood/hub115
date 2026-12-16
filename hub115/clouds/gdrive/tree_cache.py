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
        lim = max(20, min(200, int(limit or 100)))
        page_items = merged[off : off + lim]
        next_off = off + len(page_items)
        next_tok = f"mem:{next_off}" if next_off < total else ""
        return {
            "items": page_items,
            "total": total,
            "next_page_token": next_tok,
            "path": self.get_ancestors(fid),
        }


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
        self._gen = 0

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

    def put_loaded_snapshot(self, drive_id: int, root_folder_id: str, snap: SubtreeSnapshot) -> None:
        key = (int(drive_id), str(root_folder_id))
        with self._lock:
            self._evict_locked(key)
            self._trees[key] = snap
            self._trees.move_to_end(key)
            for f in snap.folder_ids:
                self._folder_to_root[(key[0], f)] = key[1]
            self._trim_lru_locked()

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
        did = int(drive_id)
        with self._lock:
            self._gen += 1
            if folder_id:
                fid = str(folder_id)
                root_id = self._folder_to_root.get((did, fid)) or fid
                self._evict_locked((did, root_id))
                self._warming.pop((did, root_id), None)
                self._warming.pop((did, fid), None)
                self._oversized.pop((did, root_id), None)
                self._oversized.pop((did, fid), None)
            else:
                for k in [k for k in self._trees if k[0] == did]:
                    self._evict_locked(k)
                for k in [k for k in self._warming if k[0] == did]:
                    self._warming.pop(k, None)
                for k in [k for k in self._oversized if k[0] == did]:
                    self._oversized.pop(k, None)

    def clear(self) -> None:
        with self._lock:
            self._gen += 1
            self._trees.clear()
            self._folder_to_root.clear()
            self._warming.clear()
            self._oversized.clear()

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
    ) -> bool:
        """
        对刚进入的非根目录子文件夹启动后台轻量建树（单飞防重）。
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
            my_gen = self._gen
            self._warming[key] = my_gen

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

        def _worker() -> None:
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
                all_items: list[dict[str, Any]] = []
                pt = ""
                pages = 0
                while pages < eff_fast_pages:
                    with self._lock:
                        if self._gen != my_gen:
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
                        if self._store_tree(sd_key, snap, my_gen, extra_warming_key=key) and on_stored is not None:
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
                    if not self._large_perm_lock.acquire(blocking=False):
                        with self._lock:
                            if self._warming.get(key) == my_gen:
                                self._warming.pop(key, None)
                        return
                    held_large_lock = True
                # 若一开始子目录数就超过 24 且属于共享盘，直接一跳 fast-list（1~2 次请求搞定，不再发上百次 BFS！）
                if shared_drive_id and len(queue) >= _BFS_UPGRADE_DIRS:
                    if _try_fast_list_shared_drive():
                        return
                    t0 = time.monotonic()

                with ThreadPoolExecutor(max_workers=_BFS_WORKERS, thread_name_prefix=f"hub115-gdsub-{did}") as pool:
                    while queue:
                        with self._lock:
                            if self._gen != my_gen:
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

        t = threading.Thread(target=_worker, name=f"hub115-gdwarm-{did}", daemon=True)
        t.start()
        return True

    def _store_tree(
        self,
        key: tuple[int, str],
        snap: SubtreeSnapshot,
        expected_gen: int,
        *,
        extra_warming_key: Optional[tuple[int, str]] = None,
    ) -> bool:
        did, rfid = key
        with self._lock:
            if self._warming.get(key) == expected_gen:
                self._warming.pop(key, None)
            if extra_warming_key and self._warming.get(extra_warming_key) == expected_gen:
                self._warming.pop(extra_warming_key, None)
            if self._gen != expected_gen:
                return False
            self._evict_locked(key)
            self._trees[key] = snap
            self._trees.move_to_end(key)
            for f in snap.folder_ids:
                self._folder_to_root[(did, f)] = rfid
            self._trim_lru_locked()
            return True


__all__ = ["SubtreeSnapshot", "SubtreeCache"]
