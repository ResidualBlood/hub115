# -*- coding: utf-8 -*-
"""
云盘目录自定义缓存时长策略与永久/长效子树磁盘持久化（policy.py）：
  - 目录级「缓存管理」引擎，同时支持 115 网盘（provider="115"）与 Google Drive（provider="gd:{drive_id}"）；
  - 策略存入 SQLite `dir_cache_policies` 表，支持祖先目录向下自动继承（在父目录设置后，内部任意深层子目录均自动生效）；
  - `ttl_sec == 0` 表示「永久缓存（永不过期，除非用户手动强制刷新或在面板内执行写操作）」；
  - 对设置为永久（0）或长效（>= 1 小时）的目录树自动异步 gzip 落盘至 `data/dir_cache/`，服务重启后首次点入依然 0 API 秒开！
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Optional

from ..core.config import HubConfig
from ..core.db import connect, transaction

MAX_CUSTOM_TTL_SEC = 365 * 86400  # 1 年（0 表示永久）
DISK_PERSIST_MIN_TTL_SEC = 3600   # >= 1 小时或 0（永久）自动落盘持久化，重启不丢缓存

_CREATE_SQL = """
CREATE TABLE IF NOT EXISTS dir_cache_policies (
  provider   TEXT    NOT NULL,
  folder_id  TEXT    NOT NULL,
  ttl_sec    INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  PRIMARY KEY (provider, folder_id)
) WITHOUT ROWID;
"""


def _snapshot_filename(provider: str, folder_id: str) -> str:
    h = hashlib.sha1(f"{provider}|{folder_id}".encode("utf-8")).hexdigest()
    return f"{h}.json.gz"


class DirCachePolicyStore:
    """跨 115 与 Google Drive 共享的目录缓存策略管理器 + 永久/长效快照磁盘缓存。"""

    def __init__(self, cfg_getter: Callable[[], HubConfig]):
        self._cfg_getter = cfg_getter
        self._lock = threading.Lock()
        self._loaded_db: Optional[Path] = None
        # (provider, folder_id) -> ttl_sec (0 = permanent, >0 = custom seconds)
        self._policies: dict[tuple[str, str], int] = {}

    def _cache_dir(self) -> Path:
        cfg = self._cfg_getter()
        return cfg.db_path.parent / "dir_cache"

    def _ensure_loaded_locked(self) -> None:
        cfg = self._cfg_getter()
        db_p = cfg.db_path
        if self._loaded_db == db_p:
            return
        self._policies.clear()
        self._loaded_db = db_p
        if not db_p.is_file():
            return
        conn = connect(db_p, readonly=True)
        try:
            rows = conn.execute("SELECT provider, folder_id, ttl_sec FROM dir_cache_policies").fetchall()
            for r in rows:
                self._policies[(str(r["provider"]), str(r["folder_id"]))] = max(0, int(r["ttl_sec"]))
        except sqlite3.OperationalError:
            pass
        finally:
            conn.close()

    def get_own(self, provider: str, folder_id: str) -> Optional[int]:
        p = str(provider or "").strip()
        f = str(folder_id or "").strip()
        if not p or not f:
            return None
        with self._lock:
            self._ensure_loaded_locked()
            return self._policies.get((p, f))

    def list_policy_folder_ids(self, provider: str) -> set[str]:
        """返回指定云盘已配置自定义缓存策略的所有 folder_id 集合（轻量内存读取）。"""
        p = str(provider or "").strip()
        if not p:
            return set()
        with self._lock:
            self._ensure_loaded_locked()
            return {fid for (prov, fid) in self._policies if prov == p}

    def resolve(
        self,
        provider: str,
        folder_id: str,
        ancestor_nodes: Optional[Sequence[Mapping[str, Any]]] = None,
        *,
        default_ttl: int = 900,
    ) -> dict[str, Any]:
        """
        解析 folder_id 生效的缓存策略（自身优先 -> 由近到远继承祖先 -> 系统默认）：
        返回 {effective_ttl, is_permanent, source, own_ttl, inherited_from, inherited_name, default_ttl}。
        """
        p = str(provider or "").strip()
        f = str(folder_id or "").strip()
        def_ttl = max(1, int(default_ttl or 900))

        with self._lock:
            self._ensure_loaded_locked()
            own = self._policies.get((p, f))
            if own is not None:
                return {
                    "effective_ttl": own,
                    "is_permanent": own == 0,
                    "source": "self",
                    "own_ttl": own,
                    "inherited_from": "",
                    "inherited_name": "",
                    "default_ttl": def_ttl,
                }
            if ancestor_nodes:
                for nd in reversed(ancestor_nodes):
                    aid = str(nd.get("cid") or nd.get("id") or "").strip()
                    if not aid or aid == f:
                        continue
                    anc_ttl = self._policies.get((p, aid))
                    if anc_ttl is not None:
                        return {
                            "effective_ttl": anc_ttl,
                            "is_permanent": anc_ttl == 0,
                            "source": "inherited",
                            "own_ttl": None,
                            "inherited_from": aid,
                            "inherited_name": str(nd.get("name") or aid),
                            "default_ttl": def_ttl,
                        }

        return {
            "effective_ttl": def_ttl,
            "is_permanent": False,
            "source": "default",
            "own_ttl": None,
            "inherited_from": "",
            "inherited_name": "",
            "default_ttl": def_ttl,
        }

    def set_policy(self, provider: str, folder_id: str, ttl_sec: Optional[int]) -> Optional[int]:
        """写入或删除（ttl_sec=None 恢复默认）目录自定义缓存秒数（0 表示永久缓存）。"""
        p = str(provider or "").strip()
        f = str(folder_id or "").strip()
        if not p or not f:
            raise ValueError("缺少 provider 或 folder_id")

        eff: Optional[int]
        if ttl_sec is None or str(ttl_sec).strip() == "":
            eff = None
        else:
            val = int(ttl_sec)
            if val < 0 or val > MAX_CUSTOM_TTL_SEC:
                raise ValueError(f"缓存秒数必须在 0（永久）到 {MAX_CUSTOM_TTL_SEC}（1 年）之间")
            eff = val

        cfg = self._cfg_getter()
        cfg.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = connect(cfg.db_path, readonly=False)
        try:
            with transaction(conn):
                conn.execute(_CREATE_SQL)
                if eff is None:
                    conn.execute(
                        "DELETE FROM dir_cache_policies WHERE provider = ? AND folder_id = ?",
                        (p, f),
                    )
                else:
                    conn.execute(
                        "INSERT INTO dir_cache_policies(provider, folder_id, ttl_sec, updated_at) "
                        "VALUES (?, ?, ?, ?) "
                        "ON CONFLICT(provider, folder_id) DO UPDATE SET ttl_sec = excluded.ttl_sec, updated_at = excluded.updated_at",
                        (p, f, eff, int(time.time())),
                    )
        finally:
            conn.close()

        with self._lock:
            self._ensure_loaded_locked()
            if eff is None:
                self._policies.pop((p, f), None)
            else:
                self._policies[(p, f)] = eff

        if eff is None or (eff > 0 and eff < DISK_PERSIST_MIN_TTL_SEC):
            self.delete_disk_snapshot(p, f)
        return eff

    def clear_provider(self, provider: str) -> None:
        """删除某云盘（如移除 GD 账号）的所有缓存策略与磁盘快照。"""
        p = str(provider or "").strip()
        if not p:
            return
        removed_fids: list[str] = []
        with self._lock:
            self._ensure_loaded_locked()
            for k in [k for k in self._policies if k[0] == p]:
                removed_fids.append(k[1])
                self._policies.pop(k, None)
        cfg = self._cfg_getter()
        if cfg.db_path.is_file():
            conn = connect(cfg.db_path, readonly=False)
            try:
                with transaction(conn):
                    conn.execute("DELETE FROM dir_cache_policies WHERE provider = ?", (p,))
            except sqlite3.OperationalError:
                pass
            finally:
                conn.close()
        for fid in removed_fids:
            self.delete_disk_snapshot(p, fid)

    # ------------------------------------------------------------ 永久 / 长效子树磁盘持久化

    @staticmethod
    def should_persist_disk(effective_ttl: int, source: str) -> bool:
        """仅当用户显式设置/继承了永久缓存（0）或 >= 1 小时的长效缓存时落盘，避免普通目录产生磁盘 I/O。"""
        if source == "default":
            return False
        return effective_ttl == 0 or effective_ttl >= DISK_PERSIST_MIN_TTL_SEC

    def save_disk_snapshot(
        self,
        provider: str,
        folder_id: str,
        payload: Mapping[str, Any],
        *,
        saved_at: Optional[float] = None,
    ) -> None:
        """将子树快照 gzip 原子落盘（重启服务后首次进入依然 0 API 瞬开；支持传入原始建树时刻防长效 TTL 无限续期）。"""
        cdir = self._cache_dir()
        cdir.mkdir(parents=True, exist_ok=True)
        target = cdir / _snapshot_filename(provider, folder_id)
        tmp = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident() % 10000}.tmp")
        ts_save = float(saved_at) if (saved_at is not None and float(saved_at) > 0.0) else time.time()
        wrapped = {
            "v": 1,
            "provider": str(provider),
            "folder_id": str(folder_id),
            "saved_at": ts_save,
            "payload": dict(payload),
        }
        try:
            raw = json.dumps(wrapped, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            gz = gzip.compress(raw, compresslevel=1)
            with open(tmp, "wb") as fp:
                fp.write(gz)
            os.replace(tmp, target)
        except OSError:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass

    def load_disk_snapshot(
        self,
        provider: str,
        folder_id: str,
        *,
        effective_ttl: int,
    ) -> Optional[tuple[dict[str, Any], float]]:
        """
        尝试从磁盘读取已持久化的子树快照：
          - effective_ttl == 0（永久缓存）：永不过期，直接返回 (payload, age_sec)；
          - effective_ttl > 0：若未过期返回 (payload, age_sec)，已过期则自动删盘返回 None。
        """
        target = self._cache_dir() / _snapshot_filename(provider, folder_id)
        if not target.is_file():
            return None
        try:
            raw = gzip.decompress(target.read_bytes())
            obj = json.loads(raw.decode("utf-8"))
            if not isinstance(obj, dict) or obj.get("provider") != provider or obj.get("folder_id") != folder_id:
                return None
            saved_at = float(obj.get("saved_at") or 0.0)
            age = max(0.0, time.time() - saved_at)
            if effective_ttl > 0 and age > float(effective_ttl):
                self.delete_disk_snapshot(provider, folder_id)
                return None
            pl = obj.get("payload")
            if not isinstance(pl, dict):
                return None
            return pl, age
        except Exception:
            self.delete_disk_snapshot(provider, folder_id)
            return None

    def delete_disk_snapshot(self, provider: str, folder_id: str) -> None:
        target = self._cache_dir() / _snapshot_filename(provider, folder_id)
        try:
            if target.is_file():
                target.unlink()
        except OSError:
            pass

    def delete_disk_snapshots(self, provider: str, folder_ids: Iterable[str]) -> None:
        for fid in folder_ids:
            s = str(fid or "").strip()
            if s:
                self.delete_disk_snapshot(provider, s)

    # ------------------------------------------------------------ 目录大小轻量持久化索引（重启不丢父目录大小回显）

    def load_dir_stats_index(self, provider: str) -> dict[str, dict[str, Any]]:
        """
        加载轻量 `_dir_stats.json` 索引，并顺便扫描已有 `*.json.gz` 快照补齐历史目录大小（0 API）。
        返回 {folder_id: {size, file_count, folder_count, saved_at, ttl}}。
        """
        cdir = self._cache_dir()
        out: dict[str, dict[str, Any]] = {}
        idx_file = cdir / f"_dir_stats_{provider.replace(':', '_')}.json"
        if idx_file.is_file():
            try:
                raw = json.loads(idx_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for k, v in raw.items():
                        if isinstance(v, dict):
                            out[str(k)] = dict(v)
            except Exception:
                pass

        # 顺带从已有 *.json.gz 子树快照补全尚未写入索引的根目录大小（重启秒恢复）
        if cdir.is_dir():
            dirty = False
            for p in cdir.glob("*.json.gz"):
                try:
                    obj = json.loads(gzip.decompress(p.read_bytes()).decode("utf-8"))
                    if not isinstance(obj, dict) or obj.get("provider") != provider:
                        continue
                    fid = str(obj.get("folder_id") or "").strip()
                    if not fid or fid in out:
                        continue
                    pl = obj.get("payload") or {}
                    files = pl.get("files") or pl.get("items") or []
                    dirs = pl.get("dirs") or []
                    tot_b = sum(max(0, int(x.get("size") or 0)) for x in files if not x.get("is_dir"))
                    tot_f = sum(1 for x in files if not x.get("is_dir"))
                    tot_d = len(dirs) if dirs else sum(1 for x in files if x.get("is_dir"))
                    out[fid] = {
                        "size": tot_b,
                        "file_count": tot_f,
                        "folder_count": tot_d,
                        "saved_at": float(obj.get("saved_at") or time.time()),
                        "ttl": 0.0,
                    }
                    dirty = True
                except Exception:
                    continue
            if dirty:
                self.save_dir_stats_index(provider, out)
        return out

    def save_dir_stats_index(self, provider: str, stats: Mapping[str, Mapping[str, Any]]) -> None:
        cdir = self._cache_dir()
        cdir.mkdir(parents=True, exist_ok=True)
        idx_file = cdir / f"_dir_stats_{provider.replace(':', '_')}.json"
        tmp = idx_file.with_name(f".{idx_file.name}.{os.getpid()}.{threading.get_ident() % 10000}.tmp")
        try:
            payload = json.dumps(dict(stats), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            with open(tmp, "wb") as fp:
                fp.write(payload)
            os.replace(tmp, idx_file)
        except OSError:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass


__all__ = ["DirCachePolicyStore", "MAX_CUSTOM_TTL_SEC", "DISK_PERSIST_MIN_TTL_SEC"]
