# -*- coding: utf-8 -*-
"""SQLite v7 持久化存储：media_probes（MediaInfo 跨云 SHA-1 缓存）与 drive_pins（多云快捷入口）。"""

from __future__ import annotations

import gzip
import json
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Optional

from ..core.config import HubConfig
from ..core.db import connect, ensure_schema, transaction

_MAX_PROBE_ROWS = 5000
_MEM_CACHE_MAX = 64
_MAX_PINS = 50


def _gz_bytes(text: str) -> bytes:
    return gzip.compress(str(text or "").encode("utf-8"), compresslevel=6)


def _ungz_text(blob: Optional[bytes]) -> str:
    if not blob:
        return ""
    try:
        return gzip.decompress(bytes(blob)).decode("utf-8", errors="replace")
    except Exception:
        return ""


class MediaProbeStore:
    """MediaInfo 探测结果缓存（内存 LRU 64 条摘要 + SQLite media_probes 表 LRU 5000 条）。"""

    def __init__(self, cfg_getter: Callable[[], HubConfig]):
        self._cfg_getter = cfg_getter
        self._lock = threading.Lock()
        self._mem: OrderedDict[str, dict[str, Any]] = OrderedDict()

    def _conn(self, *, readonly: bool = False):
        cfg = self._cfg_getter()
        conn = connect(cfg.db_path, readonly=readonly)
        if not readonly:
            ensure_schema(conn)
        return conn

    def get_probe(self, key: str) -> Optional[dict[str, Any]]:
        k = str(key or "").strip()
        if not k:
            return None
        now = int(time.time())
        with self._lock:
            hit = self._mem.get(k)
            if hit is not None:
                self._mem.move_to_end(k)
                return dict(hit)
        conn = None
        try:
            conn = self._conn(readonly=False)
            row = conn.execute(
                "SELECT key, provider, file_id, name, size, sha1, mi_version, summary_json, text_gz, "
                "bytes_read, upstream_reqs, elapsed_ms, truncated, created_at "
                "FROM media_probes WHERE key = ?",
                (k,),
            ).fetchone()
            if row is None:
                return None
            try:
                with transaction(conn):
                    conn.execute("UPDATE media_probes SET last_access = ? WHERE key = ?", (now, k))
            except Exception:
                pass
            try:
                summary = json.loads(row["summary_json"] or "{}")
            except Exception:
                summary = {}
            rec = {
                "key": str(row["key"]),
                "provider": str(row["provider"] or ""),
                "file_id": str(row["file_id"] or ""),
                "name": str(row["name"] or ""),
                "size": int(row["size"] or 0),
                "sha1": str(row["sha1"] or ""),
                "summary": summary,
                "text": _ungz_text(row["text_gz"]),
                "meta": {
                    "version": str(row["mi_version"] or ""),
                    "bytes_read": int(row["bytes_read"] or 0),
                    "upstream_reqs": int(row["upstream_reqs"] or 0),
                    "elapsed_ms": int(row["elapsed_ms"] or 0),
                    "truncated": bool(row["truncated"]),
                    "created_at": int(row["created_at"] or 0),
                    "cached": True,
                },
            }
            with self._lock:
                self._mem[k] = dict(rec)
                self._mem.move_to_end(k)
                while len(self._mem) > _MEM_CACHE_MAX:
                    self._mem.popitem(last=False)
            return rec
        except Exception:
            return None
        finally:
            if conn is not None:
                conn.close()

    def get_report(self, key: str, kind: str = "text") -> Optional[dict[str, Any]]:
        k = str(key or "").strip()
        kd = str(kind or "text").strip().lower()
        if kd not in ("text", "full", "json"):
            kd = "text"
        col = {"text": "text_gz", "full": "text_full_gz", "json": "raw_json_gz"}[kd]
        conn = None
        try:
            conn = self._conn(readonly=True)
            row = conn.execute(
                f"SELECT name, mi_version, {col} AS blob_val FROM media_probes WHERE key = ?",
                (k,),
            ).fetchone()
            if row is None:
                return None
            return {
                "key": k,
                "kind": kd,
                "name": str(row["name"] or ""),
                "version": str(row["mi_version"] or ""),
                "content": _ungz_text(row["blob_val"]),
            }
        except Exception:
            return None
        finally:
            if conn is not None:
                conn.close()

    def put_probe(
        self,
        *,
        key: str,
        provider: str,
        file_id: str,
        name: str,
        size: int,
        sha1: str,
        mi_version: str,
        summary: Mapping[str, Any],
        raw_json_str: str,
        text_std: str,
        text_full: str,
        bytes_read: int,
        upstream_reqs: int,
        elapsed_ms: int,
        truncated: bool,
    ) -> dict[str, Any]:
        k = str(key or "").strip()
        now = int(time.time())
        summary_s = json.dumps(summary, ensure_ascii=False, separators=(",", ":"))
        raw_gz = _gz_bytes(raw_json_str)
        txt_gz = _gz_bytes(text_std)
        full_gz = _gz_bytes(text_full)
        conn = self._conn(readonly=False)
        try:
            with transaction(conn):
                conn.execute(
                    "INSERT INTO media_probes("
                    "  key, provider, file_id, name, size, sha1, mi_version, summary_json, "
                    "  raw_json_gz, text_gz, text_full_gz, bytes_read, upstream_reqs, elapsed_ms, "
                    "  truncated, created_at, last_access"
                    ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(key) DO UPDATE SET "
                    "  provider=excluded.provider, file_id=excluded.file_id, name=excluded.name, "
                    "  size=excluded.size, sha1=excluded.sha1, mi_version=excluded.mi_version, "
                    "  summary_json=excluded.summary_json, raw_json_gz=excluded.raw_json_gz, "
                    "  text_gz=excluded.text_gz, text_full_gz=excluded.text_full_gz, "
                    "  bytes_read=excluded.bytes_read, upstream_reqs=excluded.upstream_reqs, "
                    "  elapsed_ms=excluded.elapsed_ms, truncated=excluded.truncated, "
                    "  created_at=excluded.created_at, last_access=excluded.last_access",
                    (
                        k,
                        str(provider),
                        str(file_id),
                        str(name),
                        int(size),
                        str(sha1),
                        str(mi_version),
                        summary_s,
                        raw_gz,
                        txt_gz,
                        full_gz,
                        int(bytes_read),
                        int(upstream_reqs),
                        int(elapsed_ms),
                        1 if truncated else 0,
                        now,
                        now,
                    ),
                )
                cnt_row = conn.execute("SELECT COUNT(*) AS c FROM media_probes").fetchone()
                total = int(cnt_row["c"] or 0) if cnt_row else 0
                if total > _MAX_PROBE_ROWS:
                    over = total - _MAX_PROBE_ROWS + 100
                    conn.execute(
                        "DELETE FROM media_probes WHERE key IN ("
                        "  SELECT key FROM media_probes ORDER BY last_access ASC LIMIT ?"
                        ")",
                        (int(over),),
                    )
        finally:
            conn.close()

        rec = {
            "key": k,
            "provider": str(provider),
            "file_id": str(file_id),
            "name": str(name),
            "size": int(size),
            "sha1": str(sha1),
            "summary": dict(summary),
            "text": text_std,
            "meta": {
                "version": str(mi_version),
                "bytes_read": int(bytes_read),
                "upstream_reqs": int(upstream_reqs),
                "elapsed_ms": int(elapsed_ms),
                "truncated": bool(truncated),
                "created_at": now,
                "cached": False,
            },
        }
        with self._lock:
            self._mem[k] = dict(rec)
            self._mem.move_to_end(k)
            while len(self._mem) > _MEM_CACHE_MAX:
                self._mem.popitem(last=False)
        return rec


