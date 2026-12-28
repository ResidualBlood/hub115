# -*- coding: utf-8 -*-
"""
Google Drive 面板浏览与连通性测试服务（GDriveBrowseService）：
  - 按 drive_id 复用隔离的 GDriveClient 与 PageCache（key 前缀与 115 完全隔离）；
  - 提供分阶段计时「测试连接」（proxy_ms / tls_ms / oauth_ms / api_ms + email + quota，绝不回显响应体）；
  - 统一处理多空间（我的云端硬盘 / 共享云端硬盘 / 与我共享 / 已加星标 / 按文件夹 ID 或链接直达）与游标分页。
"""

from __future__ import annotations

import secrets
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping
from typing import Any, Optional

from ...drive.cache import PageCache
from ...drive.filetypes import FileFilter
from ...drive.policy import DirCachePolicyStore
from ..net.proxy import ProxyError
from ..registry import CloudRegistry, CloudRegistryError, DriveRuntimeConfig
from .api import GDriveApiError, GDriveClient, extract_gd_folder_id
from .auth import GDriveAuthError, OAuthPKCEStore
from .tree_cache import SubtreeCache, SubtreeSnapshot

LogFn = Callable[[str], None]

_ORDER_MAP: dict[tuple[str, bool], str] = {
    ("name", True): "folder,name_natural",
    ("name", False): "folder,name_natural desc",
    ("time", True): "folder,modifiedTime",
    ("time", False): "folder,modifiedTime desc",
    ("size", True): "folder,quotaBytesUsed",
    ("size", False): "folder,quotaBytesUsed desc",
    ("type", True): "folder,name_natural",
    ("type", False): "folder,name_natural desc",
}


class GDriveServiceError(RuntimeError):
    status: int = 400
    extra: dict[str, Any]

    def __init__(self, msg: str, *, status: int = 400, extra: Optional[dict[str, Any]] = None):
        super().__init__(msg)
        self.status = int(status)
        self.extra = dict(extra or {})


