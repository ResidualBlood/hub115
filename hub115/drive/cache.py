# -*- coding: utf-8 -*-
"""
云盘浏览器后端缓存与可信条目注册表：
  - PageCache    : LRU(160 页) + TTL(列表 30s / 搜索 20s) + single-flight 并发合并 + 按祖先链精准失效；
  - ItemRegistry : LRU(20,000 条) 保存列表/搜索返回的可信 115 元数据（写操作绝不信任浏览器回传的元数据），
                   同时缓存目录祖先链（LRU 2,000）支撑 0 API 的路径保护与自包含移动校验。
"""

from __future__ import annotations

import copy
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import Future
from typing import Any, Optional


class PageCache:
    """带 single-flight 与祖先链精准淘汰的轻量分页 LRU 缓存。"""

    def __init__(self, *, max_entries: int = 160, list_ttl: float = 30.0, search_ttl: float = 20.0):
        self.max_entries = max(16, int(max_entries))
        self.list_ttl = float(list_ttl)
        self.search_ttl = float(search_ttl)
        self._lock = threading.Lock()
        self._gen = 0
        # key -> (expires_at, data, owner_cid, ancestor_cids)
        self._store: OrderedDict[tuple[Any, ...], tuple[float, dict[str, Any], str, frozenset[str]]] = OrderedDict()
        self._inflight: dict[tuple[Any, ...], Future[dict[str, Any]]] = {}

    def get_or_fetch(
        self,
        key: tuple[Any, ...],
        *,
        ttl: float,
        force: bool,
        owner_cid: str,
        fetch_fn: Callable[[], dict[str, Any]],
        ancestors_fn: Optional[Callable[[dict[str, Any]], Iterable[str]]] = None,
    ) -> tuple[dict[str, Any], bool]:
        """命中有效缓存直接返回深拷贝；同 key 并发请求自动 single-flight 合并；通过 generation 杜绝写后旧读回填。"""
        now = time.monotonic()
        wait_fut: Optional[Future[dict[str, Any]]] = None
        own_fut: Optional[Future[dict[str, Any]]] = None
        start_gen = 0

        with self._lock:
            start_gen = self._gen
            if not force:
                hit = self._store.get(key)
                if hit is not None:
                    exp, data, _, _ = hit
                    if exp > now:
                        self._store.move_to_end(key)
                        return copy.deepcopy(data), True
                    self._store.pop(key, None)
                existing = self._inflight.get(key)
                if existing is not None:
                    wait_fut = existing
            if wait_fut is None:
                own_fut = Future()
                if not force or key not in self._inflight:
                    self._inflight[key] = own_fut

        if wait_fut is not None:
            return copy.deepcopy(wait_fut.result()), True

        assert own_fut is not None
        try:
            data = fetch_fn()
            anc: set[str] = {str(owner_cid)}
            if ancestors_fn is not None:
                for a in ancestors_fn(data):
                    s = str(a or "").strip()
                    if s:
                        anc.add(s)
            with self._lock:
                # 若在拉取期间发生了写失效（_gen 递增），不把可能过期的读结果回填进缓存
                if self._gen == start_gen:
                    exp_at = float("inf") if float(ttl) <= 0.0 else (time.monotonic() + float(ttl))
                    self._store[key] = (exp_at, copy.deepcopy(data), str(owner_cid), frozenset(anc))
                    self._store.move_to_end(key)
                    while len(self._store) > self.max_entries:
                        # 优先淘汰非永久缓存，避免普通浏览挤掉用户标记为永久(0)的目录
                        ev_k = next((k for k, v in self._store.items() if v[0] != float("inf")), None)
                        if ev_k is not None:
                            self._store.pop(ev_k, None)
                        elif len(self._store) > self.max_entries * 2:
                            self._store.popitem(last=False)
                        else:
                            break
                if self._inflight.get(key) is own_fut:
                    self._inflight.pop(key, None)
            own_fut.set_result(data)
            return copy.deepcopy(data), False
        except BaseException as exc:
            with self._lock:
                if self._inflight.get(key) is own_fut:
                    self._inflight.pop(key, None)
            own_fut.set_exception(exc)
            raise

    def get_remaining_ttl(self, key: tuple[Any, ...]) -> Optional[float]:
        """返回 key 剩余有效秒数（永久缓存返回 0.0，不存在或已过期返回 None）。"""
        now = time.monotonic()
        with self._lock:
            hit = self._store.get(key)
            if hit is None:
                return None
            exp = hit[0]
            if exp == float("inf"):
                return 0.0
            rem = exp - now
            return rem if rem > 0.0 else None

    def invalidate_cids(self, cids: Iterable[str]) -> int:
        """淘汰自身或祖先链命中 cids 的所有列表缓存，并递增 generation 阻止在途旧读回填。"""
        targets = {str(c or "").strip() for c in cids if str(c or "").strip()}
        if not targets:
            return 0
        removed = 0
        with self._lock:
            self._gen += 1
            for k in list(self._store.keys()):
                _, _, owner_cid, anc = self._store[k]
                if k[0] in ("s", "f") or owner_cid in targets or bool(anc & targets):
                    self._store.pop(k, None)
                    removed += 1
        return removed

    def invalidate_volatile(self) -> int:
        """仅淘汰非永久（ttl > 0）的分页缓存，保留用户显式设为永久（ttl=0）的归档目录直至手动刷新。"""
        removed = 0
        with self._lock:
            self._gen += 1
            for k in list(self._store.keys()):
                if self._store[k][0] != float("inf"):
                    self._store.pop(k, None)
                    removed += 1
        return removed

    def clear(self) -> None:
        with self._lock:
            self._gen += 1
            self._store.clear()


