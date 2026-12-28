# -*- coding: utf-8 -*-
"""
挂载存储（Local / SMB / SFTP）后台有界文件筛选扫描器（filter_scan.py）：
  - 独立 2 线程执行器，与 Web 请求线程完全隔离，HTTP 最多等待 1.2s，超时立即返回 scanning=true 供前端每秒轮询；
  - 按 (mount_id, root_rel) 单飞；两个扫描槽全忙且非当前目录时立即返回 429，不排长队；
  - 15s 无轮询心跳则在下一个目录边界自动中止，释放扫描槽；
  - 严格限制扫描边界（local: 8s / 50,000 条 / 5,000 目录 / 深度 32；SMB/SFTP: 20s / 20,000 条 / 200 目录 / 深度 16），
    跳过符号链接目录防环与 .hub115.part 临时文件，单子目录失败继续扫描并标 partial；
  - 快照存全量文件条目（TTL 60s / LRU 2），绑定 StorageBrowseService 的 _ls_gen，任何写操作立即失效，
    绝不写入 _ls_cache，切换分类/后缀 0 重扫。
"""

from __future__ import annotations

import posixpath
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Optional

from ..drive.filetypes import FileFilter
from .base import StorageDriver, StorageEntry, StorageError, build_crumbs, normalize_rel_path

_MAX_WORKERS = 2
_DEFAULT_WAIT_SEC = 1.2
_DEFAULT_POLL_ABANDON_SEC = 15.0
_DEFAULT_SNAPSHOT_TTL = 60.0
_DEFAULT_SNAPSHOT_LRU = 2

LOCAL_SCAN_LIMITS: dict[str, float | int] = {
    "max_time": 8.0,
    "max_entries": 50_000,
    "max_dirs": 5_000,
    "max_depth": 32,
}

REMOTE_SCAN_LIMITS: dict[str, float | int] = {
    "max_time": 20.0,
    "max_entries": 20_000,
    "max_dirs": 200,
    "max_depth": 16,
}


@dataclass(slots=True)
class _ScanSnapshot:
    mount_id: int
    root_rel: str
    ls_gen: int
    entries: list[StorageEntry]
    dirs_scanned: int
    entries_scanned: int
    partial: bool
    partial_reason: str
    created_at: float


@dataclass
class _ScanJob:
    mount_id: int
    root_rel: str
    ls_gen: int
    done: threading.Event = field(default_factory=threading.Event)
    last_poll: float = field(default_factory=time.monotonic)
    dirs_scanned: int = 0
    entries_scanned: int = 0
    snapshot: Optional[_ScanSnapshot] = None
    error: Optional[Exception] = None
    abandoned: bool = False


def _rel_nodes_for(root_rel: str, item_rel: str) -> list[dict[str, str]]:
    """计算 item 相对 root_rel 的子目录节点链 [{cid, name}, ...]。"""
    parent_rel = posixpath.dirname(item_rel) if "/" in item_rel else ""
    if not parent_rel or parent_rel == root_rel:
        return []
    if root_rel:
        prefix = root_rel + "/"
        if not parent_rel.startswith(prefix):
            return []
        sub = parent_rel[len(prefix) :]
        acc = root_rel
    else:
        sub = parent_rel
        acc = ""
    nodes: list[dict[str, str]] = []
    for seg in sub.split("/"):
        if not seg:
            continue
        acc = f"{acc}/{seg}" if acc else seg
        nodes.append({"cid": acc, "name": seg})
    return nodes


