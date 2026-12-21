# -*- coding: utf-8 -*-
"""
统一本地 / SMB / SFTP 存储浏览、读写、上传与下载令牌服务（StorageBrowseService）。
"""

from __future__ import annotations

import os
import posixpath
import secrets
import threading
import time
from collections.abc import Callable
from typing import Any, Optional

from ..backup.endpoints import LocalBrowseService
from .base import (
    StorageDriver,
    StorageError,
    build_crumbs,
    detect_storage_capabilities,
    join_rel_path,
    normalize_rel_path,
)
from .local_driver import LocalStorageDriver
from .registry import MountRuntimeConfig, StorageMountRegistry
from .sftp_driver import SftpStorageDriver
from .smb_driver import SmbStorageDriver

LogFn = Callable[[str], None]
_DL_TOKEN_TTL = 1800.0
_LIST_CACHE_TTL = 20.0
_LIST_CACHE_MAX = 256


class StorageBrowseService:
    """挂载存储驱动连接池 + 目录浏览/写操作/流式上传/一次性下载令牌。"""

    def __init__(
        self,
        registry: StorageMountRegistry,
        local_fs: LocalBrowseService,
        *,
        logger: Optional[LogFn] = None,
        known_hosts_dir: str = "",
    ):
        self._reg = registry
        self._local_fs = local_fs
        self._logger = logger
        self._known_hosts_dir = str(known_hosts_dir or "")
        self._lock = threading.Lock()
        self._drivers: dict[int, StorageDriver] = {}
        self._dl_tokens: dict[str, tuple[int, str, str, int, float]] = {}
        # 目录列表短时缓存：翻页/排序/展开不再每次全量远程列举；任何写操作立即按挂载失效
        self._ls_cache: dict[tuple[int, str], tuple[float, list[Any]]] = {}

    def capabilities(self) -> dict[str, Any]:
        return detect_storage_capabilities()

    def known_hosts_path(self, mount_id: int) -> str:
        if not self._known_hosts_dir or int(mount_id) <= 0:
            return ""
        return os.path.join(self._known_hosts_dir, f"mount_{int(mount_id)}")

    def reset_known_hosts(self, mount_id: int) -> None:
        p = self.known_hosts_path(mount_id)
        if p:
            try:
                os.remove(p)
            except OSError:
                pass

    def build_driver_from_runtime(self, rt: MountRuntimeConfig) -> StorageDriver:
        if rt.kind == "local":
            return LocalStorageDriver(rt, self._local_fs)
        if rt.kind == "smb":
            return SmbStorageDriver(rt)
        if rt.kind == "sftp":
            mid = int(rt.id or 0)
            return SftpStorageDriver(
                rt,
                known_hosts_path=self.known_hosts_path(mid),
                host_key_saver=(lambda entry, _mid=mid: self._reg.save_host_key(_mid, entry)) if mid > 0 else None,
            )
        raise StorageError(f"不支持的存储类型: {rt.kind!r}", status=400)

    def get_driver(self, mount_id: int) -> StorageDriver:
        mid = int(mount_id)
        with self._lock:
            drv = self._drivers.get(mid)
            if drv is not None:
                return drv
        rt = self._reg.get_mount_runtime(mid)
        if not rt.enabled:
            raise StorageError(f"存储「{rt.name}」已停用", status=403)
        drv = self.build_driver_from_runtime(rt)
        with self._lock:
            old = self._drivers.get(mid)
            if old is not None:
                drv.close()
                return old
            self._drivers[mid] = drv
        return drv

    def invalidate_mount(self, mount_id: int) -> None:
        mid = int(mount_id)
        with self._lock:
            drv = self._drivers.pop(mid, None)
        self.invalidate_listing(mid)
        if drv is not None:
            try:
                drv.close()
            except Exception:
                pass

    def invalidate_listing(self, mount_id: int) -> None:
        mid = int(mount_id)
        with self._lock:
            for k in [k for k in self._ls_cache if k[0] == mid]:
                self._ls_cache.pop(k, None)

    def _cached_entries(self, mount_id: int, drv: StorageDriver, rel: str, *, refresh: bool) -> list[Any]:
        key = (int(mount_id), rel)
        now = time.monotonic()
        if not refresh:
            with self._lock:
                hit = self._ls_cache.get(key)
            if hit is not None and (now - hit[0]) < _LIST_CACHE_TTL:
                return hit[1]
        entries = drv.list_dir(rel)
        with self._lock:
            self._ls_cache[key] = (now, entries)
            if len(self._ls_cache) > _LIST_CACHE_MAX:
                for k in sorted(self._ls_cache, key=lambda kk: self._ls_cache[kk][0])[: len(self._ls_cache) - _LIST_CACHE_MAX]:
                    self._ls_cache.pop(k, None)
        return entries

    def close(self) -> None:
        with self._lock:
            drvs = list(self._drivers.values())
            self._drivers.clear()
            self._ls_cache.clear()
        for d in drvs:
            try:
                d.close()
            except Exception:
                pass

    def test_mount(self, payload: dict[str, Any]) -> dict[str, Any]:
        mid = int(payload.get("id") or 0)
        existing = self._reg.get_mount_runtime(mid) if mid > 0 else None
        rt = self._reg.build_ephemeral_runtime(payload, existing=existing)
        drv = self.build_driver_from_runtime(rt)
        try:
            res = drv.test()
            if mid > 0:
                if res.get("ok"):
                    self._reg.update_status(mid, status="ok", last_error="", quota=res.get("quota") or {})
                else:
                    self._reg.update_status(mid, status="error", last_error=str(res.get("error") or ""))
            return res
        finally:
            try:
                drv.close()
            except Exception:
                pass

    def list_dir(
        self,
        mount_id: int,
        rel_path: str = "",
        *,
        offset: int = 0,
        limit: int = 100,
        order: str = "file_name",
        asc: bool = True,
        dirs_only: bool = False,
        q: str = "",
        refresh: bool = False,
    ) -> dict[str, Any]:
        rt = self._reg.get_mount_runtime(mount_id)
        drv = self.get_driver(mount_id)
        rel = normalize_rel_path(rel_path)
        entries = list(self._cached_entries(mount_id, drv, rel, refresh=refresh))
        if dirs_only:
            entries = [e for e in entries if e.is_dir]
        kw = str(q or "").strip().casefold()
        if kw:
            entries = [e for e in entries if kw in e.name.casefold()]

        def _sort_key(e: Any) -> Any:
            nm = e.name.casefold()
            if order == "file_size":
                return (e.size, nm)
            if order == "user_utime":
                return (e.mtime, nm)
            if order == "file_type":
                return ("" if e.is_dir else e.ext, nm)
            return nm

        dirs = [e for e in entries if e.is_dir]
        files = [e for e in entries if not e.is_dir]
        dirs.sort(key=_sort_key, reverse=not asc)
        files.sort(key=_sort_key, reverse=not asc)
        merged = dirs + files
        total = len(merged)
        off = max(0, int(offset or 0))
        lim = max(1, min(int(limit or 100), 500))
        items = [e.to_item_dict() for e in merged[off : off + lim]]
        return {
            "mount_id": rt.id,
            "mount_kind": rt.kind,
            "mount_name": rt.name,
            "read_only": drv.read_only,
            "backend": drv.backend,
            "path": rel,
            "crumbs": build_crumbs(rel, rt.name),
            "count": total,
            "offset": off,
            "limit": lim,
            "items": items,
        }

    def stat(self, mount_id: int, rel_path: str) -> dict[str, Any]:
        rt = self._reg.get_mount_runtime(mount_id)
        drv = self.get_driver(mount_id)
        rel = normalize_rel_path(rel_path)
        ent = drv.stat(rel)
        item = ent.to_item_dict()
        parent_rel = posixpath.dirname(rel) if "/" in rel else ""
        item["crumbs"] = build_crumbs(parent_rel if rel else "", rt.name)
        item["mount_id"] = rt.id
        item["mount_kind"] = rt.kind
        item["mount_name"] = rt.name
        item["read_only"] = drv.read_only
        item["root_path"] = rt.root_path
        item["full_path"] = f"/{rel}" if rel else "/"
        if ent.is_dir:
            if hasattr(drv, "dir_stats"):
                try:
                    ds = drv.dir_stats(rel)
                    if ds:
                        item.update(ds)
                except Exception:
                    pass
            du = drv.disk_usage(rel)
            if du:
                item["quota"] = du
        return item

    def mkdir(self, mount_id: int, parent_rel: str, name: str) -> dict[str, Any]:
        drv = self.get_driver(mount_id)
        target_rel = join_rel_path(parent_rel, name)
        exists = False
        try:
            drv.stat(target_rel)
            exists = True
        except StorageError as exc:
            if exc.status != 404:
                raise
        if exists:
            raise StorageError(f"已存在同名文件或文件夹: {posixpath.basename(target_rel)}", status=409)
        drv.mkdir(target_rel)
        self.invalidate_listing(mount_id)
        return {"ok": True, "path": target_rel}

    def rename(self, mount_id: int, rel_path: str, new_name: str) -> dict[str, Any]:
        drv = self.get_driver(mount_id)
        try:
            new_rel = drv.rename(rel_path, new_name)
        finally:
            self.invalidate_listing(mount_id)
        return {"ok": True, "path": new_rel}

    def move(self, mount_id: int, rel_paths: list[str], dst_dir_rel: str) -> dict[str, Any]:
        drv = self.get_driver(mount_id)
        done: list[str] = []
        failed: list[dict[str, str]] = []
        for p in rel_paths:
            try:
                done.append(drv.move(p, dst_dir_rel))
            except Exception as exc:
                failed.append({"path": str(p), "error": str(exc)})
        self.invalidate_listing(mount_id)
        return {"ok": not failed, "done": done, "failed": failed}

    def delete(self, mount_id: int, rel_paths: list[str]) -> dict[str, Any]:
        drv = self.get_driver(mount_id)
        done: list[str] = []
        failed: list[dict[str, str]] = []
        for p in rel_paths:
            try:
                drv.delete(p)
                done.append(str(p))
            except Exception as exc:
                failed.append({"path": str(p), "error": str(exc)})
        self.invalidate_listing(mount_id)
        return {"ok": not failed, "done": done, "failed": failed}

    def make_download_link(self, mount_id: int, rel_path: str) -> dict[str, Any]:
        drv = self.get_driver(mount_id)
        rel = normalize_rel_path(rel_path)
        ent = drv.stat(rel)
        if ent.is_dir:
            raise StorageError("暂不支持直接打包下载整个文件夹", status=400)
        tok = secrets.token_urlsafe(24)
        exp = time.monotonic() + _DL_TOKEN_TTL
        with self._lock:
            now = time.monotonic()
            for k in [k for k, v in self._dl_tokens.items() if now >= v[4]]:
                self._dl_tokens.pop(k, None)
            self._dl_tokens[tok] = (int(mount_id), rel, ent.name, int(ent.size), exp)
        return {
            "url": f"/api/mounts/{int(mount_id)}/dl/{tok}",
            "name": ent.name,
            "size": int(ent.size),
        }

    def consume_download_token(self, mount_id: int, token: str) -> Optional[tuple[int, str, str, int]]:
        with self._lock:
            hit = self._dl_tokens.get(str(token))
            if hit is None or hit[0] != int(mount_id) or time.monotonic() >= hit[4]:
                return None
            return hit[0], hit[1], hit[2], hit[3]

    def resolve_unique_name(self, mount_id: int, parent_rel: str, name: str, conflict: str) -> tuple[str, bool]:
        """根据冲突策略返回 (final_name, skip_flag)。"""
        drv = self.get_driver(mount_id)
        rel_p = normalize_rel_path(parent_rel)
        existing = {e.name.casefold() for e in drv.list_dir(rel_p)}
        if name.casefold() not in existing:
            return name, False
        if conflict == "skip":
            return name, True
        if conflict == "replace":
            return name, False
        stem, ext = os.path.splitext(name)
        for i in range(1, 1000):
            cand = f"{stem} ({i}){ext}"
            if cand.casefold() not in existing:
                return cand, False
        return f"{stem}_{int(time.time())}{ext}", False