class ItemRegistry:
    """服务端可信条目与目录祖先链 LRU（写操作元数据唯一可信源）。"""

    def __init__(self, *, max_items: int = 20000, max_paths: int = 2000):
        self.max_items = max(1000, int(max_items))
        self.max_paths = max(200, int(max_paths))
        self._lock = threading.Lock()
        self._items: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._paths: OrderedDict[str, list[dict[str, str]]] = OrderedDict()

    def remember_dir_path(self, cid: str, path_nodes: Sequence[Mapping[str, str]]) -> None:
        cid_s = str(cid or "0").strip() or "0"
        clean = [
            {"cid": str(n.get("cid") or ""), "name": str(n.get("name") or "")}
            for n in path_nodes
            if n.get("cid")
        ]
        with self._lock:
            self._paths[cid_s] = clean
            self._paths.move_to_end(cid_s)
            while len(self._paths) > self.max_paths:
                self._paths.popitem(last=False)

    def get_dir_path(self, cid: str) -> Optional[list[dict[str, str]]]:
        cid_s = str(cid or "0").strip() or "0"
        if cid_s == "0":
            return []
        with self._lock:
            hit = self._paths.get(cid_s)
            if hit is None:
                return None
            self._paths.move_to_end(cid_s)
            return [dict(n) for n in hit]

    def remember_items(
        self,
        items: Sequence[Mapping[str, Any]],
        *,
        fallback_pid: str = "",
        parent_path_nodes: Optional[Sequence[Mapping[str, str]]] = None,
    ) -> None:
        base_nodes = (
            [{"cid": str(n.get("cid") or ""), "name": str(n.get("name") or "")} for n in parent_path_nodes if n.get("cid")]
            if parent_path_nodes is not None
            else None
        )
        base_path_str = ("/" + "/".join(n["name"] for n in base_nodes)) if base_nodes else ""
        with self._lock:
            for it in items:
                fid = str(it.get("id") or "").strip()
                if not fid:
                    continue
                pid = str(it.get("parent_id") or fallback_pid or "0").strip() or "0"
                name = str(it.get("name") or "")
                is_dir = bool(it.get("is_dir"))
                rec = {
                    "id": fid,
                    "parent_id": pid,
                    "name": name,
                    "is_dir": is_dir,
                    "size": int(it.get("size") or 0),
                    "sha1": str(it.get("sha1") or "").strip().upper(),
                    "pickcode": str(it.get("pickcode") or "").strip(),
                    "mtime": int(it.get("mtime") or 0),
                    "path_str": (base_path_str.rstrip("/") + "/" + name) if base_nodes is not None else "",
                }
                self._items[fid] = rec
                self._items.move_to_end(fid)
                if is_dir and base_nodes is not None:
                    self._paths[fid] = [*base_nodes, {"cid": fid, "name": name}]
                    self._paths.move_to_end(fid)
            while len(self._items) > self.max_items:
                self._items.popitem(last=False)
            while len(self._paths) > self.max_paths:
                self._paths.popitem(last=False)

    def get(self, fid: str) -> Optional[dict[str, Any]]:
        key = str(fid or "").strip()
        if not key:
            return None
        with self._lock:
            hit = self._items.get(key)
            if hit is None:
                return None
            self._items.move_to_end(key)
            return dict(hit)

    def get_many(self, fids: Sequence[str]) -> tuple[list[dict[str, Any]], list[str]]:
        found: list[dict[str, Any]] = []
        missing: list[str] = []
        with self._lock:
            for raw in fids:
                k = str(raw or "").strip()
                hit = self._items.get(k)
                if hit is None:
                    missing.append(k)
                else:
                    self._items.move_to_end(k)
                    found.append(dict(hit))
        return found, missing

    def update_renamed(self, fid: str, new_name: str) -> None:
        key = str(fid or "").strip()
        with self._lock:
            hit = self._items.get(key)
            if hit is not None:
                hit["name"] = new_name
                if hit.get("path_str") and "/" in hit["path_str"]:
                    hit["path_str"] = hit["path_str"].rsplit("/", 1)[0] + "/" + new_name
            # 淘汰含该目录的缓存祖先路径
            for pk in [k for k, nodes in self._paths.items() if any(n.get("cid") == key for n in nodes)]:
                self._paths.pop(pk, None)

    def update_moved(self, fids: Sequence[str], dst_cid: str) -> None:
        moved = {str(x).strip() for x in fids if x}
        with self._lock:
            for fid in moved:
                hit = self._items.get(fid)
                if hit is not None:
                    hit["parent_id"] = str(dst_cid)
                    hit["path_str"] = ""
            for pk in [k for k, nodes in self._paths.items() if any(n.get("cid") in moved for n in nodes)]:
                self._paths.pop(pk, None)

    def remove(self, fids: Sequence[str]) -> None:
        dead = {str(x).strip() for x in fids if x}
        with self._lock:
            for fid in dead:
                self._items.pop(fid, None)
            for pk in [k for k, nodes in self._paths.items() if k in dead or any(n.get("cid") in dead for n in nodes)]:
                self._paths.pop(pk, None)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._paths.clear()


__all__ = ["PageCache", "ItemRegistry"]
