# -*- coding: utf-8 -*-
"""
Emby 映射库零 API 本地 SQLite 索引直读器（emby_index.py）：
  - 直接读取 hub115.db 的 `master_dirs` 与 `master_files`（由全量同步、115 生活事件与面板联动实时维护）；
  - 即使是 1.82 PB / 十余万集视频的超大型媒体库（如 series_chn），在「云盘文件」中打开、翻页、排序、查看文件夹大小
    均可 **0 次 115 API 请求、毫秒级瞬开**；
  - 浏览父目录（如 `#Best_Media`）时也会自动为下级 Emby 映射根文件夹零 API 回填精确总大小与媒体数量；
  - 点击顶部「刷新」按钮（force=1）或面板内刚执行写操作时自动短暂回源云端，支持按需查看非视频/字幕的原始云端文件。
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Optional

from api115.utils import extract_file_ext

from .scope import MappingScopeInfo
from .sorting import natural_name_sort_key

_STATS_FINGERPRINT_CHECK_INTERVAL = 2.0  # 2 秒内连续浏览直接复用，超过 2 秒做一次 0.15ms 单行指纹核验


class EmbyLocalIndex:
    """基于本地 SQLite `master_dirs` + `master_files` 的 0-API 目录浏览与递归统计引擎。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # mapping_id -> (db_fingerprint, checked_at, {cid: (total_bytes, file_count, folder_count, max_mtime)})
        self._stats_cache: dict[int, tuple[tuple[Any, ...], float, dict[str, tuple[int, int, int, int]]]] = {}

    def invalidate(self, mapping_id: Optional[int] = None) -> None:
        with self._lock:
            if mapping_id is None:
                self._stats_cache.clear()
            else:
                self._stats_cache.pop(int(mapping_id), None)

    @staticmethod
    def _read_mapping_fingerprint(conn: sqlite3.Connection, mid: int) -> tuple[Any, ...]:
        """0.1ms 主键单行查询，精准感知单个 mapping 是否发生过同步/生活事件/面板写盘。"""
        row = conn.execute(
            "SELECT COALESCE(last_run_id, 0) AS rid, COALESCE(updated_at, '') AS ua, "
            "COALESCE(tree_life_id, 0) AS lid FROM mappings WHERE id = ?",
            (int(mid),),
        ).fetchone()
        if row is None:
            return (0, "", 0)
        return (int(row["rid"] or 0), str(row["ua"] or ""), int(row["lid"] or 0))

    def prewarm_all(self, conn: sqlite3.Connection, scopes: Sequence[MappingScopeInfo]) -> int:
        """后台静默预热全部已启用 Emby 映射的目录统计树，使服务启动后的第一次点击也是 0.04ms。"""
        warmed = 0
        for s in scopes:
            if s.enabled and s.has_baseline and s.db_id is not None and s.cloud_cid:
                try:
                    self._get_mapping_stats(conn, s.db_id, s.cloud_cid)
                    warmed += 1
                except sqlite3.Error:
                    continue
        return warmed

    def _get_mapping_stats(
        self,
        conn: sqlite3.Connection,
        mapping_id: int,
        root_cid: str,
    ) -> dict[str, tuple[int, int, int, int]]:
        mid = int(mapping_id)
        now = time.monotonic()
        with self._lock:
            hit = self._stats_cache.get(mid)
            if hit is not None and (now - hit[1]) <= _STATS_FINGERPRINT_CHECK_INTERVAL:
                return hit[2]

        cur_fp = self._read_mapping_fingerprint(conn, mid)
        with self._lock:
            hit = self._stats_cache.get(mid)
            if hit is not None and hit[0] == cur_fp:
                # 只要该 mapping 在 SQLite 中无任何新同步/变动，永久常驻内存永不因 3 分钟 TTL 过期！
                self._stats_cache[mid] = (cur_fp, now, hit[2])
                return hit[2]

        children: dict[str, list[str]] = {}
        for r in conn.execute(
            "SELECT cid, parent_cid FROM master_dirs WHERE mapping_id = ?",
            (mid,),
        ).fetchall():
            c = str(r["cid"] or "")
            p = str(r["parent_cid"] or "")
            if c and p:
                children.setdefault(p, []).append(c)

        direct_files: dict[str, tuple[int, int, int]] = {}
        for r in conn.execute(
            "SELECT parent_cid, COUNT(*) AS cnt, COALESCE(SUM(size), 0) AS sz, COALESCE(MAX(mtime), 0) AS max_mt "
            "FROM master_files WHERE mapping_id = ? GROUP BY parent_cid",
            (mid,),
        ).fetchall():
            p = str(r["parent_cid"] or "")
            if p:
                direct_files[p] = (int(r["sz"] or 0), int(r["cnt"] or 0), max(0, int(r["max_mt"] or 0)))

        order: list[str] = []
        visited: set[str] = {root_cid}
        stack: list[str] = [root_cid]
        while stack:
            cur = stack.pop()
            order.append(cur)
            for ch in children.get(cur, ()):
                if ch not in visited:
                    visited.add(ch)
                    stack.append(ch)

        stats: dict[str, tuple[int, int, int, int]] = {}
        for cid in reversed(order):
            tot_b, tot_f, max_mt = direct_files.get(cid, (0, 0, 0))
            tot_d = 0
            for ch in children.get(cid, ()):
                tot_d += 1
                sb, sf, sd, smt = stats.get(ch, (0, 0, 0, 0))
                tot_b += sb
                tot_f += sf
                tot_d += sd
                if smt > max_mt:
                    max_mt = smt
            stats[cid] = (tot_b, tot_f, tot_d, max_mt)

        with self._lock:
            self._stats_cache[mid] = (cur_fp, time.monotonic(), stats)
        return stats

    def backfill_mapping_root_sizes(
        self,
        conn: Optional[sqlite3.Connection],
        scopes: Sequence[MappingScopeInfo],
        items: list[dict[str, Any]],
        *,
        parent_path_nodes: Sequence[Mapping[str, Any]] = (),
    ) -> None:
        """
        浏览父目录（如 #Best_Media 或根目录）时，零 API 为列表中所有：
          1) 直接 Emby 映射根文件夹（如 #Hot、movies_archive）；
          2) 包含多个 Emby 映射的中间聚合父目录（如 01.Emby_Movies_Done、02.Emby_Series_Done、#Best_Media）
        回填精确媒体大小与文件数。
        """
        if conn is None or not items:
            return
        enabled_scopes = [s for s in scopes if s.enabled and s.has_baseline and s.db_id is not None and s.cloud_cid]
        if not enabled_scopes:
            return
        by_cid = {s.cloud_cid: s for s in enabled_scopes}
        base_path = "/" + "/".join(str(n.get("name") or "") for n in (parent_path_nodes or ()) if n.get("name"))
        if base_path == "/":
            base_path = ""

        for it in items:
            if not it.get("is_dir") or it.get("size_ready"):
                continue
            cid_s = str(it.get("id") or "")
            ms = by_cid.get(cid_s)
            if ms is not None and ms.db_id is not None:
                try:
                    stats = self._get_mapping_stats(conn, ms.db_id, ms.cloud_cid)
                    sb, sf, sd, smt = stats.get(ms.cloud_cid, (0, 0, 0, 0))
                    it["size"] = sb
                    it["file_count"] = sf
                    it["folder_count"] = sd
                    it["size_ready"] = True
                    if not it.get("mtime") and smt > 0:
                        it["mtime"] = smt
                except sqlite3.Error:
                    pass
                continue

            # 向上汇总：若该目录路径是若干已启用 Emby 映射的严格父级前缀，直接零 API 累加其 SQLite 统计
            nm = str(it.get("name") or "").strip()
            if not nm:
                continue
            item_p = f"{base_path}/{nm}"
            prefix = item_p + "/"
            matched = [s for s in enabled_scopes if s.cloud_path and (s.cloud_path == item_p or s.cloud_path.startswith(prefix))]
            if not matched:
                continue
            tot_b = tot_f = tot_d = max_mt = 0
            try:
                for m in matched:
                    if m.db_id is None:
                        continue
                    stats = self._get_mapping_stats(conn, m.db_id, m.cloud_cid)
                    sb, sf, sd, smt = stats.get(m.cloud_cid, (0, 0, 0, 0))
                    tot_b += sb
                    tot_f += sf
                    tot_d += sd + 1
                    if smt > max_mt:
                        max_mt = smt
                it["size"] = tot_b
                it["file_count"] = tot_f
                it["folder_count"] = tot_d
                it["size_ready"] = True
                if not it.get("mtime") and max_mt > 0:
                    it["mtime"] = max_mt
            except sqlite3.Error:
                continue

    def _resolve_dir_mapping(
        self,
        conn: sqlite3.Connection,
        scopes: Sequence[MappingScopeInfo],
        cid: str,
    ) -> Optional[MappingScopeInfo]:
        cid_s = str(cid or "").strip()
        if not cid_s or cid_s == "0":
            return None
        enabled_by_cid = {
            s.cloud_cid: s for s in scopes if s.enabled and s.has_baseline and s.db_id is not None and s.cloud_cid
        }
        if cid_s in enabled_by_cid:
            return enabled_by_cid[cid_s]
        enabled_by_id = {s.db_id: s for s in scopes if s.enabled and s.has_baseline and s.db_id is not None}
        if not enabled_by_id:
            return None
        row = conn.execute("SELECT mapping_id FROM master_dirs WHERE cid = ?", (cid_s,)).fetchone()
        if row is None:
            return None
        return enabled_by_id.get(int(row["mapping_id"]))

    def _build_path_nodes(
        self,
        conn: sqlite3.Connection,
        ms: MappingScopeInfo,
        cid: str,
        *,
        root_ancestors_fn: Callable[[str], Optional[list[dict[str, str]]]],
        strict: bool = False,
    ) -> list[dict[str, str]]:
        root_name = ms.cloud_path.strip("/").rsplit("/", 1)[-1] if ms.cloud_path.strip("/") else (ms.label or ms.name)
        known_root_path = root_ancestors_fn(ms.cloud_cid)
        if known_root_path:
            base = [dict(n) for n in known_root_path]
            if base[-1].get("cid") != ms.cloud_cid:
                base.append({"cid": ms.cloud_cid, "name": root_name})
        else:
            base = [{"cid": ms.cloud_cid, "name": root_name}]

        if cid == ms.cloud_cid:
            return base

        rel_chain: list[dict[str, str]] = []
        visited: set[str] = set()
        cur = cid
        for _ in range(64):
            if not cur or cur == ms.cloud_cid or cur in visited:
                break
            visited.add(cur)
            r = conn.execute(
                "SELECT cid, parent_cid, name FROM master_dirs WHERE cid = ? AND mapping_id = ?",
                (cur, ms.db_id),
            ).fetchone()
            if r is None:
                break
            rel_chain.append({"cid": str(r["cid"]), "name": str(r["name"] or cur)})
            cur = str(r["parent_cid"] or "")
        if strict and cur != ms.cloud_cid:
            # 写操作路径校验模式下，若 SQLite 父链断裂未到达映射根，返回空列表触发 live 补查
            return []
        rel_chain.reverse()
        return base + rel_chain

    def list_dir(
        self,
        conn: Optional[sqlite3.Connection],
        scopes: Sequence[MappingScopeInfo],
        cid: str,
        *,
        offset: int = 0,
        limit: int = 100,
        order: str = "file_name",
        asc: bool = True,
        folders_first: bool = True,
        dirs_only: bool = False,
        root_ancestors_fn: Callable[[str], Optional[list[dict[str, str]]]],
    ) -> Optional[dict[str, Any]]:
        """若 cid 位于已启用且有基线的 Emby 映射内，直接从 SQLite 毫秒级返回分页结果与文件夹大小（0 次 115 API）。"""
        if conn is None:
            return None
        ms = self._resolve_dir_mapping(conn, scopes, cid)
        if ms is None or ms.db_id is None:
            return None

        stats = self._get_mapping_stats(conn, ms.db_id, ms.cloud_cid)
        raw_items: list[dict[str, Any]] = []

        for r in conn.execute(
            "SELECT cid, name FROM master_dirs WHERE mapping_id = ? AND parent_cid = ?",
            (ms.db_id, cid),
        ).fetchall():
            dcid = str(r["cid"] or "")
            dname = str(r["name"] or "")
            if not dcid or not dname:
                continue
            sb, sf, sd, smt = stats.get(dcid, (0, 0, 0, 0))
            raw_items.append(
                {
                    "id": dcid,
                    "parent_id": cid,
                    "name": dname,
                    "is_dir": True,
                    "size": sb,
                    "file_count": sf,
                    "folder_count": sd,
                    "size_ready": True,
                    "mtime": smt,
                    "ctime": 0,
                    "pickcode": "",
                    "sha1": "",
                    "ext": "",
                }
            )

        if not dirs_only:
            for r in conn.execute(
                "SELECT fid, name, size, mtime, pickcode, sha1, ext "
                "FROM master_files WHERE mapping_id = ? AND parent_cid = ?",
                (ms.db_id, cid),
            ).fetchall():
                fid = str(r["fid"] or "")
                fname = str(r["name"] or "")
                if not fid or not fname:
                    continue
                ext = str(r["ext"] or "").lower() or extract_file_ext(fname).lower()
                raw_items.append(
                    {
                        "id": fid,
                        "parent_id": cid,
                        "name": fname,
                        "is_dir": False,
                        "size": max(0, int(r["size"] or 0)),
                        "mtime": max(0, int(r["mtime"] or 0)),
                        "ctime": 0,
                        "pickcode": str(r["pickcode"] or ""),
                        "sha1": str(r["sha1"] or "").upper(),
                        "ext": ext,
                    }
                )

        def _sort_key(it: Mapping[str, Any]) -> Any:
            nm = natural_name_sort_key(it.get("name") or "")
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
        lim = max(1, int(limit or 100))
        path_nodes = self._build_path_nodes(conn, ms, cid, root_ancestors_fn=root_ancestors_fn)
        # 计算当前映射自身的 SQLite 指纹（不含全局 life_state，避免其他映射生活事件引发无关目录重刷）
        rev_parts = [str(ms.db_id or 0), str(total)]
        try:
            mr = conn.execute(
                "SELECT COALESCE(last_run_id, 0), COALESCE(updated_at, '') FROM mappings WHERE id = ?",
                (ms.db_id,),
            ).fetchone()
            if mr is not None:
                rev_parts.append(str(mr[0]))
                rev_parts.append(str(mr[1]))
        except Exception:
            pass
        return {
            "cid": cid,
            "count": total,
            "path": path_nodes,
            "items": merged[off : off + lim],
            "offset": off,
            "limit": lim,
            "mapping_label": ms.label or ms.name,
            "cache_rev": "s:" + ":".join(rev_parts),
        }

    def get_item_info(
        self,
        conn: Optional[sqlite3.Connection],
        scopes: Sequence[MappingScopeInfo],
        fid: str,
        *,
        root_ancestors_fn: Callable[[str], Optional[list[dict[str, str]]]],
    ) -> Optional[dict[str, Any]]:
        """零 API 从 SQLite 读取 Emby 映射内任意文件夹或媒体文件的统计详情（含精确递归大小与数量）。"""
        if conn is None or not fid or fid == "0":
            return None
        enabled_by_id = {s.db_id: s for s in scopes if s.enabled and s.has_baseline and s.db_id is not None}
        if not enabled_by_id:
            return None

        # 1) 命中 Emby 映射根或子目录
        ms_dir = self._resolve_dir_mapping(conn, scopes, fid)
        if ms_dir is not None and ms_dir.db_id is not None:
            stats = self._get_mapping_stats(conn, ms_dir.db_id, ms_dir.cloud_cid)
            sb, sf, sd, smt = stats.get(fid, (0, 0, 0, 0))
            full_nodes = self._build_path_nodes(conn, ms_dir, fid, root_ancestors_fn=root_ancestors_fn)
            name = full_nodes[-1]["name"] if full_nodes else (ms_dir.label or ms_dir.name)
            return {
                "id": fid,
                "name": name,
                "is_dir": True,
                "size": sb,
                "size_text": "",
                "file_count": sf,
                "folder_count": sd,
                "size_ready": True,
                "ctime": 0,
                "mtime": smt,
                "open_time": 0,
                "play_long": 0,
                "pickcode": "",
                "sha1": "",
                "paths": full_nodes[:-1],
            }

        # 2) 命中 Emby 媒体/字幕文件
        rf = conn.execute(
            "SELECT fid, mapping_id, parent_cid, name, size, mtime, pickcode, sha1 "
            "FROM master_files WHERE fid = ?",
            (fid,),
        ).fetchone()
        if rf is None:
            return None
        ms_f = enabled_by_id.get(int(rf["mapping_id"]))
        if ms_f is None:
            return None
        parent_cid = str(rf["parent_cid"] or ms_f.cloud_cid)
        parent_nodes = self._build_path_nodes(conn, ms_f, parent_cid, root_ancestors_fn=root_ancestors_fn)
        return {
            "id": str(rf["fid"]),
            "name": str(rf["name"] or ""),
            "is_dir": False,
            "size": max(0, int(rf["size"] or 0)),
            "size_text": "",
            "file_count": 0,
            "folder_count": 0,
            "ctime": 0,
            "mtime": max(0, int(rf["mtime"] or 0)),
            "open_time": 0,
            "play_long": 0,
            "pickcode": str(rf["pickcode"] or ""),
            "sha1": str(rf["sha1"] or "").upper(),
            "paths": parent_nodes,
        }


__all__ = ["EmbyLocalIndex"]
