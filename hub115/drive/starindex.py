# -*- coding: utf-8 -*-
"""
115 账号级星标文件索引（StarIndex）：
  - 与目录树快照（subtree.py）和 SQLite Schema（v10）完全解耦，每个 115 账号（主号 / 副号）独立维护；
  - 持久化至 data/dir_cache/_star_index_{provider}.json（原子写入 + O_BINARY + 0600）；
  - 三态星标叠加（1=已星标 / 0=未星标 / None=索引尚未就绪且条目无星标字段），优先级：近期本地写入 > 实时网络响应 > 索引；
  - 仅在真实网络响应处吸收星标状态，绝不让旧缓存重放覆盖新写入；单飞刷新期间并发写入自动记入增量并合并，绝不丢状态；
  - 本地 0-API 完成排序（星标时间 / 名称 / 大小 / 修改时间 / 类型）、分类与后缀筛选及名称搜索。
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Optional

from api115 import extract_file_ext

from ..core.config import HubConfig
from .filetypes import FileFilter
from .sorting import natural_name_sort_key

STAR_INDEX_VERSION = 1
FRESH_TTL_SEC = 120.0           # 星标视图 120s 内 0 API 复用
BG_REFRESH_TTL_SEC = 6 * 3600.0 # 普通浏览后台低优先级 6h 补拉一次
RECENT_WRITE_TTL_SEC = 60.0     # 本地写入 60s 内优先于并发旧响应
MAX_STAR_PAGES = 20             # 最多拉取 20 页（23,000 条）
PAGE_SIZE = 1150

_SAFE_PROV_RE = re.compile(r"[^a-zA-Z0-9_-]+")


def star_index_path(db_path: Path, provider: str) -> Path:
    safe = _SAFE_PROV_RE.sub("_", str(provider or "115").strip()).strip("_") or "115"
    return Path(db_path).parent / "dir_cache" / f"_star_index_{safe}.json"


def _write_json_atomic(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
    fd = os.open(str(tmp), flags, 0o600)
    try:
        os.write(fd, raw)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def _compact_star_entry(raw: Mapping[str, Any], *, rank: int = 0) -> dict[str, Any]:
    return {
        "id": str(raw.get("id") or ""),
        "parent_id": str(raw.get("parent_id") or "0") or "0",
        "name": str(raw.get("name") or ""),
        "is_dir": bool(raw.get("is_dir")),
        "size": int(raw.get("size") or 0),
        "sha1": str(raw.get("sha1") or ""),
        "pickcode": str(raw.get("pickcode") or ""),
        "mtime": int(raw.get("mtime") or 0),
        "star_time": int(raw.get("star_time") or 0),
        "rank": int(rank),
    }


class StarIndex:
    """单 115 账号（主号或指定副号）的星标文件集合内存与磁盘索引。"""

    def __init__(
        self,
        cfg_getter: Callable[[], HubConfig],
        provider: str = "115",
        *,
        logger: Optional[Callable[[str], None]] = None,
    ):
        self._cfg_getter = cfg_getter
        self._provider = str(provider or "115").strip() or "115"
        self._logger = logger

        self._lock = threading.RLock()
        self._refresh_lock = threading.Lock()
        self._loaded_path: Optional[Path] = None

        self._items: dict[str, dict[str, Any]] = {}
        self._complete: bool = False
        self._fetched_at: float = 0.0
        self._stale: bool = False
        self._dirty_refresh: bool = False
        self._star_rev: int = 1
        # fid -> (0|1, monotonic_ts)
        self._recent: dict[str, tuple[int, float]] = {}
        # 单飞刷新期间并发产生的本地写增量：fid -> ("set", entry_or_none) | ("del", None) | ("rename", name) | ("move", pid)
        self._refreshing: bool = False
        self._epoch: int = 0
        self._in_flight_deltas: list[tuple[str, str, Any]] = []
        self._save_timer: Optional[threading.Timer] = None
        self._bg_started_at: float = 0.0

    def _disk_path(self) -> Path:
        return star_index_path(self._cfg_getter().db_path, self._provider)

    def _ensure_loaded_locked(self) -> None:
        p = self._disk_path()
        if self._loaded_path == p:
            return
        self._loaded_path = p
        self._items.clear()
        self._complete = False
        self._fetched_at = 0.0
        self._stale = False
        self._dirty_refresh = False
        if not p.is_file():
            return
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(obj, Mapping) or int(obj.get("version") or 0) != STAR_INDEX_VERSION:
                return
            raw_items = obj.get("items")
            if isinstance(raw_items, Mapping):
                for fid, ent in raw_items.items():
                    if isinstance(ent, Mapping) and str(ent.get("id") or fid):
                        eid = str(ent.get("id") or fid)
                        self._items[eid] = _compact_star_entry({**ent, "id": eid}, rank=int(ent.get("rank") or 0))
            self._complete = bool(obj.get("complete", False))
            self._fetched_at = float(obj.get("fetched_at") or 0.0)
            self._star_rev = max(1, int(obj.get("star_rev") or 1))
        except Exception as exc:
            if self._logger:
                self._logger(f"[hub115-star] 读取星标索引损坏已忽略 ({p.name}): {exc}")
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass

    def _prune_recent_locked(self, now_m: Optional[float] = None) -> None:
        t = time.monotonic() if now_m is None else now_m
        expired = [k for k, (_, ts) in self._recent.items() if (t - ts) >= RECENT_WRITE_TTL_SEC]
        for k in expired:
            self._recent.pop(k, None)

    def _schedule_save_locked(self) -> None:
        if self._save_timer is not None:
            try:
                self._save_timer.cancel()
            except Exception:
                pass
        t = threading.Timer(0.6, self.save_now)
        t.daemon = True
        self._save_timer = t
        t.start()

    def save_now(self) -> None:
        with self._lock:
            self._ensure_loaded_locked()
            p = self._disk_path()
            self._save_timer = None
            snap = {
                "version": STAR_INDEX_VERSION,
                "provider": self._provider,
                "complete": self._complete,
                "fetched_at": self._fetched_at,
                "star_rev": self._star_rev,
                "items": {k: dict(v) for k, v in self._items.items()},
            }
        try:
            _write_json_atomic(p, snap)
        except Exception as exc:
            if self._logger:
                self._logger(f"[hub115-star] 落盘星标索引失败 ({p.name}): {exc}")

    def close(self) -> None:
        with self._lock:
            tm = self._save_timer
            self._save_timer = None
        if tm is not None:
            try:
                tm.cancel()
            except Exception:
                pass

    @property
    def star_rev(self) -> int:
        with self._lock:
            self._ensure_loaded_locked()
            return self._star_rev

    def status(self) -> dict[str, Any]:
        with self._lock:
            self._ensure_loaded_locked()
            return {
                "count": len(self._items),
                "complete": self._complete,
                "fetched_at": int(self._fetched_at),
                "stale": self._stale,
                "dirty": self._dirty_refresh,
                "star_rev": self._star_rev,
            }

    def needs_sync_refresh(self, *, force: bool = False) -> bool:
        with self._lock:
            self._ensure_loaded_locked()
            if force or self._dirty_refresh or self._fetched_at <= 0.0:
                return True
            return (time.time() - self._fetched_at) > FRESH_TTL_SEC

    def should_bg_warm(self) -> bool:
        with self._lock:
            self._ensure_loaded_locked()
            now_m = time.monotonic()
            if self._refreshing or (now_m - self._bg_started_at) < 30.0:
                return False
            if self._fetched_at <= 0.0 or (time.time() - self._fetched_at) > BG_REFRESH_TTL_SEC:
                self._bg_started_at = now_m
                return True
            return False

    def refresh(self, fetch_page_fn: Callable[[int, int], Mapping[str, Any]], *, force: bool = True) -> dict[str, Any]:
        """单飞全量拉取当前账号星标列表（上限 20 页），并发等待者共享结果不重复拉取，期间本地写入自动合并。"""
        t_enter = time.time()
        with self._refresh_lock:
            with self._lock:
                self._ensure_loaded_locked()
                # 若等待锁期间已有另一线程刚完成刷新且非强制覆盖，直接共享最新结果（真 singleflight）
                if not force and not self._stale and not self._dirty_refresh and self._fetched_at >= t_enter:
                    return self.status()
                self._refreshing = True
                self._in_flight_deltas.clear()
                epoch = self._epoch
            new_items: dict[str, dict[str, Any]] = {}
            complete = True
            rank_i = 0
            try:
                offset = 0
                for _page in range(MAX_STAR_PAGES):
                    pg = fetch_page_fn(offset, PAGE_SIZE)
                    batch = pg.get("items") or []
                    for raw in batch:
                        if not isinstance(raw, Mapping):
                            continue
                        fid = str(raw.get("id") or "")
                        if not fid or fid in new_items:
                            continue
                        new_items[fid] = _compact_star_entry(raw, rank=rank_i)
                        rank_i += 1
                    raw_cnt = int(pg.get("raw_count") if pg.get("raw_count") is not None else len(batch))
                    has_more = bool(pg.get("has_more"))
                    if not has_more or raw_cnt <= 0:
                        complete = True
                        break
                    offset += raw_cnt
                else:
                    complete = False
            except Exception:
                with self._lock:
                    if self._epoch == epoch:
                        self._refreshing = False
                        self._in_flight_deltas.clear()
                        self._stale = True
                raise

            with self._lock:
                if self._epoch != epoch:
                    self._refreshing = False
                    self._in_flight_deltas.clear()
                    return self.status()
                deltas = list(self._in_flight_deltas)
                self._in_flight_deltas.clear()
                self._refreshing = False
                min_rank = -1
                need_dirty = False
                for op, fid, arg in deltas:
                    if op == "set":
                        if isinstance(arg, Mapping) and arg.get("name"):
                            new_items[fid] = _compact_star_entry(arg, rank=min_rank)
                            min_rank -= 1
                        elif fid not in new_items:
                            need_dirty = True
                    elif op == "del":
                        new_items.pop(fid, None)
                    elif op == "rename":
                        if fid in new_items:
                            new_items[fid]["name"] = str(arg)
                    elif op == "move":
                        if fid in new_items:
                            new_items[fid]["parent_id"] = str(arg)
                    elif op == "dirty":
                        need_dirty = True
                self._items = new_items
                self._complete = complete
                self._fetched_at = time.time()
                self._stale = False
                self._dirty_refresh = need_dirty
                self._star_rev += 1
                self._schedule_save_locked()
                return self.status()

    def apply_local_write(
        self,
        fids: Sequence[str],
        *,
        star: bool,
        item_lookup: Optional[Callable[[str], Optional[Mapping[str, Any]]]] = None,
    ) -> int:
        """加星/取消星标成功后 O(k) 原地修补索引，返回最新 star_rev。"""
        now_m = time.monotonic()
        now_ts = int(time.time())
        val = 1 if star else 0
        with self._lock:
            self._ensure_loaded_locked()
            self._prune_recent_locked(now_m)
            min_rank = min((int(v.get("rank") or 0) for v in self._items.values()), default=0) - 1
            for raw_id in fids:
                fid = str(raw_id or "").strip()
                if not fid:
                    continue
                self._recent[fid] = (val, now_m)
                if star:
                    existing = self._items.get(fid)
                    info = item_lookup(fid) if item_lookup is not None else None
                    if info is not None and info.get("name"):
                        ent = _compact_star_entry(
                            {**info, "id": fid, "star_time": int(info.get("star_time") or now_ts)},
                            rank=min_rank,
                        )
                        min_rank -= 1
                        self._items[fid] = ent
                        if self._refreshing:
                            self._in_flight_deltas.append(("set", fid, ent))
                    elif existing is not None:
                        existing["star_time"] = existing.get("star_time") or now_ts
                        if self._refreshing:
                            self._in_flight_deltas.append(("set", fid, existing))
                    else:
                        # 缺元数据时标记待刷新，但 recent[fid]=1 确保普通目录立刻显示已星标
                        self._dirty_refresh = True
                        if self._refreshing:
                            self._in_flight_deltas.append(("set", fid, None))
                else:
                    self._items.pop(fid, None)
                    if self._refreshing:
                        self._in_flight_deltas.append(("del", fid, None))
            self._star_rev += 1
            self._schedule_save_locked()
            return self._star_rev

    def absorb_live_items(self, items: Sequence[Mapping[str, Any]]) -> None:
        """仅从实时网络响应吸收携带 is_star 的条目，缓存重放绝不调用此方法。"""
        now_m = time.monotonic()
        changed = False
        with self._lock:
            self._ensure_loaded_locked()
            self._prune_recent_locked(now_m)
            min_rank = min((int(v.get("rank") or 0) for v in self._items.values()), default=0) - 1
            for it in items:
                if not isinstance(it, Mapping) or "is_star" not in it or it.get("is_star") is None:
                    continue
                fid = str(it.get("id") or "").strip()
                if not fid or fid in self._recent:
                    continue
                st_v = 1 if int(it["is_star"]) else 0
                if st_v == 1:
                    prev = self._items.get(fid)
                    if prev is None:
                        self._items[fid] = _compact_star_entry(it, rank=min_rank)
                        min_rank -= 1
                        changed = True
                    else:
                        # 同步刷新最新名称/父目录/大小/mtime
                        for k in ("name", "parent_id", "size", "mtime", "pickcode", "sha1"):
                            nv = it.get(k)
                            if nv not in (None, "") and prev.get(k) != nv:
                                prev[k] = nv
                                changed = True
                        if int(it.get("star_time") or 0) > 0 and not prev.get("star_time"):
                            prev["star_time"] = int(it["star_time"])
                            changed = True
                else:
                    if fid in self._items:
                        self._items.pop(fid, None)
                        changed = True
            if changed:
                self._star_rev += 1
                self._schedule_save_locked()

    def overlay_items(self, items: Sequence[dict[str, Any]], *, from_live: bool = False) -> list[dict[str, Any]]:
        """
        为列表条目叠加三态 is_star（1 / 0 / None）：
          - 优先级：近期本地写入 > 实时网络响应（仅 from_live=True）> StarIndex；
          - 缓存命中（from_live=False）时绝不信任旧缓存条目里残留的 is_star，避免 60s 后旧 0 覆盖新星标。
        """
        now_m = time.monotonic()
        with self._lock:
            self._ensure_loaded_locked()
            self._prune_recent_locked(now_m)
            known_complete = self._complete and self._fetched_at > 0.0
            for it in items:
                fid = str(it.get("id") or "")
                rec = self._recent.get(fid)
                if rec is not None:
                    it["is_star"] = rec[0]
                elif from_live and "is_star" in it and it["is_star"] is not None:
                    it["is_star"] = 1 if int(it["is_star"]) else 0
                elif fid in self._items:
                    it["is_star"] = 1
                elif known_complete:
                    it["is_star"] = 0
                else:
                    it["is_star"] = None
                ent = self._items.get(fid)
                if ent is not None and int(ent.get("star_time") or 0) > 0 and not it.get("star_time"):
                    it["star_time"] = int(ent["star_time"])
        return list(items)

    def on_rename(self, fid: str, new_name: str) -> None:
        fid_s = str(fid or "").strip()
        if not fid_s:
            return
        with self._lock:
            self._ensure_loaded_locked()
            if self._refreshing:
                self._in_flight_deltas.append(("rename", fid_s, new_name))
            if fid_s in self._items:
                self._items[fid_s]["name"] = str(new_name)
                self._star_rev += 1
                self._schedule_save_locked()

    def on_move(self, fids: Sequence[str], dst_cid: str) -> None:
        dst_s = str(dst_cid or "0").strip() or "0"
        with self._lock:
            self._ensure_loaded_locked()
            changed = False
            for raw_id in fids:
                fid_s = str(raw_id or "").strip()
                if not fid_s:
                    continue
                if self._refreshing:
                    self._in_flight_deltas.append(("move", fid_s, dst_s))
                if fid_s in self._items:
                    self._items[fid_s]["parent_id"] = dst_s
                    changed = True
            if changed:
                self._star_rev += 1
                self._schedule_save_locked()

    def on_delete(self, fids: Sequence[str], *, had_dirs: bool = False) -> None:
        with self._lock:
            self._ensure_loaded_locked()
            changed = False
            for raw_id in fids:
                fid_s = str(raw_id or "").strip()
                if not fid_s:
                    continue
                if self._refreshing:
                    self._in_flight_deltas.append(("del", fid_s, None))
                if fid_s in self._items:
                    self._items.pop(fid_s, None)
                    changed = True
            if had_dirs:
                self._dirty_refresh = True
                if self._refreshing:
                    self._in_flight_deltas.append(("dirty", "", None))
            if changed:
                self._star_rev += 1
                self._schedule_save_locked()

    def has_id(self, fid: str) -> bool:
        with self._lock:
            self._ensure_loaded_locked()
            return str(fid or "") in self._items

    def reset(self, *, delete_disk: bool = False) -> None:
        with self._lock:
            if self._save_timer is not None:
                try:
                    self._save_timer.cancel()
                except Exception:
                    pass
                self._save_timer = None
            self._items.clear()
            self._recent.clear()
            self._in_flight_deltas.clear()
            self._epoch += 1
            self._refreshing = False
            self._complete = False
            self._fetched_at = 0.0
            self._stale = False
            self._dirty_refresh = False
            self._star_rev += 1
            p = self._disk_path()
            self._loaded_path = None
        if delete_disk:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass

    def query(
        self,
        *,
        offset: int = 0,
        limit: int = 200,
        order: str = "star_time",
        asc: bool = False,
        file_filter: Optional[FileFilter] = None,
        q: str = "",
    ) -> dict[str, Any]:
        """在本地内存中 0-API 完成筛选、搜索、排序与分页切片。"""
        with self._lock:
            self._ensure_loaded_locked()
            all_items = [dict(v) for v in self._items.values()]
            meta = {
                "star_rev": self._star_rev,
                "fetched_at": int(self._fetched_at),
                "stale": self._stale,
                "complete": self._complete,
                "total_starred": len(all_items),
            }

        kw = str(q or "").strip().casefold()
        filtered: list[dict[str, Any]] = []
        for it in all_items:
            if kw and kw not in str(it.get("name") or "").casefold():
                continue
            if file_filter is not None:
                if not file_filter.matches(str(it.get("name") or ""), is_dir=bool(it.get("is_dir"))):
                    continue
            it["is_star"] = 1
            filtered.append(it)

        eff_order = str(order or "star_time").strip()
        if eff_order not in ("star_time", "file_name", "file_size", "user_utime", "file_type"):
            eff_order = "star_time"

        def _sort_key(it: Mapping[str, Any]) -> Any:
            is_d = bool(it.get("is_dir"))
            nm = natural_name_sort_key(it.get("name") or "")
            if eff_order == "star_time":
                st = int(it.get("star_time") or 0)
                rk = int(it.get("rank") or 0)
                # 有 star_time 按 star_time 排；无 star_time 按服务端返回顺序 rank（rank 越小越靠前）
                return (st, -rk) if not asc else (st, rk)
            if eff_order == "file_size":
                return (int(it.get("size") or 0), nm)
            if eff_order == "user_utime":
                return (int(it.get("mtime") or 0), nm)
            if eff_order == "file_type":
                ext = "" if is_d else extract_file_ext(str(it.get("name") or "")).lower()
                return (0 if is_d else 1, ext, nm)
            return nm

        if eff_order == "star_time":
            filtered.sort(key=_sort_key, reverse=not asc)
        else:
            # 文件夹分组置前（与普通列表排序一致）
            dirs = [x for x in filtered if x.get("is_dir")]
            files = [x for x in filtered if not x.get("is_dir")]
            dirs.sort(key=_sort_key, reverse=not asc)
            files.sort(key=_sort_key, reverse=not asc)
            filtered = dirs + files

        total = len(filtered)
        off = max(0, int(offset or 0))
        lim = max(1, min(int(limit or 200), 2000))
        page_items = filtered[off : off + lim]
        return {
            "items": page_items,
            "count": total,
            "offset": off,
            "limit": lim,
            "has_more": (off + len(page_items)) < total,
            **meta,
        }


__all__ = [
    "STAR_INDEX_VERSION",
    "FRESH_TTL_SEC",
    "BG_REFRESH_TTL_SEC",
    "MAX_STAR_PAGES",
    "StarIndex",
    "star_index_path",
]