class GDriveBrowseService:
    """多盘 Google Drive 只读浏览、连接诊断与 PKCE 网页授权服务。"""

    def __init__(
        self,
        registry: CloudRegistry,
        *,
        logger: Optional[LogFn] = None,
        policy_store: Optional[DirCachePolicyStore] = None,
    ):
        self._registry = registry
        self._logger = logger
        self.policies = policy_store
        self._lock = threading.Lock()
        self._clients: dict[int, tuple[GDriveClient, DriveRuntimeConfig]] = {}
        # GD 为只读浏览，分页缓存 320 页 / 10 分钟（手动刷新按钮带 refresh=1 绕过）
        self.cache = PageCache(max_entries=320, list_ttl=600.0, search_ttl=120.0)
        self._dl_lock = threading.Lock()
        self._dl_tokens: dict[str, dict[str, Any]] = {}
        self._dl_hits: deque[float] = deque()
        self._dl_sem = threading.BoundedSemaphore(3)
        self._drive_name_cache: dict[tuple[int, str], tuple[str, float]] = {}
        # (drive_id, file_or_folder_id) -> (normalized_item_dict, monotonic_ts)，支撑 0-API 面包屑与详情秒开
        self._item_cache: OrderedDict[tuple[int, str], tuple[dict[str, Any], float]] = OrderedDict()
        self._item_cache_max = 30000
        self._item_cache_ttl = 600.0
        # 子目录按需轻量内存树缓存（点进非根目录子文件夹后后台 6 线程建树，0ms 瞬开 + 文件夹递归大小）
        self.tree_cache = SubtreeCache(ttl=900.0, max_subtrees=12)
        # 文件夹按需统计缓存 (drive_id, folder_id) -> (stats_dict, monotonic_ts)
        self._folder_stat_cache: OrderedDict[tuple[int, str], tuple[dict[str, Any], float]] = OrderedDict()
        # (drive_id, folder_id) -> 面包屑路径提示（冷启动 / 未入树的子文件夹在首次 API 前即可按祖先继承解析策略）
        self._path_hint: OrderedDict[tuple[int, str], list[dict[str, str]]] = OrderedDict()
        self._path_hint_max = 4000
        # 磁盘快照读盘单飞：(drive_id, root_id) -> Lock，避免同一大快照被并发重复解压
        self._disk_load_locks: dict[tuple[int, str], threading.Lock] = {}
        # 缩略图短效链接缓存：(drive_id, file_id) -> (link, mtime, expire_mono)
        self._thumb_links: OrderedDict[tuple[int, str], tuple[str, int, float]] = OrderedDict()
        self._thumb_links_max = 20000
        self._thumb_parent_checked: OrderedDict[tuple[int, str], float] = OrderedDict()
        self._thumb_parent_checked_max = 4000
        self._thumb_batch_inflight: dict[tuple[int, str], threading.Event] = {}
        # 缩略图字节 LRU：(drive_id, file_id, mtime) -> (data_bytes, expire_mono)，总计 <= 24 MB
        self._thumb_bytes: OrderedDict[tuple[int, str, int], tuple[bytes, float]] = OrderedDict()
        self._thumb_bytes_total = 0
        self._thumb_bytes_max = 24 * 1024 * 1024
        self._thumb_cooldown: dict[int, float] = {}
        self.oauth_pkce = OAuthPKCEStore()

    def _log(self, msg: str) -> None:
        if self._logger:
            self._logger(msg)

    def _drop_client(self, did: int) -> None:
        """仅重建客户端连接（不淘汰任何树 / 分页缓存）；该盘有在途建树时不主动 close 旧连接，交给 GC 回收。"""
        with self._lock:
            pair = self._clients.pop(int(did), None)
        if pair is not None and not self.tree_cache.has_warming(int(did)):
            try:
                pair[0].close()
            except Exception:
                pass

    def invalidate_drive(self, drive_id: int) -> None:
        """
        修改云盘配置后关闭旧连接池并淘汰该盘内存缓存。
        只淘汰内存，绝不删磁盘快照：下次进入永久 / 长效目录时通过轻量索引直接从磁盘回灌（0 API）。
        （删除云盘请用 purge_drive，会一并删除磁盘快照。）
        """
        did = int(drive_id)
        with self._lock:
            pair = self._clients.pop(did, None)
            for k in [k for k in self._drive_name_cache if k[0] == did]:
                self._drive_name_cache.pop(k, None)
            for k in [k for k in self._item_cache if k[0] == did]:
                self._item_cache.pop(k, None)
            for k in [k for k in self._folder_stat_cache if k[0] == did]:
                self._folder_stat_cache.pop(k, None)
            for k in [k for k in self._thumb_links if k[0] == did]:
                self._thumb_links.pop(k, None)
            for k in [k for k in self._thumb_parent_checked if k[0] == did]:
                self._thumb_parent_checked.pop(k, None)
            for k in [k for k in self._thumb_bytes if k[0] == did]:
                ent = self._thumb_bytes.pop(k, None)
                if ent is not None:
                    self._thumb_bytes_total = max(0, self._thumb_bytes_total - len(ent[0]))
            self._thumb_cooldown.pop(did, None)
        if pair is not None:
            try:
                pair[0].close()
            except Exception:
                pass
        self.tree_cache.invalidate(did)
        self.cache.clear()

    def purge_drive(self, drive_id: int) -> None:
        """明确删除云盘：淘汰内存并删除该盘全部磁盘子树快照（唯一允许整盘删盘的入口之一）。"""
        did = int(drive_id)
        self.invalidate_drive(did)
        with self._lock:
            for k in [k for k in self._path_hint if k[0] == did]:
                self._path_hint.pop(k, None)
        if self.policies is not None:
            prov = f"gd:{did}"
            try:
                roots = self.policies.list_disk_roots(prov)
            except Exception:
                roots = []
            self.policies.delete_disk_snapshots(prov, roots, reason="gd-drive-deleted")

    # ---------- 路径提示 / 磁盘树回灌（内存 -> 轻量索引 find_disk_root -> 单飞读盘），用快照自带 root_path 解析策略

    def _remember_path(self, did: int, fid: str, path: Optional[list[dict[str, Any]]]) -> None:
        if not path:
            return
        key = (int(did), str(fid))
        nodes = [
            {"id": str(n.get("id") or n.get("cid") or ""), "name": str(n.get("name") or "")}
            for n in path
            if str(n.get("id") or n.get("cid") or "").strip()
        ]
        if not nodes:
            return
        with self._lock:
            self._path_hint[key] = nodes
            self._path_hint.move_to_end(key)
            while len(self._path_hint) > self._path_hint_max:
                self._path_hint.popitem(last=False)

    def _get_path_hint(self, did: int, fid: str) -> Optional[list[dict[str, str]]]:
        with self._lock:
            hit = self._path_hint.get((int(did), str(fid)))
            return [dict(n) for n in hit] if hit else None

    def _tree_persist_policy(self, did: int, snap: SubtreeSnapshot) -> Optional[dict[str, Any]]:
        """
        该内存树是否应持久化落盘，返回决定落盘 / TTL 的策略（None 表示不落盘）：
          1) 树根自身（用快照 root_path 解析继承）为永久 / 长效；
          2) 否则树内含有显式设为永久 / 长效的策略文件夹（如整盘 fast-list 树内的某个子文件夹）。
        """
        if self.policies is None:
            return None
        root_pol = self._resolve_cache_policy(did, snap.root_folder_id, snap.root_path)
        if DirCachePolicyStore.should_persist_disk(root_pol["effective_ttl"], root_pol["source"]):
            return root_pol
        try:
            pids = self.policies.list_policy_folder_ids(f"gd:{int(did)}") & snap.folder_ids
        except Exception:
            pids = set()
        best: Optional[dict[str, Any]] = None
        for p in pids:
            pp = self._resolve_cache_policy(did, p, snap.get_ancestors(p))
            if not DirCachePolicyStore.should_persist_disk(pp["effective_ttl"], pp["source"]):
                continue
            if best is None or pp["effective_ttl"] == 0 or (
                best["effective_ttl"] != 0 and pp["effective_ttl"] > best["effective_ttl"]
            ):
                best = pp
        return best

    def _persist_tree(self, did: int, snap: SubtreeSnapshot, pol_hint: Optional[dict[str, Any]] = None) -> None:
        """按策略原子覆盖落盘（save_disk_snapshot 内部 os.replace + 同步写索引），并清理被其完整覆盖的冗余子树快照。"""
        if self.policies is None:
            return
        persist = bool(
            pol_hint is not None
            and DirCachePolicyStore.should_persist_disk(pol_hint["effective_ttl"], pol_hint["source"])
        ) or self._tree_persist_policy(did, snap) is not None
        if not persist:
            return
        prov = f"gd:{int(did)}"
        self.policies.save_disk_snapshot(prov, snap.root_folder_id, snap.to_disk_dict())
        try:
            self.policies.cleanup_covered_snapshots(prov, snap.root_folder_id, snap.folder_ids)
        except Exception:
            pass

    def _disk_root_ttl(self, did: int, root_id: str, root_path: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
        """读盘前（0 解压）判断磁盘树根是否仍受永久 / 长效策略保护，返回用于 TTL 校验的策略。"""
        if self.policies is None:
            return None
        prov = f"gd:{int(did)}"
        root_pol = self._resolve_cache_policy(did, root_id, root_path)
        if DirCachePolicyStore.should_persist_disk(root_pol["effective_ttl"], root_pol["source"]):
            return root_pol
        best: Optional[dict[str, Any]] = None
        try:
            pids = self.policies.list_policy_folder_ids(prov)
        except Exception:
            pids = set()
        for p in pids:
            if p == root_id:
                continue
            own = self.policies.get_own(prov, p)
            if own is None or not DirCachePolicyStore.should_persist_disk(int(own), "self"):
                continue
            rec = self.policies.find_disk_root(prov, p)
            if not rec or str(rec.get("root_cid") or "") != str(root_id):
                continue
            cand = {"effective_ttl": int(own), "source": "self"}
            if best is None or int(own) == 0 or (best["effective_ttl"] != 0 and int(own) > best["effective_ttl"]):
                best = cand
        return best

    def _load_tree_from_disk(self, did: int, fid: str) -> Optional[SubtreeSnapshot]:
        """
        冷启动 / 内存被淘汰后，通过持久化轻量索引定位包含 fid 的磁盘树根并单飞回灌：
        策略按快照自身 root_path 解析（不依赖内存路径），命中后回填面包屑路径提示。
        """
        if self.policies is None:
            return None
        prov = f"gd:{int(did)}"
        try:
            rec = self.policies.find_disk_root(prov, fid)
        except Exception:
            rec = None
        if not rec:
            return None
        root = str(rec.get("root_cid") or "")
        if not root:
            return None
        mem = self.tree_cache.get_tree(did, root)
        if mem is not None and fid in mem.folder_ids:
            return mem
        root_path = [
            {"id": str(n.get("cid") or n.get("id") or ""), "name": str(n.get("name") or "")}
            for n in (rec.get("root_path") or [])
        ]
        pol = self._disk_root_ttl(did, root, root_path)
        if pol is None:
            return None
        lk_key = (int(did), root)
        with self._lock:
            lk = self._disk_load_locks.get(lk_key)
            if lk is None:
                lk = threading.Lock()
                self._disk_load_locks[lk_key] = lk
        with lk:
            mem = self.tree_cache.get_tree(did, root)
            if mem is not None and fid in mem.folder_ids:
                return mem
            disk_hit = self.policies.load_disk_snapshot(prov, root, effective_ttl=int(pol["effective_ttl"]))
            if disk_hit is None:
                return None
            snap = SubtreeSnapshot.from_disk_dict(disk_hit[0], ttl=float(pol["effective_ttl"]), age_sec=disk_hit[1])
            if not snap.root_folder_id or fid not in snap.folder_ids:
                return None
            snap = self.tree_cache.put_loaded_snapshot(did, snap.root_folder_id, snap)
        self._remember_path(did, fid, snap.get_ancestors(fid))
        return snap

    def _find_tree(self, did: int, fid: str) -> Optional[SubtreeSnapshot]:
        hit = self.tree_cache.find_tree_for_folder(did, fid)
        if hit is not None:
            return hit
        return self._load_tree_from_disk(did, fid)

    def _start_tree_rebuild(self, did: int, cli: GDriveClient, tree: SubtreeSnapshot) -> bool:
        """树根强制刷新：后台以树根重建（旧树继续服务），建完原子替换内存并原子覆盖落盘，绝不预先删盘。"""
        root_pol = self._resolve_cache_policy(did, tree.root_folder_id, tree.root_path)
        persist_pol = self._tree_persist_policy(did, tree)
        eff_ttl = float(persist_pol["effective_ttl"]) if persist_pol is not None else float(root_pol["effective_ttl"])
        sdid = tree.shared_drive_id
        sd_nm = self._resolve_shared_drive_name(did, cli, sdid) if sdid else ""
        self.tree_cache.clear_oversized(did, tree.root_folder_id)
        self._log(
            f"[hub115-gd] 树根强制刷新：后台重建 drive={did} root={tree.root_folder_id}（{tree.root_name}），"
            f"期间继续使用旧树，完成后原子替换落盘"
        )

        def _on_stored(snap: SubtreeSnapshot) -> None:
            self._persist_tree(did, snap, persist_pol)

        return self.tree_cache.trigger_warmup(
            did,
            tree.root_folder_id,
            tree.root_name,
            tree.root_path,
            sdid,
            sd_nm,
            cli,
            ttl=eff_ttl,
            on_stored=_on_stored,
            force=True,
        )

    def close(self) -> None:
        with self._lock:
            pairs = list(self._clients.values())
            self._clients.clear()
            self._drive_name_cache.clear()
            self._item_cache.clear()
            self._folder_stat_cache.clear()
            self._thumb_links.clear()
            self._thumb_parent_checked.clear()
            self._thumb_bytes.clear()
            self._thumb_bytes_total = 0
            self._thumb_cooldown.clear()
        for cli, _ in pairs:
            try:
                cli.close()
            except Exception:
                pass
        self.tree_cache.clear()
        self.cache.clear()

    def _remember_items(self, did: int, items: list[dict[str, Any]]) -> None:
        if not items:
            return
        now = time.monotonic()
        with self._lock:
            for it in items:
                fid = str(it.get("id") or "").strip()
                if not fid:
                    continue
                key = (did, fid)
                self._item_cache[key] = (dict(it), now)
                self._item_cache.move_to_end(key)
            while len(self._item_cache) > self._item_cache_max:
                self._item_cache.popitem(last=False)

    def _get_cached_item(self, did: int, fid: str) -> Optional[dict[str, Any]]:
        key = (did, str(fid or "").strip())
        now = time.monotonic()
        with self._lock:
            hit = self._item_cache.get(key)
            if hit is None:
                return None
            data, ts = hit
            if (now - ts) > self._item_cache_ttl:
                self._item_cache.pop(key, None)
                return None
            self._item_cache.move_to_end(key)
            return dict(data)

    def _build_ancestors_fast(
        self,
        did: int,
        cli: GDriveClient,
        folder_id: str,
        *,
        corpus_kind: str = "my_drive",
        drive_id: str = "",
        drive_name: str = "",
        max_depth: int = 24,
    ) -> list[dict[str, str]]:
        """优先纯内存拼接面包屑（0 API）；仅在跳转未知深层链接时按需补查缺失的父节点并写入缓存。"""
        ck = str(corpus_kind or "my_drive").strip()
        if ck == "shared_with_me" and folder_id in ("root", "__shared_with_me__"):
            return [{"id": "__shared_with_me__", "name": "与我共享"}]
        if ck == "starred" and folder_id in ("root", "__starred__"):
            return [{"id": "__starred__", "name": "已加星标"}]
        if ck == "my_drive" and folder_id == "root":
            return [{"id": "root", "name": "我的云端硬盘"}]
        if ck == "shared_drive" and drive_id and folder_id == drive_id:
            return [{"id": drive_id, "name": drive_name or "共享云端硬盘"}]

        chain: list[dict[str, str]] = []
        visited: set[str] = set()
        cur = str(folder_id)
        for _ in range(max(1, int(max_depth))):
            if not cur or cur in visited:
                break
            visited.add(cur)
            if cur == "root":
                chain.append({"id": "root", "name": "我的云端硬盘"})
                break
            if drive_id and cur == drive_id:
                chain.append({"id": drive_id, "name": drive_name or "共享云端硬盘"})
                break
            info = self._get_cached_item(did, cur)
            if info is None:
                try:
                    info = cli.get_file(cur)
                    self._remember_items(did, [info])
                except Exception:
                    chain.append({"id": cur, "name": cur})
                    break
            if drive_id and info.get("id") == drive_id:
                chain.append({"id": drive_id, "name": drive_name or info.get("name") or "共享云端硬盘"})
                break
            chain.append({"id": str(info.get("id") or cur), "name": str(info.get("name") or cur)})
            parents = info.get("parents") or []
            if not parents:
                if ck == "shared_with_me":
                    chain.append({"id": "__shared_with_me__", "name": "与我共享"})
                elif ck == "starred":
                    chain.append({"id": "__starred__", "name": "已加星标"})
                elif ck == "my_drive":
                    chain.append({"id": "root", "name": "我的云端硬盘"})
                break
            cur = str(parents[0])
        chain.reverse()
        return chain

    def _remember_thumb_links(self, did: int, thumbs: Mapping[str, tuple[str, int]]) -> None:
        if not thumbs:
            return
        now = time.monotonic()
        with self._lock:
            for fid, pair in thumbs.items():
                fid_s = str(fid or "").strip()
                if not fid_s:
                    continue
                link = str(pair[0] or "").strip()
                mtime = max(0, int(pair[1] or 0))
                exp = now + (7200.0 if link else 600.0)
                key = (int(did), fid_s)
                self._thumb_links[key] = (link, mtime, exp)
                self._thumb_links.move_to_end(key)
            while len(self._thumb_links) > self._thumb_links_max:
                self._thumb_links.popitem(last=False)

    def _get_cached_thumb_link(self, did: int, fid: str) -> Optional[tuple[str, int]]:
        key = (int(did), str(fid))
        now = time.monotonic()
        with self._lock:
            hit = self._thumb_links.get(key)
            if hit is None:
                return None
            link, mtime, exp = hit
            if now >= exp:
                self._thumb_links.pop(key, None)
                return None
            self._thumb_links.move_to_end(key)
            return link, mtime

    def _get_cached_thumb_bytes(self, did: int, fid: str, mtime: int) -> Optional[bytes]:
        if mtime <= 0:
            return None
        key = (int(did), str(fid), int(mtime))
        now = time.monotonic()
        with self._lock:
            hit = self._thumb_bytes.get(key)
            if hit is None:
                return None
            data, exp = hit
            if now >= exp:
                self._thumb_bytes.pop(key, None)
                self._thumb_bytes_total = max(0, self._thumb_bytes_total - len(data))
                return None
            self._thumb_bytes.move_to_end(key)
            return data

    def _put_cached_thumb_bytes(self, did: int, fid: str, mtime: int, data: bytes) -> None:
        if mtime <= 0 or not data or len(data) > self._thumb_bytes_max // 2:
            return
        key = (int(did), str(fid), int(mtime))
        exp = time.monotonic() + 7200.0
        with self._lock:
            old = self._thumb_bytes.pop(key, None)
            if old is not None:
                self._thumb_bytes_total = max(0, self._thumb_bytes_total - len(old[0]))
            self._thumb_bytes[key] = (data, exp)
            self._thumb_bytes_total += len(data)
            self._thumb_bytes.move_to_end(key)
            while self._thumb_bytes_total > self._thumb_bytes_max and self._thumb_bytes:
                _, (ev_data, _) = self._thumb_bytes.popitem(last=False)
                self._thumb_bytes_total = max(0, self._thumb_bytes_total - len(ev_data))

    def _mark_parent_checked(self, did: int, parent_id: str, ttl: float) -> None:
        key = (int(did), str(parent_id))
        exp = time.monotonic() + max(10.0, float(ttl))
        with self._lock:
            self._thumb_parent_checked[key] = exp
            self._thumb_parent_checked.move_to_end(key)
            while len(self._thumb_parent_checked) > self._thumb_parent_checked_max:
                self._thumb_parent_checked.popitem(last=False)

    def _is_parent_checked_locked(self, did: int, parent_id: str, now: float) -> bool:
        key = (int(did), str(parent_id))
        exp = self._thumb_parent_checked.get(key)
        if exp is None:
            return False
        if now >= exp:
            self._thumb_parent_checked.pop(key, None)
            return False
        self._thumb_parent_checked.move_to_end(key)
        return True

    def _batch_fill_parent_thumbs(self, did: int, fid: str, cli: GDriveClient, parent_id: str, shared_drive_id: str) -> None:
        key = (int(did), str(parent_id))
        fkey = (int(did), str(fid))
        now = time.monotonic()
        with self._lock:
            hit_f = self._thumb_links.get(fkey)
            if hit_f is not None and now < hit_f[2]:
                return
            if self._is_parent_checked_locked(did, parent_id, now):
                return
            ev = self._thumb_batch_inflight.get(key)
            is_leader = ev is None
            if is_leader:
                ev = threading.Event()
                self._thumb_batch_inflight[key] = ev
        if not is_leader:
            ev.wait(timeout=15.0)
            return
        try:
            thumbs = cli.list_thumb_links(parent_id, drive_id=shared_drive_id, max_pages=5)
            self._remember_thumb_links(did, thumbs)
            self._mark_parent_checked(did, parent_id, 600.0)
        except Exception:
            self._mark_parent_checked(did, parent_id, 120.0)
            raise
        finally:
            with self._lock:
                self._thumb_batch_inflight.pop(key, None)
            ev.set()

    def fetch_thumb(
        self,
        drive_id: int,
        file_id: str,
        *,
        if_none_match: str = "",
        etag_matches_fn: Optional[Callable[[str, str], bool]] = None,
        max_bytes: int = 1024 * 1024,
        timeout: float = 8.0,
    ) -> dict[str, Any]:
        """获取 GD 图片/视频缩略图：优先 304 / 内存 LRU / 父目录批量链接缓存，走账号独立 ProxiedPool。"""
        did = int(drive_id)
        fid = str(file_id or "").strip()
        now = time.monotonic()
        with self._lock:
            cd = self._thumb_cooldown.get(did, 0.0)
        if cd > now:
            return {"status": 503, "retry_after": max(1, int(cd - now))}

        meta = self.tree_cache.find_item(did, fid) or self._get_cached_item(did, fid)
        if meta is not None:
            if meta.get("is_dir") or meta.get("is_native_doc") or meta.get("is_shortcut"):
                return {"status": 204}
            mime_m = str(meta.get("mime") or "").strip().lower()
            if mime_m and (mime_m == "image/svg+xml" or not mime_m.startswith(("image/", "video/"))):
                return {"status": 204}
            known_mtime = max(0, int(meta.get("mtime") or 0))
            parent_id = str(meta.get("parent_id") or "").strip()
            if not parent_id and isinstance(meta.get("parents"), list) and meta["parents"]:
                parent_id = str(meta["parents"][0] or "").strip()
            shared_drive_id = str(meta.get("drive_id") or "").strip()
        else:
            known_mtime = 0
            parent_id = ""
            shared_drive_id = ""

        # 已知修改时间且命中客户端 ETag：零网络返回 304
        if known_mtime > 0:
            etag_pre = f'"{did}:{fid}:{known_mtime}"'
            if if_none_match and etag_matches_fn is not None and etag_matches_fn(if_none_match, etag_pre):
                return {"status": 304, "etag": etag_pre, "mtime": known_mtime}
            mem_hit = self._get_cached_thumb_bytes(did, fid, known_mtime)
            if mem_hit is not None:
                return {"status": 200, "data": mem_hit, "etag": etag_pre, "mtime": known_mtime}

        try:
            cli, _ = self._get_client(did)
        except Exception:
            return {"status": 204}

        link_hit = self._get_cached_thumb_link(did, fid)
        if link_hit is None:
            if parent_id and parent_id not in ("__shared_with_me__", "__starred__"):
                try:
                    self._batch_fill_parent_thumbs(did, fid, cli, parent_id, shared_drive_id)
                except GDriveApiError as exc:
                    if exc.status_code == 429 or exc.retryable:
                        with self._lock:
                            self._thumb_cooldown[did] = time.monotonic() + 30.0
                        return {"status": 503, "retry_after": 2}
                except Exception:
                    pass
                link_hit = self._get_cached_thumb_link(did, fid)
                if link_hit is None:
                    # 该父目录刚完成批量拉取但未返回此文件，记入短时无图负缓存防反复单查
                    with self._lock:
                        already = self._is_parent_checked_locked(did, parent_id, time.monotonic())
                    if already:
                        self._remember_thumb_links(did, {fid: ("", known_mtime)})
                        return {"status": 204, "mtime": known_mtime}
            if link_hit is None:
                try:
                    link_pair = cli.get_thumb_link(fid)
                    self._remember_thumb_links(did, {fid: link_pair})
                    link_hit = link_pair
                except GDriveApiError as exc:
                    if exc.status_code == 429 or exc.retryable:
                        with self._lock:
                            self._thumb_cooldown[did] = time.monotonic() + 30.0
                        return {"status": 503, "retry_after": 2}
                    return {"status": 204}
                except Exception:
                    return {"status": 204}

        link, link_mtime = link_hit
        eff_mtime = link_mtime or known_mtime
        etag = f'"{did}:{fid}:{eff_mtime}"' if eff_mtime > 0 else f'"{did}:{fid}:0"'
        if eff_mtime > 0 and if_none_match and etag_matches_fn is not None and etag_matches_fn(if_none_match, etag):
            return {"status": 304, "etag": etag, "mtime": eff_mtime}
        if not link:
            return {"status": 204, "mtime": eff_mtime}

        mem_hit2 = self._get_cached_thumb_bytes(did, fid, eff_mtime)
        if mem_hit2 is not None:
            return {"status": 200, "data": mem_hit2, "etag": etag, "mtime": eff_mtime}

        for attempt in range(2):
            try:
                status_c, body = cli.fetch_thumbnail(link, max_bytes=max_bytes, timeout=timeout)
            except (GDriveApiError, GDriveAuthError, ProxyError):
                return {"status": 204, "mtime": eff_mtime}
            except Exception:
                return {"status": 204, "mtime": eff_mtime}

            if status_c == 200 and body:
                if eff_mtime > 0:
                    self._put_cached_thumb_bytes(did, fid, eff_mtime, body)
                return {"status": 200, "data": body, "etag": etag, "mtime": eff_mtime}

            if status_c == 429:
                with self._lock:
                    self._thumb_cooldown[did] = time.monotonic() + 30.0
                return {"status": 503, "retry_after": 2}

            if status_c in (403, 404) and attempt == 0:
                # 短效链接可能过期：单次重取链接并重试一次
                try:
                    new_link, new_mtime = cli.get_thumb_link(fid)
                    self._remember_thumb_links(did, {fid: (new_link, new_mtime)})
                except GDriveApiError as exc:
                    if exc.status_code == 429 or exc.retryable:
                        with self._lock:
                            self._thumb_cooldown[did] = time.monotonic() + 30.0
                        return {"status": 503, "retry_after": 2}
                    return {"status": 204, "mtime": eff_mtime}
                except Exception:
                    return {"status": 204, "mtime": eff_mtime}
                if not new_link:
                    return {"status": 204, "mtime": new_mtime or eff_mtime}
                link = new_link
                eff_mtime = new_mtime or eff_mtime
                etag = f'"{did}:{fid}:{eff_mtime}"' if eff_mtime > 0 else f'"{did}:{fid}:0"'
                continue
            return {"status": 204, "mtime": eff_mtime}

        return {"status": 204, "mtime": eff_mtime}

    def _get_client(self, drive_id: int) -> tuple[GDriveClient, DriveRuntimeConfig]:
        did = int(drive_id)
        with self._lock:
            hit = self._clients.get(did)
            if hit is not None:
                return hit
        try:
            rt = self._registry.get_drive_runtime(did)
        except (CloudRegistryError, ProxyError) as exc:
            raise self._wrap_exc(exc) from exc

        def _on_rotated(new_rt: str) -> None:
            self._registry.update_refresh_token(did, new_rt)

        def _on_expired(err_msg: str) -> None:
            self._registry.update_status(did, status="auth_expired", last_error=err_msg)

        cli = GDriveClient(
            client_id=rt.client_id,
            client_secret=rt.client_secret,
            refresh_token=rt.refresh_token,
            proxy=rt.proxy,
            rate=rt.rate,
            on_refresh_token_rotated=_on_rotated,
            on_auth_expired=_on_expired,
        )
        with self._lock:
            self._clients[did] = (cli, rt)
        return cli, rt

    def _wrap_exc(self, exc: Exception) -> GDriveServiceError:
        if isinstance(exc, GDriveServiceError):
            return exc
        if isinstance(exc, CloudRegistryError):
            return GDriveServiceError(str(exc), status=exc.status)
        if isinstance(exc, ProxyError):
            return GDriveServiceError(str(exc), status=502, extra={"stage": exc.stage})
        if isinstance(exc, GDriveAuthError):
            return GDriveServiceError(
                str(exc),
                status=424 if exc.invalid_grant else 400,
                extra={"auth_expired": exc.invalid_grant, "stage": exc.stage},
            )
        if isinstance(exc, GDriveApiError):
            st = 424 if exc.status_code == 401 else (exc.status_code if exc.status_code in (400, 403, 404, 429) else 502)
            return GDriveServiceError(str(exc), status=st, extra={"reason": exc.reason, "stage": exc.stage})
        return GDriveServiceError(str(exc), status=500)

    def test_connection(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """
        分阶段测试 Google Drive 连通性（支持已保存云盘 id 或未保存表单草稿）。
        绝不回显原始响应体，仅返回结构化耗时、账号邮箱、空间配额与精确出错阶段。
        """
        try:
            rt = self._registry.build_draft_runtime(payload)
        except CloudRegistryError as exc:
            return {
                "ok": False,
                "stages": {},
                "error_stage": "config",
                "error": str(exc),
            }

        stages: dict[str, float] = {}
        cli = GDriveClient(
            client_id=rt.client_id,
            client_secret=rt.client_secret,
            refresh_token=rt.refresh_token,
            proxy=rt.proxy,
            rate=rt.rate,
            timeout=18.0,
        )
        try:
            cli.auth.get_token(force_refresh=True, fresh_conn=True, timing_sink=stages)
            info = cli.about(fresh_conn=False, timing_sink=stages)
            if rt.id > 0:
                self._registry.update_status(
                    rt.id,
                    status="ok",
                    last_error="",
                    email=info.get("email", ""),
                    quota=info.get("quota") or {},
                )
                # 测试连接仅重建客户端连接（刷新令牌 / 代理），绝不淘汰该盘已缓存的树与分页
                self._drop_client(rt.id)
            return {
                "ok": True,
                "stages": {
                    "proxy_ms": stages.get("proxy_ms", 0.0),
                    "tls_ms": stages.get("tls_ms", 0.0),
                    "oauth_ms": stages.get("oauth_ms", 0.0),
                    "api_ms": stages.get("api_ms", 0.0),
                },
                "proxy": rt.proxy.safe_summary(),
                "email": info.get("email", ""),
                "display_name": info.get("display_name", ""),
                "quota": info.get("quota") or {},
                "error_stage": "",
                "error": "",
            }
        except ProxyError as exc:
            if rt.id > 0:
                self._registry.update_status(rt.id, status="error", last_error=str(exc))
            return {
                "ok": False,
                "stages": stages,
                "proxy": rt.proxy.safe_summary(),
                "error_stage": exc.stage,
                "error": str(exc),
            }
        except GDriveAuthError as exc:
            if rt.id > 0:
                self._registry.update_status(
                    rt.id,
                    status="auth_expired" if exc.invalid_grant else "error",
                    last_error=str(exc),
                )
            return {
                "ok": False,
                "stages": stages,
                "proxy": rt.proxy.safe_summary(),
                "error_stage": "oauth",
                "error": str(exc),
            }
        except GDriveApiError as exc:
            if rt.id > 0:
                self._registry.update_status(rt.id, status="error", last_error=str(exc))
            return {
                "ok": False,
                "stages": stages,
                "proxy": rt.proxy.safe_summary(),
                "error_stage": "api",
                "error": str(exc),
            }
        except Exception as exc:
            return {
                "ok": False,
                "stages": stages,
                "proxy": rt.proxy.safe_summary(),
                "error_stage": "api",
                "error": f"{type(exc).__name__}: {exc}",
            }
        finally:
            cli.close()

    def get_roots(self, drive_id: int, *, page_token: str = "", refresh: bool = False) -> dict[str, Any]:
        """获取该 Google Drive 账号的全部入口空间（我的云端硬盘 + 分页共享云端硬盘 + 与我共享 + 已加星标）。"""
        did = int(drive_id)
        key = ("gd_roots", did, str(page_token or ""))
        owner_cid = f"gd:{did}:roots"
        cli, rt = self._get_client(did)

        def _fetch() -> dict[str, Any]:
            try:
                sd = cli.list_shared_drives(page_token=page_token, page_size=100)
                now = time.monotonic()
                with self._lock:
                    for d in sd["drives"]:
                        self._drive_name_cache[(did, d["id"])] = (d["name"], now)
                return {
                    "drive_id": did,
                    "drive_name": rt.name,
                    "email": rt.account_email,
                    "quota": rt.quota,
                    "default_root": {"kind": rt.root_kind, "id": rt.root_id},
                    "my_drive": {"id": "root", "name": "我的云端硬盘"},
                    "shared_drives": sd["drives"],
                    "next_page_token": sd["next_page_token"],
                    "shared_with_me": {"id": "__shared_with_me__", "name": "与我共享"},
                    "starred": {"id": "__starred__", "name": "已加星标"},
                }
            except Exception as exc:
                raise self._wrap_exc(exc) from exc

        res, cached = self.cache.get_or_fetch(
            key,
            ttl=600.0,
            force=bool(refresh),
            owner_cid=owner_cid,
            fetch_fn=_fetch,
        )
        res["cached"] = cached
        return res

    def _resolve_shared_drive_name(self, did: int, cli: GDriveClient, shared_drive_id: str) -> str:
        if not shared_drive_id:
            return ""
        now = time.monotonic()
        with self._lock:
            hit = self._drive_name_cache.get((did, shared_drive_id))
            if hit and (now - hit[1]) < 600.0:
                return hit[0]
        try:
            meta = cli.get_drive_meta(shared_drive_id)
            nm = str(meta.get("name") or shared_drive_id)
            with self._lock:
                self._drive_name_cache[(did, shared_drive_id)] = (nm, now)
            return nm
        except Exception:
            return shared_drive_id

    def _resolve_cache_policy(
        self,
        did: int,
        folder_id: str,
        path_nodes: Optional[list[dict[str, str]]] = None,
    ) -> dict[str, Any]:
        if self.policies is None:
            return {
                "effective_ttl": int(self.tree_cache._ttl),
                "is_permanent": False,
                "source": "default",
                "own_ttl": None,
                "inherited_from": "",
                "inherited_name": "",
                "default_ttl": int(self.tree_cache._ttl),
            }
        return self.policies.resolve(
            f"gd:{int(did)}",
            str(folder_id),
            path_nodes,
            default_ttl=int(self.tree_cache._ttl),
        )

    def set_dir_cache_policy(self, drive_id: int, folder_id: str, ttl_sec: Optional[int]) -> dict[str, Any]:
        """设置或重置（ttl_sec=None）Google Drive 文件夹自定义缓存秒数（0 = 永久缓存，仅手动强制刷新失效）。"""
        did = int(drive_id)
        try:
            fid = extract_gd_folder_id(folder_id)
        except GDriveApiError as exc:
            raise GDriveServiceError(str(exc), status=400) from exc
        if self.policies is None:
            raise GDriveServiceError("未启用目录缓存策略存储", status=500)
        prov = f"gd:{did}"
        eff_own = self.policies.set_policy(prov, fid, ttl_sec)
        if eff_own == 0:
            # 清除该盘所有 oversized 黑名单，允许按永久缓存大盘上限（25 万项）重建完整树并落盘
            self.tree_cache.clear_oversized(did)
        cont = self.tree_cache.find_tree_for_folder(did, fid)
        path_nodes = cont.get_ancestors(fid) if cont is not None else self._get_path_hint(did, fid)
        pol = self._resolve_cache_policy(did, fid, path_nodes)
        tree = self.tree_cache.update_ttl_for_folder(did, fid, float(pol["effective_ttl"]))
        if tree is not None:
            if DirCachePolicyStore.should_persist_disk(pol["effective_ttl"], pol["source"]):
                self._persist_tree(did, tree, pol)
            elif eff_own is None:
                self.policies.delete_disk_snapshot(prov, tree.root_folder_id, reason="user-policy-reset")
        elif cont is not None and eff_own == 0:
            # 在已缓存的父树内把子文件夹设为永久：父树整体落盘（之后冷启动可经索引直接回灌）
            self._persist_tree(did, cont, pol)
        if eff_own is None or eff_own > 0:
            self.cache.clear()
        return pol

    def list_dir(
        self,
        drive_id: int,
        *,
        folder_id: str = "root",
        corpus_kind: str = "my_drive",
        shared_drive_id: str = "",
        page_token: str = "",
        limit: int = 100,
        order: str = "name",
        asc: bool = True,
        refresh: bool = False,
        local_only: bool = False,
        file_filter: Optional[FileFilter] = None,
    ) -> dict[str, Any]:
        if local_only and refresh:
            raise GDriveServiceError("local_only 与 refresh 不能同时启用", status=400)
        did = int(drive_id)
        try:
            fid = extract_gd_folder_id(folder_id)
            sdid = extract_gd_folder_id(shared_drive_id) if str(shared_drive_id or "").strip() else ""
        except GDriveApiError as exc:
            raise GDriveServiceError(str(exc), status=400) from exc

        ck = str(corpus_kind or "my_drive").strip()
        if ck not in ("my_drive", "shared_drive", "shared_with_me", "starred", "folder"):
            ck = "my_drive"
        if fid == "__shared_with_me__":
            ck = "shared_with_me"
        elif fid == "__starred__":
            ck = "starred"
        elif ck == "shared_drive" and not sdid and fid != "root":
            sdid = fid

        max_lim = 2000 if local_only else 200
        lim = max(1 if local_only else 20, min(max_lim, int(limit or 100)))
        ord_key = str(order or "name").strip().lower()
        order_by = _ORDER_MAP.get((ord_key, bool(asc)), "folder,name_natural")
        ptok = str(page_token or "").strip()

        cli, rt = self._get_client(did)

        # 0) 定位所属树：内存 -> 持久化轻量索引 find_disk_root 回灌（冷启动直接进孙文件夹也能命中父树快照）；
        #    策略一律按树 / 快照自带的 root_path + 树内相对链解析，未入树时退回路径提示，不再「不传路径」。
        is_virtual = fid in ("__shared_with_me__", "__starred__")
        hit_tree: Optional[SubtreeSnapshot] = None if is_virtual else self._find_tree(did, fid)
        if hit_tree is not None:
            pol = self._resolve_cache_policy(did, fid, hit_tree.get_ancestors(fid))
        else:
            pol = self._resolve_cache_policy(did, fid, self._get_path_hint(did, fid))

        # 1) 强制刷新（refresh=1）绝不预先删盘、绝不淘汰整棵父树：
        #    - 目标在树内且非树根：后台只重扫该文件夹子树并嫁接；本次直接走 API 返回最新直接子项；
        #    - 目标就是树根：后台重建（旧树继续服务），完成后原子替换内存并覆盖落盘；
        #    - 不在任何树内：按普通分页强制回源（并允许重新尝试此前被判定为超大的目录）。
        graft_started = False
        if refresh:
            if hit_tree is not None and fid != hit_tree.root_folder_id:
                tree_ref = hit_tree

                def _on_graft_stored(snap: SubtreeSnapshot) -> None:
                    self._persist_tree(did, snap)

                def _on_graft_fallback() -> None:
                    cur = self.tree_cache.get_tree(did, tree_ref.root_folder_id) or tree_ref
                    self._log(
                        f"[hub115-gd] 子文件夹 {fid} 局部重扫超出上限，降级为后台整树重建 root={cur.root_folder_id}（旧树继续服务）"
                    )
                    self._start_tree_rebuild(did, cli, cur)

                graft_started = self.tree_cache.trigger_graft(
                    did,
                    hit_tree.root_folder_id,
                    fid,
                    cli,
                    shared_drive_id=hit_tree.shared_drive_id,
                    on_stored=_on_graft_stored,
                    on_fallback=_on_graft_fallback,
                )
                if graft_started:
                    self._log(f"[hub115-gd] 子文件夹强制刷新：仅后台重扫嫁接 drive={did} folder={fid}（父树 {hit_tree.root_folder_id} 不删盘）")
                hit_tree = None  # 本次走 API 返回最新直接子项
            elif hit_tree is not None:
                self._start_tree_rebuild(did, cli, hit_tree)
            else:
                self.tree_cache.clear_oversized(did, fid)

        # 2) 命中树：0-API / 0ms 返回（自带全量文件夹递归大小）；后台重建 / 嫁接进行中时 tree_warming 保持 True
        if hit_tree is not None:
            mem_off = 0
            if ptok.startswith("mem:") and ptok[4:].isdigit():
                mem_off = int(ptok[4:])
            if file_filter is not None:
                pg = hit_tree.filter_files(fid, file_filter, offset=mem_off, limit=lim, order=ord_key, asc=bool(asc))
                if pg is None:
                    pg = {"items": [], "total": 0, "next_page_token": "", "next_offset": mem_off, "has_more": False, "path": hit_tree.get_ancestors(fid)}
            else:
                pg = hit_tree.list_folder(fid, offset=mem_off, limit=lim, order=ord_key, asc=bool(asc))
            pol = self._resolve_cache_policy(did, fid, pg["path"])
            self._remember_path(did, fid, pg["path"])
            rem_tree = hit_tree.remaining_ttl()
            exp_ts = int(time.time() + rem_tree) if rem_tree > 0.0 else 0
            t_root = hit_tree.root_folder_id
            grafting = self.tree_cache.is_grafting(did, t_root)
            res_tree: dict[str, Any] = {
                "drive_id": did,
                "drive_name": rt.name,
                "corpus_kind": "shared_drive" if hit_tree.shared_drive_id else ck,
                "shared_drive_id": hit_tree.shared_drive_id or sdid,
                "folder_id": fid,
                "path": pg["path"],
                "items": pg["items"],
                "total": pg["total"],
                "next_page_token": pg["next_page_token"],
                "limit": lim,
                "cached": True,
                "tree_cached": True,
                "tree_warming": self.tree_cache.is_refreshing(did, t_root),
                "tree_reconciling": grafting,
                "tree_dirty": False,
                "tree_root": t_root,
                "tree_oversized": False,
                "cache_rev": f"t:{t_root}:{hit_tree.rev}",
                "cache_policy": pol,
                "cache_expires_at": exp_ts,
            }
            if file_filter is not None:
                res_tree.update(
                    {
                        "filter": file_filter.to_dict(),
                        "recursive": True,
                        "filter_source": "tree",
                        "count": int(pg["total"]),
                        "next_offset": int(pg.get("next_offset") or (mem_off + len(pg["items"]))),
                        "has_more": bool(pg.get("has_more")),
                        "partial": False,
                        "partial_reason": "",
                        "scanning": False,
                        "scan": {"dirs": 0, "entries": 0},
                    }
                )
            return res_tree

        # local_only 或携带内存树游标 mem: 但树已失效时，绝不回源打 Google API
        if local_only or ptok.startswith("mem:"):
            raise GDriveServiceError(
                "Google Drive 本地子树缓存未命中，已跳过云端回源",
                status=409,
                extra={"local_miss": True},
            )

        if file_filter is not None:
            return self._list_dir_filtered_live(
                did,
                cli,
                rt,
                fid=fid,
                ck=ck,
                sdid=sdid,
                ptok=ptok,
                lim=lim,
                order_by=order_by,
                refresh=refresh,
                pol=pol,
                graft_started=graft_started,
                file_filter=file_filter,
            )

        cache_cid = f"gd:{did}:{ck}:{sdid}:{fid}"
        key = ("gd_list", did, ck, sdid, fid, ptok, lim, order_by)

        def _fetch() -> dict[str, Any]:
            try:
                eff_ck = ck
                eff_sdid = sdid
                # 按文件夹 ID/链接直达时自动识别其所属团队盘（如有）
                if ck == "folder" and fid not in ("root", "__shared_with_me__", "__starred__") and not eff_sdid:
                    fmeta = self._get_cached_item(did, fid)
                    if fmeta is None:
                        try:
                            fmeta = cli.get_file(fid)
                            self._remember_items(did, [fmeta])
                        except Exception:
                            fmeta = None
                    if fmeta and fmeta.get("drive_id"):
                        eff_sdid = str(fmeta["drive_id"])
                        eff_ck = "shared_drive"

                page = cli.list_folder(
                    fid,
                    drive_id=eff_sdid,
                    corpus_kind=eff_ck,
                    page_token=ptok,
                    page_size=lim,
                    order_by=order_by,
                    with_thumbs=True,
                )
                self._remember_items(did, page["items"])
                self._remember_thumb_links(did, page.get("thumbs") or {})
                sd_name = self._resolve_shared_drive_name(did, cli, eff_sdid) if eff_sdid else ""
                path = self._build_ancestors_fast(
                    did,
                    cli,
                    fid,
                    corpus_kind=eff_ck,
                    drive_id=eff_sdid,
                    drive_name=sd_name,
                )
                return {
                    "drive_id": did,
                    "drive_name": rt.name,
                    "corpus_kind": eff_ck,
                    "shared_drive_id": eff_sdid,
                    "folder_id": fid,
                    "path": path,
                    "items": page["items"],
                    "next_page_token": page["next_page_token"],
                    "limit": lim,
                }
            except Exception as exc:
                raise self._wrap_exc(exc) from exc

        page_ttl = (
            0.0
            if pol["is_permanent"]
            else (float(pol["effective_ttl"]) if pol["source"] != "default" else self.cache.list_ttl)
        )
        res, cached = self.cache.get_or_fetch(
            key,
            ttl=page_ttl,
            force=bool(refresh),
            owner_cid=cache_cid,
            fetch_fn=_fetch,
        )
        path_out_resolved = res.get("path") or []
        pol = self._resolve_cache_policy(did, fid, path_out_resolved)
        self._remember_path(did, fid, path_out_resolved)
        # 若该目录已有按需统计缓存，或某子文件夹已在子树缓存中，直接回填精确大小（支持用更新/精确结果覆盖旧 partial）
        now_m = time.monotonic()
        with self._lock:
            for it in res.get("items") or []:
                if it.get("is_dir") and (not it.get("size_ready") or it.get("size_partial")):
                    sub_id = str(it.get("id") or "")
                    st_hit = self._folder_stat_cache.get((did, sub_id))
                    if st_hit is not None and (now_m - st_hit[1]) <= self._item_cache_ttl:
                        it.update(st_hit[0])
        for it in res.get("items") or []:
            if it.get("is_dir") and (not it.get("size_ready") or it.get("size_partial")):
                th = self.tree_cache.find_item(did, str(it.get("id") or ""))
                if th is not None and th.get("size_ready"):
                    it["size"] = th["size"]
                    it["file_count"] = th["file_count"]
                    it["folder_count"] = th["folder_count"]
                    it["size_ready"] = True
                    it["size_partial"] = False

        # 2) 仅在点进具体子目录（非共享盘根目录、非我的云端硬盘 root、非虚拟视图）且是首页时，
        #    后台异步用 6 线程预热「当前子目录」的轻量子树，绝不在根目录全量扫 50W 文件的大盘！
        eff_sdid_out = str(res.get("shared_drive_id") or "")
        is_drive_root = (
            fid in ("root", "__shared_with_me__", "__starred__")
            or (bool(eff_sdid_out) and fid == eff_sdid_out)
        )
        warming = False
        if not is_drive_root and not ptok:
            path_out = res.get("path") or []
            rname = str(path_out[-1]["name"]) if path_out else fid
            sd_nm = self._resolve_shared_drive_name(did, cli, eff_sdid_out) if eff_sdid_out else ""

            def _save_partial(d_id: int, f_id: str, st_dict: dict[str, Any]) -> None:
                with self._lock:
                    self._folder_stat_cache[(d_id, f_id)] = (dict(st_dict), time.monotonic())
                    self._folder_stat_cache.move_to_end((d_id, f_id))
                    while len(self._folder_stat_cache) > 500:
                        self._folder_stat_cache.popitem(last=False)

            pol_store = pol

            def _on_gd_tree_stored(snap: SubtreeSnapshot) -> None:
                self._persist_tree(did, snap, pol_store)

            warming = self.tree_cache.trigger_warmup(
                did,
                fid,
                rname,
                path_out,
                eff_sdid_out,
                sd_nm,
                cli,
                initial_items=res.get("items") or [],
                initial_complete=not bool(res.get("next_page_token")),
                on_partial_stats=_save_partial,
                ttl=float(pol["effective_ttl"]),
                on_stored=_on_gd_tree_stored,
            )

        warming = bool(warming or graft_started)
        rem_pg = self.cache.get_remaining_ttl(key)
        res["cached"] = cached
        res["tree_cached"] = False
        res["tree_warming"] = warming
        res["tree_reconciling"] = bool(graft_started)
        res["tree_dirty"] = False
        res["tree_root"] = ""
        res["cache_rev"] = f"p:{int(getattr(self.cache, '_gen', 0) or 0)}"
        res["tree_oversized"] = (not warming) and self.tree_cache.is_oversized(did, fid, eff_sdid_out)
        res["cache_policy"] = pol
        res["cache_expires_at"] = int(time.time() + rem_pg) if (rem_pg is not None and rem_pg > 0.0 and not pol["is_permanent"]) else 0
        return res

    def _list_dir_filtered_live(
        self,
        did: int,
        cli: GDriveClient,
        rt: DriveRuntimeConfig,
        *,
        fid: str,
        ck: str,
        sdid: str,
        ptok: str,
        lim: int,
        order_by: str,
        refresh: bool,
        pol: dict[str, Any],
        graft_started: bool,
        file_filter: FileFilter,
    ) -> dict[str, Any]:
        """GD 未建树（或根目录/虚拟目录）时的当前文件夹逐页筛选：单次最多消费 5 个上游页，不截断已消费页。"""
        cache_cid = f"gd:{did}:{ck}:{sdid}:{fid}"
        key = ("gd_filter_dir", did, ck, sdid, fid, file_filter.file_type, file_filter.suffix, ptok, lim, order_by)

        def _fetch() -> dict[str, Any]:
            try:
                eff_ck = ck
                eff_sdid = sdid
                if ck == "folder" and fid not in ("root", "__shared_with_me__", "__starred__") and not eff_sdid:
                    fmeta = self._get_cached_item(did, fid)
                    if fmeta is None:
                        try:
                            fmeta = cli.get_file(fid)
                            self._remember_items(did, [fmeta])
                        except Exception:
                            fmeta = None
                    if fmeta and fmeta.get("drive_id"):
                        eff_sdid = str(fmeta["drive_id"])
                        eff_ck = "shared_drive"

                matched: list[dict[str, Any]] = []
                cur_tok = ptok
                upstream_size = max(100, min(lim, 200))
                for _ in range(5):
                    page = cli.list_folder(
                        fid,
                        drive_id=eff_sdid,
                        corpus_kind=eff_ck,
                        page_token=cur_tok,
                        page_size=upstream_size,
                        order_by=order_by,
                        with_thumbs=True,
                    )
                    raw_items = page.get("items") or []
                    self._remember_items(did, raw_items)
                    self._remember_thumb_links(did, page.get("thumbs") or {})
                    for it in raw_items:
                        if file_filter.matches(
                            it.get("name") or "",
                            is_dir=bool(it.get("is_dir")),
                            mime=str(it.get("mime") or ""),
                            shortcut_target_mime=str(it.get("shortcut_target_mime") or ""),
                        ):
                            matched.append(it)
                    cur_tok = str(page.get("next_page_token") or "")
                    if not cur_tok or len(matched) >= lim:
                        break

                sd_name = self._resolve_shared_drive_name(did, cli, eff_sdid) if eff_sdid else ""
                path = self._build_ancestors_fast(
                    did,
                    cli,
                    fid,
                    corpus_kind=eff_ck,
                    drive_id=eff_sdid,
                    drive_name=sd_name,
                )
                return {
                    "drive_id": did,
                    "drive_name": rt.name,
                    "corpus_kind": eff_ck,
                    "shared_drive_id": eff_sdid,
                    "folder_id": fid,
                    "path": path,
                    "items": matched,
                    "next_page_token": cur_tok,
                    "limit": lim,
                }
            except Exception as exc:
                raise self._wrap_exc(exc) from exc

        res, cached = self.cache.get_or_fetch(
            key,
            ttl=self.cache.search_ttl,
            force=bool(refresh),
            owner_cid=cache_cid,
            fetch_fn=_fetch,
        )
        path_out = res.get("path") or []
        pol_out = self._resolve_cache_policy(did, fid, path_out)
        self._remember_path(did, fid, path_out)
        eff_sdid_out = str(res.get("shared_drive_id") or "")
        next_tok = str(res.get("next_page_token") or "")
        warming = bool(graft_started or self.tree_cache.is_refreshing(did, fid))
        res.update(
            {
                "filter": file_filter.to_dict(),
                "recursive": False,
                "filter_source": "dir",
                "count": None,
                "total": None,
                "next_offset": 0,
                "has_more": bool(next_tok),
                "partial": False,
                "partial_reason": "",
                "scanning": False,
                "scan": {"dirs": 0, "entries": 0},
                "cached": cached,
                "tree_cached": False,
                "tree_warming": warming,
                "tree_reconciling": bool(graft_started),
                "tree_dirty": False,
                "tree_root": "",
                "cache_rev": f"p:{int(getattr(self.cache, '_gen', 0) or 0)}",
                "tree_oversized": (not warming) and self.tree_cache.is_oversized(did, fid, eff_sdid_out),
                "cache_policy": pol_out,
                "cache_expires_at": 0,
            }
        )
        return res

    def _compute_folder_stats_bounded(
        self,
        did: int,
        cli: GDriveClient,
        folder_id: str,
        *,
        shared_drive_id: str = "",
        max_dirs: int = 80,
        timeout_sec: float = 4.5,
    ) -> dict[str, Any]:
        """对单个文件夹（兼容共享盘与我的云端硬盘，正确透传 drive_id）执行 6 线程有界 BFS 快速统计大小与数量。"""
        from collections import deque
        from concurrent.futures import ThreadPoolExecutor

        t0 = time.monotonic()
        corpus = "shared_drive" if shared_drive_id else "my_drive"
        q: deque[str] = deque([folder_id])
        seen: set[str] = {folder_id}
        tot_bytes = 0
        tot_files = 0
        tot_dirs = 0
        scanned = 0
        partial = False

        def _scan_one(cid_c: str) -> tuple[int, int, int, list[str], bool]:
            b = f = d = 0
            subs: list[str] = []
            part = False
            pt = ""
            while True:
                pg = cli.list_folder(
                    cid_c,
                    drive_id=shared_drive_id,
                    corpus_kind=corpus,
                    page_token=pt,
                    page_size=1000,
                    order_by="",
                )
                for it in pg["items"]:
                    if it.get("trashed"):
                        continue
                    if it.get("is_dir"):
                        d += 1
                        subs.append(str(it["id"]))
                    else:
                        f += 1
                        b += max(0, int(it.get("size") or 0))
                pt = str(pg.get("next_page_token") or "")
                if not pt:
                    break
                if (time.monotonic() - t0) > timeout_sec:
                    part = True
                    break
            return b, f, d, subs, part

        with ThreadPoolExecutor(max_workers=6, thread_name_prefix=f"hub115-gdstat-{did}") as pool:
            while q:
                if scanned >= max_dirs or (time.monotonic() - t0) > timeout_sec:
                    partial = True
                    break
                batch: list[str] = []
                while q and len(batch) < 6 and (scanned + len(batch)) < max_dirs:
                    batch.append(q.popleft())
                if not batch:
                    break
                scanned += len(batch)
                futs = [pool.submit(_scan_one, c) for c in batch]
                for fut in futs:
                    b, f, d, subs, part = fut.result()
                    tot_bytes += b
                    tot_files += f
                    tot_dirs += d
                    if part:
                        partial = True
                    for sid in subs:
                        if sid not in seen:
                            seen.add(sid)
                            q.append(sid)

        stats = {
            "size": tot_bytes,
            "file_count": tot_files,
            "folder_count": tot_dirs,
            "size_ready": True,
            "size_partial": partial,
        }
        with self._lock:
            self._folder_stat_cache[(did, folder_id)] = (dict(stats), time.monotonic())
            self._folder_stat_cache.move_to_end((did, folder_id))
            while len(self._folder_stat_cache) > 500:
                self._folder_stat_cache.popitem(last=False)
        return stats

    def get_item_info(self, drive_id: int, file_id: str, *, refresh: bool = False) -> dict[str, Any]:
        did = int(drive_id)
        try:
            fid = extract_gd_folder_id(file_id)
        except GDriveApiError as exc:
            raise GDriveServiceError(str(exc), status=400) from exc
        cli, rt = self._get_client(did)
        try:
            # 1) 优先零开销命中已缓存的子目录树（自带精确递归总大小、文件数、目录数与完整面包屑）
            if not refresh:
                thit = self.tree_cache.find_item(did, fid)
                if thit is not None:
                    thit["drive_name"] = rt.name
                    thit["cached"] = True
                    if thit.get("is_dir"):
                        thit["cache_policy"] = self._resolve_cache_policy(did, fid, thit.get("path") or [])
                    return thit

            info = None if refresh else self._get_cached_item(did, fid)
            from_cache = info is not None
            if info is None:
                info = cli.get_file(fid)
                self._remember_items(did, [info])
            sdid = str(info.get("drive_id") or "")
            sd_name = self._resolve_shared_drive_name(did, cli, sdid) if sdid else ""

            # 2) 选中文件夹（无论是共享盘还是我的云端硬盘）按需 6 线程快速统计大小并缓存，供表格回填与详情展示
            if info.get("is_dir") and not info.get("size_ready"):
                st_cached = None
                if not refresh:
                    with self._lock:
                        h = self._folder_stat_cache.get((did, fid))
                        if h is not None and (time.monotonic() - h[1]) <= self._item_cache_ttl:
                            st_cached = dict(h[0])
                stats = (
                    st_cached
                    if st_cached is not None
                    else self._compute_folder_stats_bounded(did, cli, fid, shared_drive_id=sdid)
                )
                info.update(stats)

            path = self._build_ancestors_fast(
                did,
                cli,
                fid,
                corpus_kind="shared_drive" if sdid else "my_drive",
                drive_id=sdid,
                drive_name=sd_name,
            )
            info["path"] = path
            info["drive_name"] = rt.name
            info["cached"] = from_cache
            if info.get("is_dir"):
                info["cache_policy"] = self._resolve_cache_policy(did, fid, path)
            return info
        except Exception as exc:
            raise self._wrap_exc(exc) from exc

    def media_source(self, drive_id: int, file_id: str) -> tuple[GDriveClient, dict[str, Any]]:
        """返回供 MediaInfo 探测或流式下载使用的 (GDriveClient, 文件元数据)。"""
        did = int(drive_id)
        try:
            fid = extract_gd_folder_id(file_id)
        except GDriveApiError as exc:
            raise GDriveServiceError(str(exc), status=400) from exc
        cli, rt = self._get_client(did)
        try:
            info = self.tree_cache.find_item(did, fid) or self._get_cached_item(did, fid)
            if info is None or (not info.get("is_dir") and int(info.get("size") or 0) <= 0 and not info.get("sha1")):
                info = cli.get_file(fid)
                self._remember_items(did, [info])
            if info.get("is_dir"):
                raise GDriveServiceError("文件夹不支持此操作，请选择单个文件", status=400)
            if info.get("is_native_doc") or str(info.get("mime") or "").startswith("application/vnd.google-apps."):
                raise GDriveServiceError("Google 在线文档（Docs/Sheets/快捷方式）不支持二进制流读取", status=400)
            sdid = str(info.get("drive_id") or "")
            path_nodes = info.get("path")
            if not path_nodes:
                sd_name = self._resolve_shared_drive_name(did, cli, sdid) if sdid else ""
                path_nodes = self._build_ancestors_fast(
                    did,
                    cli,
                    fid,
                    corpus_kind="shared_drive" if sdid else "my_drive",
                    drive_id=sdid,
                    drive_name=sd_name,
                )
            full_p = "/" + "/".join(str(n.get("name") or "") for n in (path_nodes or []) if n.get("name"))
            if not full_p.endswith("/" + str(info.get("name") or "")):
                full_p = (full_p.rstrip("/") + "/" + str(info.get("name") or "")).replace("//", "/")
            meta = {
                "id": fid,
                "drive_id": did,
                "drive_name": rt.name,
                "name": str(info.get("name") or fid),
                "size": max(0, int(info.get("size") or 0)),
                "sha1": str(info.get("sha1") or "").strip().upper(),
                "md5": str(info.get("md5") or "").strip().lower(),
                "mtime": max(0, int(info.get("mtime") or 0)),
                "mime": str(info.get("mime") or "application/octet-stream"),
                "path": full_p,
            }
            return cli, meta
        except GDriveServiceError:
            raise
        except Exception as exc:
            raise self._wrap_exc(exc) from exc

    def make_download_link(self, *, drive_id: int, file_id: str) -> dict[str, Any]:
        """签发 Google Drive 浏览器流式下载短期令牌（弹出系统保存路径对话框，TTL 120s，限速 15 次/分钟）。"""
        now = time.monotonic()
        with self._dl_lock:
            while self._dl_hits and (now - self._dl_hits[0]) > 60.0:
                self._dl_hits.popleft()
            if len(self._dl_hits) >= 15:
                raise GDriveServiceError("Google Drive 下载请求过于频繁（上限 15 次/分钟），请稍候重试", status=429)
            self._dl_hits.append(now)

        _cli, meta = self.media_source(drive_id, file_id)
        tok = secrets.token_urlsafe(24)
        exp = time.monotonic() + 120.0
        with self._dl_lock:
            for k in [k for k, v in self._dl_tokens.items() if v["exp"] < now]:
                self._dl_tokens.pop(k, None)
            self._dl_tokens[tok] = {
                "drive_id": int(drive_id),
                "file_id": meta["id"],
                "name": meta["name"],
                "size": meta["size"],
                "mime": meta["mime"],
                "exp": exp,
            }
        return {"url": f"/api/gd/dl/{tok}", "name": meta["name"], "size": meta["size"]}

    def resolve_download_token(self, token: str) -> Optional[tuple[GDriveClient, dict[str, Any]]]:
        """校验 GD 短期下载令牌（TTL 内允许浏览器发 Range 续传请求）并返回 (GDriveClient, meta)。"""
        tok = str(token or "").strip()
        if not tok:
            return None
        now = time.monotonic()
        with self._dl_lock:
            rec = self._dl_tokens.get(tok)
            if rec is None or rec["exp"] < now:
                self._dl_tokens.pop(tok, None)
                return None
            rec_copy = dict(rec)
        cli, _rt = self._get_client(int(rec_copy["drive_id"]))
        return cli, rec_copy

    def acquire_download_slot(self, timeout: float = 5.0) -> bool:
        return self._dl_sem.acquire(timeout=timeout)

    def release_download_slot(self) -> None:
        try:
            self._dl_sem.release()
        except ValueError:
            pass


__all__ = ["GDriveBrowseService", "GDriveServiceError"]