class MountFilterScanner:
    """挂载存储有界后台递归扫描器与全量文件快照 LRU。"""

    def __init__(
        self,
        *,
        max_workers: int = _MAX_WORKERS,
        wait_sec: float = _DEFAULT_WAIT_SEC,
        poll_abandon_sec: float = _DEFAULT_POLL_ABANDON_SEC,
        snapshot_ttl: float = _DEFAULT_SNAPSHOT_TTL,
        snapshot_lru: int = _DEFAULT_SNAPSHOT_LRU,
        local_limits: Optional[dict[str, float | int]] = None,
        remote_limits: Optional[dict[str, float | int]] = None,
    ):
        self._max_workers = max(1, int(max_workers))
        self._wait_sec = max(0.05, float(wait_sec))
        self._poll_abandon_sec = max(0.5, float(poll_abandon_sec))
        self._snapshot_ttl = max(1.0, float(snapshot_ttl))
        self._snapshot_lru = max(1, int(snapshot_lru))
        self._local_limits = dict(LOCAL_SCAN_LIMITS)
        if local_limits:
            self._local_limits.update(local_limits)
        self._remote_limits = dict(REMOTE_SCAN_LIMITS)
        if remote_limits:
            self._remote_limits.update(remote_limits)

        self._lock = threading.Lock()
        self._snapshots: OrderedDict[tuple[int, str], _ScanSnapshot] = OrderedDict()
        self._inflight: dict[tuple[int, str], _ScanJob] = {}
        self._active_workers = 0
        self._closed = False
        self._pool = ThreadPoolExecutor(
            max_workers=self._max_workers,
            thread_name_prefix="hub115-mscan",
        )

    def close(self) -> None:
        with self._lock:
            self._closed = True
            for job in self._inflight.values():
                job.abandoned = True
            self._snapshots.clear()
        self._pool.shutdown(wait=False, cancel_futures=True)

    def invalidate_mount(self, mount_id: int) -> None:
        mid = int(mount_id)
        with self._lock:
            for k in [k for k in self._snapshots if k[0] == mid]:
                self._snapshots.pop(k, None)
            for k, job in list(self._inflight.items()):
                if k[0] == mid:
                    job.abandoned = True

    def _limits_for(self, kind: str) -> dict[str, float | int]:
        return self._local_limits if str(kind or "").lower() == "local" else self._remote_limits

    def _get_valid_snapshot_locked(self, key: tuple[int, str], cur_gen: int, now: float) -> Optional[_ScanSnapshot]:
        snap = self._snapshots.get(key)
        if snap is None:
            return None
        if snap.ls_gen != cur_gen or (now - snap.created_at) > self._snapshot_ttl:
            self._snapshots.pop(key, None)
            return None
        self._snapshots.move_to_end(key)
        return snap

    def _run_scan(
        self,
        job: _ScanJob,
        drv: StorageDriver,
        get_gen: Callable[[int], int],
    ) -> None:
        key = (job.mount_id, job.root_rel)
        limits = self._limits_for(drv.kind)
        max_time = float(limits["max_time"])
        max_entries = int(limits["max_entries"])
        max_dirs = int(limits["max_dirs"])
        max_depth = int(limits["max_depth"])

        t0 = time.monotonic()
        files: list[StorageEntry] = []
        queue: deque[tuple[str, int]] = deque([(job.root_rel, 0)])
        visited_dirs: set[str] = {job.root_rel}
        dirs_scanned = 0
        entries_scanned = 0
        partial = False
        partial_reason = ""
        aborted = False

        try:
            while queue:
                now = time.monotonic()
                if self._closed or job.abandoned or get_gen(job.mount_id) != job.ls_gen:
                    aborted = True
                    break
                if (now - job.last_poll) > self._poll_abandon_sec:
                    job.abandoned = True
                    aborted = True
                    break
                if (now - t0) >= max_time:
                    partial = True
                    partial_reason = partial_reason or "已达扫描时间上限"
                    break
                if dirs_scanned >= max_dirs:
                    partial = True
                    partial_reason = partial_reason or "已达扫描目录上限"
                    break
                if entries_scanned >= max_entries:
                    partial = True
                    partial_reason = partial_reason or "已达扫描条目上限"
                    break

                cur_rel, depth = queue.popleft()
                try:
                    children = drv.list_dir(cur_rel)
                except Exception as exc:
                    if dirs_scanned == 0 and cur_rel == job.root_rel:
                        raise
                    partial = True
                    partial_reason = partial_reason or f"部分子目录读取失败 ({type(exc).__name__})"
                    continue

                dirs_scanned += 1
                job.dirs_scanned = dirs_scanned
                for ent in children:
                    nm = str(ent.name or "")
                    if not nm or nm.endswith(".hub115.part"):
                        continue
                    entries_scanned += 1
                    job.entries_scanned = entries_scanned
                    if ent.is_dir:
                        if ent.is_link:
                            continue  # 跳过符号链接目录，防止环路与越界
                        if depth >= max_depth:
                            partial = True
                            partial_reason = partial_reason or "已达目录深度上限"
                        else:
                            sub_rel = normalize_rel_path(ent.rel_path)
                            if sub_rel and sub_rel not in visited_dirs:
                                visited_dirs.add(sub_rel)
                                queue.append((sub_rel, depth + 1))
                    else:
                        files.append(ent)
                    if entries_scanned >= max_entries:
                        partial = True
                        partial_reason = partial_reason or "已达扫描条目上限"
                        break

            if not aborted and not self._closed and get_gen(job.mount_id) == job.ls_gen:
                snap = _ScanSnapshot(
                    mount_id=job.mount_id,
                    root_rel=job.root_rel,
                    ls_gen=job.ls_gen,
                    entries=files,
                    dirs_scanned=dirs_scanned,
                    entries_scanned=entries_scanned,
                    partial=partial,
                    partial_reason=partial_reason,
                    created_at=time.monotonic(),
                )
                job.snapshot = snap
                with self._lock:
                    if get_gen(job.mount_id) == job.ls_gen and not self._closed:
                        self._snapshots[key] = snap
                        self._snapshots.move_to_end(key)
                        while len(self._snapshots) > self._snapshot_lru:
                            self._snapshots.popitem(last=False)
        except Exception as exc:
            job.error = exc
        finally:
            with self._lock:
                if self._inflight.get(key) is job:
                    self._inflight.pop(key, None)
                self._active_workers = max(0, self._active_workers - 1)
            job.done.set()

    def list_filtered(
        self,
        *,
        mount_id: int,
        mount_kind: str,
        mount_name: str,
        drv: StorageDriver,
        root_rel: str,
        spec: FileFilter,
        get_gen: Callable[[int], int],
        offset: int = 0,
        limit: int = 100,
        order: str = "file_name",
        asc: bool = True,
        q: str = "",
        refresh: bool = False,
        local_only: bool = False,
    ) -> dict[str, Any]:
        mid = int(mount_id)
        rel = normalize_rel_path(root_rel)
        key = (mid, rel)
        off = max(0, int(offset or 0))
        lim = max(1, min(int(limit or 100), 2000))
        cur_gen = int(get_gen(mid))
        now = time.monotonic()

        snap: Optional[_ScanSnapshot] = None
        job: Optional[_ScanJob] = None

        with self._lock:
            if not refresh:
                snap = self._get_valid_snapshot_locked(key, cur_gen, now)
            else:
                self._snapshots.pop(key, None)

            if snap is None:
                if local_only:
                    raise StorageError(
                        "挂载存储本地筛选缓存未命中，请先触发扫描",
                        status=409,
                        extra={"local_miss": True},
                    )
                existing = self._inflight.get(key)
                if existing is not None and not existing.abandoned and existing.ls_gen == cur_gen:
                    existing.last_poll = now
                    job = existing
                else:
                    if self._closed:
                        raise StorageError("扫描服务正在关闭", status=503)
                    if self._active_workers >= self._max_workers:
                        raise StorageError(
                            "后台扫描槽已满（同时最多 2 个挂载筛选任务），请稍候再试",
                            status=429,
                        )
                    job = _ScanJob(mount_id=mid, root_rel=rel, ls_gen=cur_gen, last_poll=now)
                    self._inflight[key] = job
                    self._active_workers += 1
                    try:
                        self._pool.submit(self._run_scan, job, drv, get_gen)
                    except Exception as exc:
                        self._inflight.pop(key, None)
                        self._active_workers = max(0, self._active_workers - 1)
                        raise StorageError(f"无法启动后台筛选扫描: {exc}", status=503) from exc

        if snap is None and job is not None:
            job.done.wait(timeout=self._wait_sec)
            job.last_poll = time.monotonic()
            if not job.done.is_set():
                return {
                    "mount_id": mid,
                    "mount_kind": mount_kind,
                    "mount_name": mount_name,
                    "read_only": drv.read_only,
                    "backend": drv.backend,
                    "path": rel,
                    "crumbs": build_crumbs(rel, mount_name),
                    "filter": spec.to_dict(),
                    "recursive": True,
                    "filter_source": "scan",
                    "count": 0,
                    "offset": off,
                    "limit": lim,
                    "next_offset": off,
                    "has_more": True,
                    "partial": False,
                    "partial_reason": "",
                    "scanning": True,
                    "scan": {"dirs": job.dirs_scanned, "entries": job.entries_scanned},
                    "items": [],
                }
            if job.error is not None:
                if isinstance(job.error, StorageError):
                    raise job.error
                raise StorageError(f"筛选扫描失败: {job.error}", status=502) from job.error
            snap = job.snapshot
            if snap is None:
                # 扫描期间因写操作失效或超时放弃，再检查一次是否有新快照
                with self._lock:
                    snap = self._get_valid_snapshot_locked(key, int(get_gen(mid)), time.monotonic())
                if snap is None:
                    return {
                        "mount_id": mid,
                        "mount_kind": mount_kind,
                        "mount_name": mount_name,
                        "read_only": drv.read_only,
                        "backend": drv.backend,
                        "path": rel,
                        "crumbs": build_crumbs(rel, mount_name),
                        "filter": spec.to_dict(),
                        "recursive": True,
                        "filter_source": "scan",
                        "count": 0,
                        "offset": off,
                        "limit": lim,
                        "next_offset": 0,
                        "has_more": False,
                        "partial": True,
                        "partial_reason": "扫描期间目录发生变更，请重试",
                        "scanning": False,
                        "scan": {"dirs": job.dirs_scanned, "entries": job.entries_scanned},
                        "items": [],
                    }

        assert snap is not None
        kw = str(q or "").strip().casefold()
        matched = [
            e
            for e in snap.entries
            if spec.matches(e.name, is_dir=False) and (not kw or kw in e.name.casefold())
        ]

        def _sort_key(e: StorageEntry) -> Any:
            nm = e.name.casefold()
            if order == "file_size":
                return (e.size, nm)
            if order == "user_utime":
                return (e.mtime, nm)
            if order == "file_type":
                return (e.ext, nm)
            return nm

        matched.sort(key=_sort_key, reverse=not asc)
        total = len(matched)
        page_entries = matched[off : off + lim]
        items: list[dict[str, Any]] = []
        for e in page_entries:
            d = e.to_item_dict()
            d["rel_nodes"] = _rel_nodes_for(rel, e.rel_path)
            items.append(d)
        next_off = off + len(items)
        return {
            "mount_id": mid,
            "mount_kind": mount_kind,
            "mount_name": mount_name,
            "read_only": drv.read_only,
            "backend": drv.backend,
            "path": rel,
            "crumbs": build_crumbs(rel, mount_name),
            "filter": spec.to_dict(),
            "recursive": True,
            "filter_source": "scan",
            "count": total,
            "offset": off,
            "limit": lim,
            "next_offset": next_off,
            "has_more": next_off < total,
            "partial": snap.partial,
            "partial_reason": snap.partial_reason,
            "scanning": False,
            "scan": {"dirs": snap.dirs_scanned, "entries": snap.entries_scanned},
            "items": items,
        }


__all__ = ["LOCAL_SCAN_LIMITS", "REMOTE_SCAN_LIMITS", "MountFilterScanner"]