class PinStore:
    """多云快捷入口（drive_pins）持久化存储（最多 50 条，支持跨设备同步）。"""

    def __init__(self, cfg_getter: Callable[[], HubConfig]):
        self._cfg_getter = cfg_getter

    def _conn(self, *, readonly: bool = False):
        cfg = self._cfg_getter()
        conn = connect(cfg.db_path, readonly=readonly)
        if not readonly:
            ensure_schema(conn)
        return conn

    def list_pins(self) -> list[dict[str, Any]]:
        conn = None
        try:
            conn = self._conn(readonly=True)
            rows = conn.execute(
                "SELECT id, provider, drive_id, corpus, shared_drive_id, folder_id, name, path_json, sort_order, created_at "
                "FROM drive_pins ORDER BY sort_order ASC, id ASC"
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                try:
                    path_nodes = json.loads(r["path_json"] or "[]")
                except Exception:
                    path_nodes = []
                out.append(
                    {
                        "id": int(r["id"]),
                        "provider": str(r["provider"]),
                        "drive_id": int(r["drive_id"] or 0),
                        "corpus": str(r["corpus"] or ""),
                        "shared_drive_id": str(r["shared_drive_id"] or ""),
                        "folder_id": str(r["folder_id"]),
                        "name": str(r["name"]),
                        "path": path_nodes if isinstance(path_nodes, list) else [],
                        "sort_order": int(r["sort_order"] or 0),
                        "created_at": int(r["created_at"] or 0),
                    }
                )
            return out
        except Exception:
            return []
        finally:
            if conn is not None:
                conn.close()

    def add_pin(
        self,
        *,
        provider: str,
        folder_id: str,
        name: str,
        drive_id: int = 0,
        corpus: str = "",
        shared_drive_id: str = "",
        path: Sequence[Mapping[str, Any]] = (),
    ) -> dict[str, Any]:
        prov = str(provider or "").strip()
        fid = str(folder_id or "").strip()
        nm = str(name or "").strip()[:120]
        if not prov or not fid or not nm:
            raise ValueError("快捷入口缺少 provider / folder_id / name")
        now = int(time.time())
        path_s = json.dumps([dict(n) for n in (path or ())], ensure_ascii=False, separators=(",", ":"))
        conn = self._conn(readonly=False)
        try:
            with transaction(conn):
                existing = conn.execute(
                    "SELECT id FROM drive_pins WHERE provider = ? AND folder_id = ?",
                    (prov, fid),
                ).fetchone()
                if existing is not None:
                    conn.execute(
                        "UPDATE drive_pins SET name=?, drive_id=?, corpus=?, shared_drive_id=?, path_json=? WHERE id=?",
                        (nm, int(drive_id or 0), str(corpus or ""), str(shared_drive_id or ""), path_s, int(existing["id"])),
                    )
                    pin_id = int(existing["id"])
                else:
                    cnt = int((conn.execute("SELECT COUNT(*) AS c FROM drive_pins").fetchone() or {"c": 0})["c"] or 0)
                    if cnt >= _MAX_PINS:
                        raise ValueError(f"快捷入口数量已达上限（{_MAX_PINS} 条），请先移除不需要的入口")
                    max_ord = int((conn.execute("SELECT COALESCE(MAX(sort_order), 0) AS m FROM drive_pins").fetchone() or {"m": 0})["m"] or 0)
                    cur = conn.execute(
                        "INSERT INTO drive_pins(provider, drive_id, corpus, shared_drive_id, folder_id, name, path_json, sort_order, created_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?)",
                        (prov, int(drive_id or 0), str(corpus or ""), str(shared_drive_id or ""), fid, nm, path_s, max_ord + 10, now),
                    )
                    pin_id = int(cur.lastrowid or 0)
        finally:
            conn.close()
        return {"id": pin_id, "pins": self.list_pins()}

    def remove_pin(self, *, pin_id: Optional[int] = None, provider: str = "", folder_id: str = "") -> list[dict[str, Any]]:
        conn = self._conn(readonly=False)
        try:
            with transaction(conn):
                if pin_id is not None and int(pin_id) > 0:
                    conn.execute("DELETE FROM drive_pins WHERE id = ?", (int(pin_id),))
                elif provider and folder_id:
                    conn.execute(
                        "DELETE FROM drive_pins WHERE provider = ? AND folder_id = ?",
                        (str(provider), str(folder_id)),
                    )
        finally:
            conn.close()
        return self.list_pins()

    def reorder_pins(self, ordered_ids: Sequence[int]) -> list[dict[str, Any]]:
        ids = [int(x) for x in ordered_ids if int(x) > 0]
        if not ids:
            return self.list_pins()
        conn = self._conn(readonly=False)
        try:
            with transaction(conn):
                for idx, pid in enumerate(ids):
                    conn.execute("UPDATE drive_pins SET sort_order = ? WHERE id = ?", ((idx + 1) * 10, pid))
        finally:
            conn.close()
        return self.list_pins()


__all__ = ["MediaProbeStore", "PinStore"]
