# -*- coding: utf-8 -*-
"""
云盘目录自定义缓存时长策略与永久/长效子树磁盘持久化（policy.py）：
  - 目录级「缓存管理」引擎，同时支持 115 网盘（provider="115"）与 Google Drive（provider="gd:{drive_id}"）；
  - 策略存入 SQLite `dir_cache_policies` 表，支持祖先目录向下自动继承（在父目录设置后，内部任意深层子目录均自动生效）；
  - `ttl_sec == 0` 表示「永久缓存（永不过期，除非用户手动强制刷新或在面板内执行写操作）」；
  - 对设置为永久（0）或长效（>= 1 小时）的目录树自动异步 gzip 落盘至 `data/dir_cache/`，服务重启后首次点入依然 0 API 秒开！
  - 每个快照附带轻量索引 `{sha}.idx.json`（provider / root_cid / folder_ids / saved_at / root_stats / root_path），
    冷启动通过 `find_disk_root(provider, cid)` 0 解压定位任意深层目录所属的树根快照，不依赖内存路径注册表；
  - 所有删盘动作均打印 root / 原因 / 调用方观测日志；读盘损坏改名隔离为 `.bad`，绝不直接删除永久快照。
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import sqlite3
import sys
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


def _idx_path_for(gz_path: Path) -> Path:
    return gz_path.with_name(gz_path.name[: -len(".json.gz")] + ".idx.json")


class DirCachePolicyStore:
    """跨 115 与 Google Drive 共享的目录缓存策略管理器 + 永久/长效快照磁盘缓存。"""

    def __init__(self, cfg_getter: Callable[[], HubConfig], *, logger: Optional[Callable[[str], None]] = None):
        self._cfg_getter = cfg_getter
        self._lock = threading.Lock()
        self._loaded_db: Optional[Path] = None
        # (provider, folder_id) -> ttl_sec (0 = permanent, >0 = custom seconds)
        self._policies: dict[tuple[str, str], int] = {}
        self._logger: Optional[Callable[[str], None]] = logger
        # 磁盘快照轻量索引（懒加载）：(provider, folder_id) -> {root_cid, folder_ids(frozenset), saved_at, root_stats, root_path, ...}
        self._idx_lock = threading.RLock()
        self._idx: dict[tuple[str, str], dict[str, Any]] = {}
        self._idx_dir: Optional[Path] = None
        self._idx_scanned = False
        self._idx_upgraded = False
        self._upgrade_lock = threading.Lock()  # 旧快照一次性补生成 idx 的单飞锁（解压在 _idx_lock 之外进行）
        self._io_locks_guard = threading.Lock()
        self._io_locks: dict[str, threading.Lock] = {}

    def _cache_dir(self) -> Path:
        cfg = self._cfg_getter()
        return cfg.db_path.parent / "dir_cache"

    def set_logger(self, logger: Optional[Callable[[str], None]]) -> None:
        """注入观测日志输出（删盘 / 隔离 / 索引升级均打印 root、原因与调用方，便于修复前后对照）。"""
        if logger is not None and self._logger is None:
            self._logger = logger

    def _log(self, msg: str) -> None:
        if self._logger is not None:
            try:
                self._logger(msg)
            except Exception:
                pass

    @staticmethod
    def _caller_label(depth: int = 2) -> str:
        """返回调用链摘要（跳过本模块内部帧），供删盘观测日志定位是谁触发的删除。"""
        try:
            frm: Any = sys._getframe(depth)
        except ValueError:
            return "?"
        parts: list[str] = []
        while frm is not None and len(parts) < 3:
            co = frm.f_code
            fn = os.path.basename(co.co_filename)
            if fn != "policy.py":
                parts.append(f"{fn}:{co.co_name}:{frm.f_lineno}")
            frm = frm.f_back
        return " <- ".join(parts) or "?"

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

    def reload(self) -> None:
        """清空内存策略缓存与磁盘索引扫描标记，重新从 SQLite 加载（配置迁移导入/回滚后热生效）。"""
        with self._lock:
            self._policies.clear()
            self._loaded_db = None
            self._ensure_loaded_locked()
        with self._idx_lock:
            self._idx.clear()
            self._idx_scanned = False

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
            self.delete_disk_snapshot(p, f, reason="user-policy-reset" if eff is None else "user-policy-short-ttl")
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
            self.delete_disk_snapshot(p, fid, reason="provider-cleared")
        try:
            from .starindex import star_index_path

            star_index_path(cfg.db_path, p).unlink(missing_ok=True)
        except OSError:
            pass

    # ------------------------------------------------------------ 永久 / 长效子树磁盘持久化

    @staticmethod
    def should_persist_disk(effective_ttl: int, source: str) -> bool:
        """仅当用户显式设置/继承了永久缓存（0）或 >= 1 小时的长效缓存时落盘，避免普通目录产生磁盘 I/O。"""
        if source == "default":
            return False
        return effective_ttl == 0 or effective_ttl >= DISK_PERSIST_MIN_TTL_SEC

    def _io_lock_for(self, name: str) -> threading.Lock:
        with self._io_locks_guard:
            lk = self._io_locks.get(name)
            if lk is None:
                lk = threading.Lock()
                self._io_locks[name] = lk
            return lk

    # ---------- 轻量附带索引 {sha}.idx.json（随快照原子写入 / 随删除清理 / 懒加载为内存字典）

    @staticmethod
    def _extract_index_fields(folder_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        """从 115（dirs/files）或 GD（items）子树快照 payload 中提取目录集合与根统计（不含任何文件明细）。"""
        fid = str(folder_id)
        folder_ids: list[str] = [fid]
        tot_b = 0
        tot_f = 0
        tot_d = 0
        dirs = payload.get("dirs")
        files = payload.get("files")
        items = payload.get("items")
        is_115_tree = "root_cid" in payload and (isinstance(dirs, list) or isinstance(files, list))
        is_gd_tree = "root_folder_id" in payload and isinstance(items, list)
        if is_115_tree:
            for d in (dirs or []):
                if isinstance(d, Mapping):
                    did = str(d.get("id") or d.get("cid") or "").strip()
                    if did and did != fid:
                        folder_ids.append(did)
                        tot_d += 1
            for f in (files or []):
                if isinstance(f, Mapping) and not f.get("is_dir"):
                    tot_f += 1
                    tot_b += max(0, int(f.get("size") or 0))
        elif is_gd_tree:
            for it in (items or []):
                if not isinstance(it, Mapping):
                    continue
                if it.get("is_dir"):
                    did = str(it.get("id") or "").strip()
                    if did and did != fid:
                        folder_ids.append(did)
                        tot_d += 1
                else:
                    tot_f += 1
                    tot_b += max(0, int(it.get("size") or 0))
        is_tree = is_115_tree or is_gd_tree
        rpath_raw = (payload.get("root_path") or []) if is_tree else []
        root_path = [
            {"cid": str(n.get("cid") or n.get("id") or ""), "name": str(n.get("name") or "")}
            for n in rpath_raw
            if isinstance(n, Mapping) and str(n.get("cid") or n.get("id") or "").strip()
        ]
        return {
            "kind": "tree" if is_tree else "page",
            "folder_ids": folder_ids if is_tree else [fid],
            "root_path": root_path,
            "root_stats": {"size": tot_b, "file_count": tot_f, "folder_count": tot_d} if is_tree else None,
            "rev": int(payload.get("rev") or 0) if is_tree else 0,
            "dirty": bool(payload.get("dirty_cids")) or bool(payload.get("needs_full_rebuild")),
        }

    def _build_index_record(
        self, provider: str, folder_id: str, payload: Mapping[str, Any], saved_at: float, gz_path: Path
    ) -> dict[str, Any]:
        fields = self._extract_index_fields(folder_id, payload)
        try:
            gz_size = int(gz_path.stat().st_size)
        except OSError:
            gz_size = 0
        return {
            "v": 1,
            "provider": str(provider),
            "folder_id": str(folder_id),
            "root_cid": str(folder_id),
            "saved_at": float(saved_at),
            "gz_size": gz_size,
            **fields,
        }

    @staticmethod
    def _write_index_file(gz_path: Path, rec: Mapping[str, Any]) -> None:
        idx_p = _idx_path_for(gz_path)
        tmp = idx_p.with_name(f".{idx_p.name}.{os.getpid()}.{threading.get_ident() % 10000}.tmp")
        try:
            data = json.dumps(dict(rec), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            with open(tmp, "wb") as fp:
                fp.write(data)
            os.replace(tmp, idx_p)
        except OSError:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass

    def _index_put_locked(self, rec: Mapping[str, Any]) -> None:
        key = (str(rec.get("provider") or ""), str(rec.get("folder_id") or ""))
        if not key[0] or not key[1]:
            return
        stored = dict(rec)
        stored["folder_ids"] = frozenset(str(x) for x in (rec.get("folder_ids") or ()) if str(x))
        self._idx[key] = stored

    def _ensure_index_loaded(self, *, upgrade: bool = True) -> None:
        """
        懒加载 data/dir_cache/*.idx.json 为内存索引（只读小文件，绝不解压 .json.gz）；
        upgrade=True 时，对尚无 .idx.json 的旧版快照（含线上已有的历史快照）一次性解压补生成 idx，之后永不再解压。
        """
        cdir = self._cache_dir()
        upgraded = 0
        with self._idx_lock:
            if self._idx_dir != cdir:
                self._idx.clear()
                self._idx_dir = cdir
                self._idx_scanned = False
                self._idx_upgraded = False
            if self._idx_scanned and (self._idx_upgraded or not upgrade):
                return
            if not cdir.is_dir():
                self._idx_scanned = True
                self._idx_upgraded = True
                return
            if not self._idx_scanned:
                for ip in cdir.glob("*.idx.json"):
                    if ip.name.startswith("."):
                        continue
                    gz_p = ip.with_name(ip.name[: -len(".idx.json")] + ".json.gz")
                    if not gz_p.is_file():
                        try:
                            ip.unlink()
                        except OSError:
                            pass
                        continue
                    try:
                        rec = json.loads(ip.read_text(encoding="utf-8"))
                    except Exception:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    try:
                        if int(rec.get("gz_size") or -1) != int(gz_p.stat().st_size):
                            # 快照被旧版本代码或外部覆写，索引已失配：交给 upgrade 阶段重建
                            continue
                    except OSError:
                        continue
                    self._index_put_locked(rec)
                self._idx_scanned = True
            if not upgrade or self._idx_upgraded:
                return
        # 旧版快照一次性升级：单飞执行，解压在 _idx_lock 之外进行（不阻塞 load_dir_stats_index / 落盘等轻量路径）
        with self._upgrade_lock:
            with self._idx_lock:
                if self._idx_upgraded or self._idx_dir != cdir:
                    return
                known_files = {_snapshot_filename(k[0], k[1]) for k in self._idx.keys()}
            for gz_p in list(cdir.glob("*.json.gz")):
                if gz_p.name.startswith(".") or gz_p.name in known_files:
                    continue
                try:
                    with self._io_lock_for(gz_p.name):
                        blob = gz_p.read_bytes()
                    obj = json.loads(gzip.decompress(blob).decode("utf-8"))
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                prov = str(obj.get("provider") or "")
                fid = str(obj.get("folder_id") or "")
                pl = obj.get("payload")
                if not prov or not fid or not isinstance(pl, dict):
                    continue
                if gz_p.name != _snapshot_filename(prov, fid):
                    continue
                with self._io_lock_for(gz_p.name):
                    if not gz_p.is_file() or _idx_path_for(gz_p).is_file():
                        continue  # 期间已被删除或已由新落盘写出 idx
                    rec = self._build_index_record(prov, fid, pl, float(obj.get("saved_at") or 0.0), gz_p)
                    self._write_index_file(gz_p, rec)
                with self._idx_lock:
                    if (prov, fid) not in self._idx:
                        self._index_put_locked(rec)
                upgraded += 1
            with self._idx_lock:
                self._idx_upgraded = True
        if upgraded:
            self._log(f"[hub115-cache] 已为 {upgraded} 个旧版磁盘快照一次性补生成轻量索引 .idx.json（此后启动不再解压快照）")

    def ensure_index_loaded(self) -> None:
        """供服务启动后台线程预热：加载轻量索引并为旧版快照一次性补生成 idx（无缝升级线上已有快照）。"""
        try:
            self._ensure_index_loaded(upgrade=True)
        except Exception as exc:
            self._log(f"[hub115-cache] 磁盘快照索引预热异常（忽略）: {exc}")

    def find_disk_root(self, provider: str, cid: str) -> Optional[dict[str, Any]]:
        """
        通过持久化轻量索引定位包含 cid 的磁盘子树快照根（0 解压、不依赖内存注册表，冷启动直接进孙目录也能命中）：
          - 多个根同时包含该 cid 时，优先范围最大（最上层父树），其次 saved_at 最新；
          - 返回 {root_cid, root_path, saved_at, folder_count, dirty, rev}，未命中返回 None。
        """
        p = str(provider or "").strip()
        c = str(cid or "").strip()
        if not p or not c or c == "0":
            return None
        self._ensure_index_loaded(upgrade=True)
        best: Optional[dict[str, Any]] = None
        best_key: tuple[int, float] = (-1, -1.0)
        with self._idx_lock:
            for (prov, _fid), rec in self._idx.items():
                if prov != p or rec.get("kind") != "tree":
                    continue
                fids = rec.get("folder_ids") or frozenset()
                if c not in fids:
                    continue
                k = (len(fids), float(rec.get("saved_at") or 0.0))
                if k > best_key:
                    best_key = k
                    best = rec
            if best is None:
                return None
            return {
                "root_cid": str(best.get("root_cid") or best.get("folder_id") or ""),
                "root_path": [dict(n) for n in (best.get("root_path") or [])],
                "saved_at": float(best.get("saved_at") or 0.0),
                "folder_count": len(best.get("folder_ids") or ()),
                "dirty": bool(best.get("dirty")),
                "rev": int(best.get("rev") or 0),
            }

    def list_disk_roots(self, provider: str) -> list[str]:
        """返回某云盘全部磁盘子树快照根（来自轻量索引，0 解压）。"""
        p = str(provider or "").strip()
        self._ensure_index_loaded(upgrade=True)
        with self._idx_lock:
            return [fid for (prov, fid), rec in self._idx.items() if prov == p and rec.get("kind") == "tree"]

    def has_disk_snapshot(self, provider: str, folder_id: str) -> bool:
        return (self._cache_dir() / _snapshot_filename(provider, folder_id)).is_file()

    def cleanup_covered_snapshots(self, provider: str, root_cid: str, folder_ids: Iterable[str]) -> int:
        """父树落盘后，清理被其完整覆盖的冗余子目录树快照（数据已包含在父树内，避免冷启动命中陈旧子快照）。"""
        p = str(provider or "").strip()
        r = str(root_cid or "").strip()
        if not p or not r:
            return 0
        fset = folder_ids if isinstance(folder_ids, (set, frozenset)) else {str(x) for x in folder_ids}
        try:
            self._ensure_index_loaded(upgrade=False)
        except Exception:
            return 0
        with self._idx_lock:
            victims = [
                fid for (prov, fid), rec in self._idx.items()
                if prov == p and fid != r and rec.get("kind") == "tree" and fid in fset
            ]
        for v in victims:
            self.delete_disk_snapshot(p, v, reason=f"covered-by-parent-tree:{r}")
        return len(victims)

    def save_disk_snapshot(
        self,
        provider: str,
        folder_id: str,
        payload: Mapping[str, Any],
        *,
        saved_at: Optional[float] = None,
    ) -> None:
        """将子树快照 gzip 原子落盘，并同步原子写入轻量索引 {sha}.idx.json（重启后 0 解压定位目录所属树根）。"""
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
            with self._io_lock_for(target.name):
                with open(tmp, "wb") as fp:
                    fp.write(gz)
                os.replace(tmp, target)
                rec = self._build_index_record(provider, folder_id, payload, ts_save, target)
                self._write_index_file(target, rec)
            with self._idx_lock:
                if self._idx_dir == cdir:
                    self._index_put_locked(rec)
        except OSError:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass

    def _quarantine_snapshot(self, provider: str, folder_id: str, err: BaseException) -> None:
        """读盘异常时把损坏文件改名隔离为 .bad（保留现场，绝不直接删除永久快照）。"""
        target = self._cache_dir() / _snapshot_filename(provider, folder_id)
        bad = target.with_name(target.name + f".{int(time.time())}.bad")
        try:
            with self._io_lock_for(target.name):
                if target.is_file():
                    os.replace(target, bad)
                ip = _idx_path_for(target)
                if ip.is_file():
                    ip.unlink()
        except OSError:
            pass
        with self._idx_lock:
            self._idx.pop((str(provider), str(folder_id)), None)
        self._log(
            f"[hub115-cache] 磁盘快照读取异常已隔离为 .bad (provider={provider}, root={folder_id}): {err} "
            f"| 调用方: {self._caller_label(3)}"
        )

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
          - effective_ttl > 0：若未过期返回 (payload, age_sec)，已过期则自动删盘返回 None；
          - 文件损坏 / 解析失败：改名隔离为 .bad 并返回 None（绝不直接删除）。
        """
        target = self._cache_dir() / _snapshot_filename(provider, folder_id)
        if not target.is_file():
            return None
        try:
            with self._io_lock_for(target.name):
                blob = target.read_bytes()
        except OSError:
            return None
        try:
            obj = json.loads(gzip.decompress(blob).decode("utf-8"))
        except Exception as exc:
            self._quarantine_snapshot(provider, folder_id, exc)
            return None
        if not isinstance(obj, dict) or obj.get("provider") != provider or obj.get("folder_id") != folder_id:
            return None
        saved_at = float(obj.get("saved_at") or 0.0)
        age = max(0.0, time.time() - saved_at)
        if effective_ttl > 0 and age > float(effective_ttl):
            self.delete_disk_snapshot(
                provider, folder_id, reason=f"expired(age={int(age)}s>ttl={int(effective_ttl)}s)"
            )
            return None
        pl = obj.get("payload")
        if not isinstance(pl, dict):
            return None
        return pl, age

    def delete_disk_snapshot(self, provider: str, folder_id: str, *, reason: str = "") -> bool:
        """删除磁盘快照及其附带索引；实际删除时打印 root / 原因 / 调用方观测日志。返回是否真的删除了文件。"""
        target = self._cache_dir() / _snapshot_filename(provider, folder_id)
        removed = False
        try:
            with self._io_lock_for(target.name):
                if target.is_file():
                    target.unlink()
                    removed = True
                ip = _idx_path_for(target)
                if ip.is_file():
                    ip.unlink()
        except OSError:
            pass
        with self._idx_lock:
            self._idx.pop((str(provider), str(folder_id)), None)
        if removed and not str(provider).endswith("_page"):
            self._log(
                f"[hub115-cache] 删除磁盘快照 provider={provider} root={folder_id} 原因={reason or '未注明'} "
                f"| 调用方: {self._caller_label(2)}"
            )
        return removed

    def delete_disk_snapshots(self, provider: str, folder_ids: Iterable[str], *, reason: str = "") -> None:
        for fid in folder_ids:
            s = str(fid or "").strip()
            if s:
                self.delete_disk_snapshot(provider, s, reason=reason)

    # ------------------------------------------------------------ 目录大小轻量持久化索引（重启不丢父目录大小回显）

    def load_dir_stats_index(self, provider: str) -> dict[str, dict[str, Any]]:
        """
        加载轻量 `_dir_stats.json` 索引，并从快照附带 `.idx.json` 的 root_stats 补齐历史树根大小；
        全程只读小 JSON，绝不解压任何 `.json.gz`（旧版快照的 idx 由启动后台预热线程一次性补生成）。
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

        recs: list[tuple[str, str, Mapping[str, Any]]] = []
        try:
            self._ensure_index_loaded(upgrade=False)
            with self._idx_lock:
                recs = [(p, f, r) for (p, f), r in self._idx.items()]
        except Exception:
            return out
        dirty = False
        for prov, fid, rec in recs:
            if prov != provider or fid in out:
                continue
            rs = rec.get("root_stats")
            if not isinstance(rs, Mapping):
                continue
            out[fid] = {
                "size": max(0, int(rs.get("size") or 0)),
                "file_count": max(0, int(rs.get("file_count") or 0)),
                "folder_count": max(0, int(rs.get("folder_count") or 0)),
                "saved_at": float(rec.get("saved_at") or time.time()),
                "ttl": 0.0,
            }
            dirty = True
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
