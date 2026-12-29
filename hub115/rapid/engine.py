# -*- coding: utf-8 -*-
"""
阶段二：GD -> 115 多线程纯 4.0 秒传执行引擎（RapidEngine）。

核心保证：
  1. 纯秒传零上传：仅走 115 4.0 initupload，status=1（未命中）直接记 miss 跳过，绝不下载或上传实体文件；
  2. 严格 Range 防护：status=7 时通过 GDriveClient.read_range 仅读取 sign_check 极小闭区间，遇 HTTP 200 立即断连；
  3. 3–5 线程安全并发（默认 4，上限 5）：多线程并行执行 GD 代理 Range 读取，115 请求统一经 P115Gate 跨进程限速槽严格控频；
  4. 谷歌为主无损覆盖（D2 默认 replace）：先以临时名秒传验证，确认 status=2 且取得 new_fid 后，按
     「旧文件改备份名 → 新文件改正式名 → 删除备份」三步原子式替换（第 2 步失败自动回滚恢复旧文件）；
     同任务内重名绝不互删（自动退回改名）；另支持 skip / rename；
  5. 账号锁 A 细粒度协作：受控目录仅在单轮 115 写调用期间短暂持 A 锁（永不跨越 GD Range 持锁），遇全量同步自动 waiting_sync；
  6. 跨进程互斥 + 独立心跳线程 + SIGTERM 软暂停 + 严格 FIFO 顺序的 Emby 实时联动批次；
  7. 按需建目录 + 任务结束清理因未命中产生的空目录（默认开启，原已存在目录绝不触碰）。
"""

from __future__ import annotations

import json
import os
import secrets
import signal
import sqlite3
import threading
import time
from collections import Counter, deque
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from typing import Any, Optional

from api115 import (
    BatchError,
    BatchFatalError,
    CallAbortedError,
    OssMultipartClient,
    P115ApiClient,
    P115Gate,
    create_client,
)
from api115.errors import CookieUnconfirmedError
from api115.utils import RISK_PAT, extract_file_ext, is_timeout_error

from ..clouds.gdrive.api import GDriveApiError, GDriveClient, RangeGuardError
from ..clouds.gdrive.auth import GDriveAuthError
from ..clouds.net.proxy import ProxyError
from ..clouds.registry import CloudRegistry
from ..core.config import HubConfig, load_config
from ..core.db import connect, fs_ops_add, transaction
from ..core.locks import AccountLockBusyError, acquire_lock_with_wait
from .budget import ByteRateLimiter, TransferBudget
from .dao import rapid_job_get, rapid_job_recount
from .quota import QuotaLedger, resolve_master_uid
from .scanner import MAX_SCAN_DEPTH, RapidScanner, sanitize_115_name
from .telemetry import TransferTelemetry
from .transfer import StreamingUploader

LogFn = Callable[[str], None]
_FS_OPS_BATCH_COUNT = 500  # 仅作超大任务中途防崩落盘检查点（defer_emby=True），任务结束后再统一推一次 Emby
_RAPID_SINGLETON_LOCK = "hub115-gd-rapid"


def _fatal_reason(exc: Exception) -> str:
    label = "115 主账号暂不可用" if isinstance(exc, CookieUnconfirmedError) else "115 主账号登录已失效"
    return f"{label}: {exc}"


def _split_name_ext(name: str) -> tuple[str, str]:
    stem, ext = os.path.splitext(name)
    if not stem:
        return name, ""
    return stem, ext


def _make_prefixed_temp_name(prefix_tag: str, target_name: str) -> str:
    """生成保留扩展名且 <=255 字节的临时替换/备份名。"""
    tok = secrets.token_hex(4)
    prefix = f".__hub115_{prefix_tag}_{tok}_"
    stem, ext = _split_name_ext(target_name)
    cand = f"{prefix}{stem}{ext}"
    if len(cand.encode("utf-8")) <= 255:
        return cand
    return sanitize_115_name(f"{prefix}{stem[:40]}{ext}")


def _is_ambiguous_upload_error(exc: Exception) -> bool:
    """区分可能已落盘的传输/超时/未知结果异常与确定性业务错误（P1-7）。"""
    if isinstance(exc, (OSError, TimeoutError)):
        return True
    if is_timeout_error(exc):
        return True
    s = str(exc)
    return any(k in s for k in ("已停止盲目重试", "超时", "timeout", "timed out", "连接中断", "RemoteDisconnected", "ConnectionReset", "EOF"))


class _DirMeta:
    __slots__ = ("rel_dir", "parent_rel", "name", "cid", "parent_cid", "created_by_job", "fresh_in_proc", "hit", "logged")

    def __init__(
        self,
        *,
        rel_dir: str,
        parent_rel: str,
        name: str,
        cid: str,
        parent_cid: str,
        created_by_job: bool,
        fresh_in_proc: bool = False,
        hit: int = 0,
        logged: bool = False,
    ):
        self.rel_dir = rel_dir
        self.parent_rel = parent_rel
        self.name = name
        self.cid = cid
        self.parent_cid = parent_cid
        self.created_by_job = bool(created_by_job)
        self.fresh_in_proc = bool(fresh_in_proc)
        self.hit = int(hit)
        self.logged = bool(logged)


class RapidEngine:
    """单个秒传任务（job_id）的完整执行器（互斥 + 扫描 + 多线程秒传 + Emby 联动 + 空目录清理）。"""

    def __init__(self, cfg: HubConfig, job_id: int, *, logger: Optional[LogFn] = None):
        self._cfg = cfg
        self._job_id = int(job_id)
        self._logger = logger

        self._db_lock = threading.Lock()
        self._meta_lock = threading.Lock()
        self._a_thread_lock = threading.Lock()
        # 严格锁序：_fs_flush_lock -> _fs_lock -> _meta_lock，确保目录事件绝不晚于其子文件落库（P1-4）
        self._fs_flush_lock = threading.Lock()
        self._fs_lock = threading.Lock()

        self._stop_event = threading.Event()
        self._sigterm_received = False
        self._abort_state: Optional[tuple[str, int, str]] = None  # (target_state, cooldown_until, reason)
        self._tls = threading.local()

        self._dir_locks: dict[str, threading.Lock] = {}
        self._rel_to_dir: dict[str, _DirMeta] = {}
        self._subdir_cache: dict[str, dict[str, str]] = {}
        self._dir_file_index: dict[str, dict[str, dict[str, Any]]] = {}

        self._fs_pending_items: list[dict[str, Any]] = []
        self._fs_file_hits = 0
        self._fs_last_flush = time.monotonic()
        self._fs_emby_deferred = False

        self._conn: Optional[sqlite3.Connection] = None
        self._api: Optional[P115ApiClient] = None
        self._gate: Optional[P115Gate] = None
        self._gd: Optional[GDriveClient] = None
        self._uid: str = ""
        self._controlled: bool = False
        self._target_mappings: list[str] = []
        self._dst_cid: str = "0"
        self._conflict: str = "replace"
        self._clean_empty: bool = True
        self._transfer_mode: str = "rapid_only"  # rapid_only | rapid_then_upload
        self._sync_mode: str = "copy"            # copy | sync
        self._dir_mode: str = "keep_root"
        self._file_filter: str = "all"
        self._rule_id: Optional[int] = None
        self._media_exts = cfg.filters.video_exts | cfg.subtitles.exts
        self._quota: Optional[QuotaLedger] = None
        self._budget: Optional[TransferBudget] = None
        self._rate_lim: Optional[ByteRateLimiter] = None
        self._oss: Optional[OssMultipartClient] = None
        self._telemetry: Optional[TransferTelemetry] = None
        self._uploader: Optional[StreamingUploader] = None
        self._upload_pool: Optional[ThreadPoolExecutor] = None
        self._cfg_mtime_ns: int = 0
        self._last_lim_sig: tuple[Any, ...] = ()
        self._upload_futs_lock = threading.Lock()
        self._upload_futs: set[Any] = set()
        self._sync_live_files: dict[tuple[str, str], dict[str, Any]] = {}
        self._sync_dup_dirs: set[str] = set()
        self._sync_live_dirs: dict[str, _DirMeta] = {}
        self._sync_snapshot_from_sqlite: bool = False
        self._sync_tree: tuple[dict[str, list[tuple[str, str]]], Counter[str]] = ({}, Counter())
        self._sync_consumed_fids: set[str] = set()
        self._scan_incomplete: str = ""
        self._sync_stats: dict[str, Any] = {
            "moved": 0,
            "renamed": 0,
            "pruned_files": 0,
            "pruned_dirs": 0,
            "prune_held": "",
        }

    def _log(self, msg: str) -> None:
        if self._logger:
            self._logger(msg)

    def _get_dir_lock(self, key: str) -> threading.Lock:
        with self._meta_lock:
            lk = self._dir_locks.get(key)
            if lk is None:
                lk = threading.Lock()
                self._dir_locks[key] = lk
            return lk

    def _read_control(self) -> str:
        # P1-5: 收到 SIGTERM 时仍先读取库内 control，避免将用户的 cancel 指令误判为 pause
        if self._conn is not None:
            try:
                with self._db_lock:
                    row = self._conn.execute("SELECT control FROM rapid_jobs WHERE id = ?", (self._job_id,)).fetchone()
                db_ctrl = str(row["control"] or "") if row is not None else "cancel"
                if db_ctrl == "cancel":
                    return "cancel"
                if self._sigterm_received:
                    return "pause"
                if self._stop_event.is_set() and self._abort_state is not None:
                    return "abort"
                return db_ctrl
            except Exception:
                pass
        if self._sigterm_received:
            return "pause"
        if self._stop_event.is_set() and self._abort_state is not None:
            return "abort"
        return ""

    def _trigger_abort(self, target_state: str, reason: str, *, cooldown_until: int = 0) -> None:
        with self._meta_lock:
            if self._abort_state is None:
                self._abort_state = (target_state, int(cooldown_until), str(reason or "")[:400])
        self._stop_event.set()

    def _halt_if_risk(self, server_msg: str = "") -> bool:
        pause = getattr(self._gate, "pause", None)
        if not getattr(pause, "hits", 0):
            if not RISK_PAT.search(server_msg):
                return False
            pause.hit(self._gate.risk_pause_seconds)  # 补记到闸门，之后的请求照样拦下
        from ..backup.transfer_engine import _RISK_COOLDOWN_SEC  # 避免 backup <-> rapid 循环导入

        detail = getattr(pause, "reason", "") or server_msg
        self._trigger_abort(
            "queued",
            f"115 风控/限流，已停止请求，{_RISK_COOLDOWN_SEC // 3600} 小时后自动续传（暂停后点「继续」可提前重试）；"
            f"待传条目已保留{f': {detail}' if detail else ''}",
            cooldown_until=int(time.time()) + _RISK_COOLDOWN_SEC,
        )
        return True

    def _should_abort_115(self) -> bool:
        if getattr(self._tls, "replacing", False):
            return False
        if self._halt_if_risk():
            return True
        return not getattr(self._tls, "cancelling", False) and self._read_control() in ("pause", "cancel")

    @contextmanager
    def _exempt_115(self, flag: str) -> Iterator[None]:
        """replacing：新文件已传上去，改名删旧要做完；cancelling：终止后的清理照做，风控仍拦。"""
        setattr(self._tls, flag, True)
        try:
            yield
        finally:
            setattr(self._tls, flag, False)

    def _run_115_phase(self, fn: Callable[[], Any]) -> None:
        try:
            fn()
        except Exception as exc:
            if not (self._halt_if_risk() or isinstance(exc, CallAbortedError)):
                raise

    def _wait_out_risk_cooldown(self, conn: sqlite3.Connection) -> bool:
        """别的任务刚命中风控时，本任务跟着排队，不去碰 115。"""
        with self._db_lock, transaction(conn):
            until = conn.execute(
                "SELECT MAX(cooldown_until) FROM rapid_jobs WHERE id<>? AND state='queued' AND wait_reason='risk' AND cooldown_until>?",
                (self._job_id, int(time.time())),
            ).fetchone()[0]
            if not until:
                return False
            conn.execute(
                "UPDATE rapid_jobs SET state='queued', wait_reason='risk_hold', cooldown_until=?, control='', pid=NULL, error=? WHERE id=?",
                (until, "其他任务刚命中 115 风控，等冷却结束后自动执行", self._job_id),
            )
        self._log(f"[hub115-rapid] 任务 #{self._job_id} 风控冷却中，延后执行")
        return True

    @contextmanager
    def _account_lock_if_controlled(self) -> Iterator[None]:
        """受控目录写操作前短暂获取账号锁 A（进程内互斥 + 跨进程 3s 锁），永不跨越 GD Range 网络读取。"""
        if not self._controlled or not self._uid:
            yield
            return
        with self._a_thread_lock:
            proc_lock = acquire_lock_with_wait(
                self._uid,
                wait_seconds=3.0,
                busy_exc_cls=AccountLockBusyError,
                label="115 账号锁",
                logger=None,
            )
            try:
                yield
            finally:
                try:
                    proc_lock.__exit__(None, None, None)
                except Exception:
                    pass

    def _run_with_sync_wait(self, fn: Callable[[], Any]) -> Any:
        """若账号锁 A 被全量同步占用，自动切为 waiting_sync 并每 15s 重试一次，期间实时响应暂停/终止。"""
        while True:
            try:
                return fn()
            except AccountLockBusyError:
                assert self._conn is not None
                with self._db_lock, transaction(self._conn):
                    self._conn.execute(
                        "UPDATE rapid_jobs SET state = 'waiting_sync', heartbeat_at = ? WHERE id = ? AND state = 'running'",
                        (int(time.time()), self._job_id),
                    )
                for _ in range(15):
                    if self._stop_event.is_set() or self._read_control() in ("pause", "cancel"):
                        raise AccountLockBusyError("等待全量同步期间收到暂停/终止指令")
                    time.sleep(1.0)
                with self._db_lock, transaction(self._conn):
                    self._conn.execute(
                        "UPDATE rapid_jobs SET state = 'running', heartbeat_at = ? WHERE id = ? AND state = 'waiting_sync'",
                        (int(time.time()), self._job_id),
                    )

    def _load_existing_dir_meta(self) -> None:
        """从数据库加载断点续跑前已建好的目录映射（fresh_in_proc=False，首次访问时须列一次目录避免重复秒传，P1-3）。"""
        assert self._conn is not None
        with self._db_lock:
            rows = self._conn.execute(
                "SELECT rel_dir, cid, created_by_job, hit, logged FROM rapid_job_dirs "
                "WHERE job_id = ? AND cid <> ''",
                (self._job_id,),
            ).fetchall()
        self._rel_to_dir[""] = _DirMeta(
            rel_dir="",
            parent_rel="",
            name="",
            cid=self._dst_cid,
            parent_cid="",
            created_by_job=False,
            fresh_in_proc=False,
            hit=1,
            logged=True,
        )
        for r in rows:
            rel = str(r["rel_dir"] or "")
            if not rel:
                continue
            parent_rel = rel.rsplit("/", 1)[0] if "/" in rel else ""
            name = rel.rsplit("/", 1)[-1]
            self._rel_to_dir[rel] = _DirMeta(
                rel_dir=rel,
                parent_rel=parent_rel,
                name=name,
                cid=str(r["cid"]),
                parent_cid="",
                created_by_job=bool(r["created_by_job"]),
                fresh_in_proc=False,
                hit=int(r["hit"] or 0),
                logged=bool(r["logged"]),
            )
        for dm in self._rel_to_dir.values():
            if dm.rel_dir and not dm.parent_cid:
                p = self._rel_to_dir.get(dm.parent_rel)
                dm.parent_cid = p.cid if p is not None else self._dst_cid

    def _ensure_dir_chain(self, rel_dir: str) -> _DirMeta:
        """按需逐级创建 115 目标目录（F4），记录每一级的 cid、created_by_job 与 fresh_in_proc。"""
        rel = str(rel_dir or "").strip("/")
        with self._meta_lock:
            hit = self._rel_to_dir.get(rel)
            if hit is not None:
                return hit

        assert self._api is not None and self._conn is not None
        parts = [p for p in rel.split("/") if p]
        cur_rel = ""
        cur_meta = self._rel_to_dir[""]

        for seg in parts:
            next_rel = f"{cur_rel}/{seg}" if cur_rel else seg
            dlk = self._get_dir_lock(f"mkdir:{next_rel}")
            with dlk:
                with self._meta_lock:
                    existing = self._rel_to_dir.get(next_rel)
                if existing is not None:
                    cur_rel = next_rel
                    cur_meta = existing
                    continue

                parent_cid = cur_meta.cid
                found_cid = ""
                if not (cur_meta.created_by_job and cur_meta.fresh_in_proc):
                    sub_lk = self._get_dir_lock(f"subdirs:{parent_cid}")
                    with sub_lk:
                        subdirs = self._subdir_cache.get(parent_cid)
                        if subdirs is None:
                            children = self._api.list_dir_children(parent_cid, dirs_only=True, require_complete=True)
                            subdirs = {str(c["name"]).casefold(): str(c["id"]) for c in children if c.get("is_dir") and c.get("id")}
                            self._subdir_cache[parent_cid] = subdirs
                        found_cid = subdirs.get(seg.casefold(), "")

                if found_cid:
                    dm = _DirMeta(
                        rel_dir=next_rel,
                        parent_rel=cur_rel,
                        name=seg,
                        cid=found_cid,
                        parent_cid=parent_cid,
                        created_by_job=False,
                        fresh_in_proc=False,
                    )
                else:
                    def _do_mkdir() -> tuple[str, bool]:
                        with self._account_lock_if_controlled():
                            return self._api.create_dir(seg, pid=parent_cid)

                    made_cid, created = self._run_with_sync_wait(_do_mkdir)
                    new_cid = str(made_cid)
                    dm = _DirMeta(
                        rel_dir=next_rel,
                        parent_rel=cur_rel,
                        name=seg,
                        cid=new_cid,
                        parent_cid=parent_cid,
                        created_by_job=created or not self._api.has_open,
                        fresh_in_proc=created,
                    )
                    with self._meta_lock:
                        if parent_cid in self._subdir_cache:
                            self._subdir_cache[parent_cid][seg.casefold()] = new_cid

                with self._meta_lock:
                    self._rel_to_dir[next_rel] = dm
                with self._db_lock, transaction(self._conn):
                    updated = self._conn.execute(
                        "UPDATE rapid_job_dirs SET cid = ?, created_by_job = ? WHERE job_id = ? AND rel_dir = ?",
                        (dm.cid, 1 if dm.created_by_job else 0, self._job_id, next_rel),
                    ).rowcount
                    if updated == 0:
                        self._conn.execute(
                            "INSERT OR IGNORE INTO rapid_job_dirs(job_id, gd_folder_id, parent_gd_id, rel_dir, depth, scan_state, cid, created_by_job) "
                            "VALUES (?, ?, '', ?, ?, 'done', ?, ?)",
                            (self._job_id, f"__seg__:{next_rel}", next_rel, next_rel.count("/") + 1, dm.cid, 1 if dm.created_by_job else 0),
                        )
                cur_rel = next_rel
                cur_meta = dm

        return cur_meta

    def _get_file_index(self, dm: _DirMeta) -> dict[str, dict[str, Any]]:
        """获取目标目录现有文件索引；仅本进程新建的空目录免列举，续跑恢复目录须首次列一次防重复（P1-3）。"""
        with self._meta_lock:
            idx = self._dir_file_index.get(dm.cid)
            if idx is not None:
                return idx
        dlk = self._get_dir_lock(f"idx:{dm.cid}")
        with dlk:
            with self._meta_lock:
                idx = self._dir_file_index.get(dm.cid)
                if idx is not None:
                    return idx
            if dm.created_by_job and dm.fresh_in_proc:
                fresh: dict[str, dict[str, Any]] = {}
            else:
                assert self._api is not None
                children = self._api.list_dir_children(dm.cid, dirs_only=False, require_complete=True)
                fresh = {}
                for it in children:
                    if it.get("is_dir"):
                        continue
                    nm = str(it.get("name") or "")
                    if not nm:
                        continue
                    fresh[nm.casefold()] = {
                        "fid": str(it.get("id") or ""),
                        "sha1": str(it.get("sha1") or "").strip().upper(),
                        "size": int(it.get("size") or 0),
                        "name": nm,
                        "pickcode": str(it.get("pickcode") or ""),
                        "by_job": False,
                    }
            with self._meta_lock:
                self._dir_file_index[dm.cid] = fresh
            return fresh

    def _record_hit_and_enqueue(
        self,
        rel_dir: str,
        *,
        file_item: Optional[dict[str, Any]] = None,
        replaced_old: Optional[dict[str, Any]] = None,
    ) -> None:
        """
        在单一 _fs_lock -> _meta_lock 临界区内原子完成：
          1) 沿祖先链累加目录 hit；
          2) 将首次有命中的 job 新建目录标记 logged=True 并按父先子后直接追加至 _fs_pending_items；
          3) 追加 replaced_old(delete) 与 file_item(upload)。
        彻底消除并发线程间的「文件事件早于父目录事件入库」乱序问题（P1-4）。
        """
        chain_db: list[tuple[int, int, str]] = []
        should_flush = False
        with self._fs_lock:
            new_dirs: list[dict[str, Any]] = []
            with self._meta_lock:
                chain: list[_DirMeta] = []
                cur = str(rel_dir or "").strip("/")
                while cur:
                    dm = self._rel_to_dir.get(cur)
                    if dm is None:
                        break
                    chain.append(dm)
                    cur = dm.parent_rel
                chain.reverse()
                for dm in chain:
                    dm.hit += 1
                    if self._controlled and dm.created_by_job and not dm.logged:
                        dm.logged = True
                        new_dirs.append(
                            {
                                "kind": "dir",
                                "is_dir": True,
                                "fid": dm.cid,
                                "pid": dm.parent_cid,
                                "new_pid": dm.parent_cid,
                                "name": dm.name,
                                "new_name": dm.name,
                            }
                        )
                    chain_db.append((dm.hit, 1 if dm.logged else 0, dm.rel_dir))
            if self._controlled:
                if new_dirs:
                    self._fs_pending_items.extend(new_dirs)
                if replaced_old is not None:
                    self._fs_pending_items.append(replaced_old)
                if file_item is not None:
                    self._fs_pending_items.append(file_item)
                    self._fs_file_hits += 1
                if self._fs_file_hits >= _FS_OPS_BATCH_COUNT:
                    should_flush = True

        if chain_db:
            assert self._conn is not None
            with self._db_lock, transaction(self._conn):
                for hit_v, log_v, r_dir in chain_db:
                    self._conn.execute(
                        "UPDATE rapid_job_dirs SET hit = ?, logged = ? WHERE job_id = ? AND rel_dir = ?",
                        (hit_v, log_v, self._job_id, r_dir),
                    )
        if should_flush:
            self._flush_fs_ops(defer_emby=True, bump_seq=False)

    def _flush_fs_ops(
        self,
        *,
        defer_emby: bool = True,
        flush_all_emby: bool = False,
        bump_seq: bool = False,
    ) -> bool:
        """串行化刷盘至 fs_ops，确保先取出的批次严格先落库（P1-4）；任务中途默认暂缓 Emby 推送，任务结束再统一合并推一次。"""
        if not self._controlled or self._conn is None:
            return False
        with self._fs_flush_lock:
            with self._fs_lock:
                if not self._fs_pending_items:
                    return False
                batch = list(self._fs_pending_items)
                self._fs_pending_items.clear()
                self._fs_file_hits = 0
                self._fs_last_flush = time.monotonic()

            payload: dict[str, Any] = {
                "target_mappings": list(self._target_mappings),
                "job_id": self._job_id,
                "items": batch,
            }
            if defer_emby:
                payload["defer_emby"] = True
            if flush_all_emby:
                payload["flush_all_emby"] = True
            try:
                with self._db_lock:
                    fs_ops_add(
                        self._conn,
                        op="upload",
                        uid=self._uid,
                        payload=payload,
                        cloud_state="done",
                        cloud_detail={"job_id": self._job_id, "count": len(batch)},
                        local_state="queued",
                    )
                    if bump_seq:
                        with transaction(self._conn):
                            self._conn.execute(
                                "UPDATE rapid_jobs SET fs_ops_seq = fs_ops_seq + 1 WHERE id = ?",
                                (self._job_id,),
                            )
                if defer_emby:
                    self._fs_emby_deferred = True
                return True
            except Exception as exc:
                # 落库失败放回队头，防止整批事件静默丢失
                with self._fs_lock:
                    self._fs_pending_items = batch + self._fs_pending_items
                self._log(f"[hub115-rapid] 写入 Emby 联动批次失败（已回退待重试）: {exc}")
                return False

    def _finalize_fs_ops(self) -> None:
        """任务状态收敛后（done/paused/cancelled/queued/failed）统一落盘剩余变更并触发一次合并 Emby 刷新。"""
        if not self._controlled or self._conn is None:
            return
        flushed = self._flush_fs_ops(defer_emby=False, flush_all_emby=True, bump_seq=True)
        if flushed:
            self._fs_emby_deferred = False
            return
        if not self._fs_emby_deferred:
            return
        try:
            with self._db_lock:
                fs_ops_add(
                    self._conn,
                    op="emby_flush",
                    uid=self._uid,
                    payload={
                        "target_mappings": list(self._target_mappings),
                        "job_id": self._job_id,
                        "flush_all_emby": True,
                        "items": [],
                    },
                    cloud_state="done",
                    cloud_detail={"job_id": self._job_id, "emby_flush": True},
                    local_state="queued",
                )
                with transaction(self._conn):
                    self._conn.execute(
                        "UPDATE rapid_jobs SET fs_ops_seq = fs_ops_seq + 1 WHERE id = ?",
                        (self._job_id,),
                    )
            self._fs_emby_deferred = False
        except Exception as exc:
            self._log(f"[hub115-rapid] 写入任务结束 Emby 统一刷新信号失败: {exc}")

    def _reconcile_uncertain(
        self,
        dst_cid: str,
        target_name: str,
        sha1: str,
    ) -> tuple[str, Optional[dict[str, str]]]:
        """F3 对账：区分 ('found', info) / ('absent', None) / ('error', None)，绝不把列目录失败误判为未落盘（P1-7）。"""
        assert self._api is not None
        try:
            children = self._api.list_dir_children(dst_cid, dirs_only=False, require_complete=True)
        except Exception as exc:
            self._log(f"[hub115-rapid] uncertain 对账列目录失败 (cid={dst_cid}): {exc}")
            return "error", None
        tk = target_name.casefold()
        for it in children:
            if it.get("is_dir"):
                continue
            if str(it.get("sha1") or "").strip().upper() == sha1 and str(it.get("name") or "").casefold() == tk:
                return "found", {
                    "file_id": str(it.get("id") or ""),
                    "pickcode": str(it.get("pickcode") or ""),
                }
        return "absent", None

    def _make_gd_range_fn(self, gd_id: str, item_name: str) -> Callable[[str], bytes]:
        assert self._gd is not None
        gd = self._gd

        def _read_range(sign_check: str) -> bytes:
            parts = str(sign_check or "").strip().split("-")
            if len(parts) != 2:
                raise RangeGuardError(f"115 返回非法 sign_check: {sign_check!r}")
            s = int(parts[0])
            e = int(parts[1])
            data = gd.read_range(gd_id, s, e)
            self._log(f"[hub115-rapid] 校验区间读取 {item_name}: bytes={s}-{e} ({len(data)} B)")
            return data

        return _read_range

    def _swap_replace_file(
        self,
        *,
        old_fid: str,
        old_name: str,
        new_fid: str,
        tmp_name: str,
        target_name: str,
        keep_new_on_step1_fail: bool = False,
    ) -> tuple[bool, str]:
        with self._exempt_115("replacing"):
            return self._swap_replaced_file(
                old_fid=old_fid,
                old_name=old_name,
                new_fid=new_fid,
                tmp_name=tmp_name,
                target_name=target_name,
                keep_new_on_step1_fail=keep_new_on_step1_fail,
            )

    def _swap_replaced_file(
        self,
        *,
        old_fid: str,
        old_name: str,
        new_fid: str,
        tmp_name: str,
        target_name: str,
        keep_new_on_step1_fail: bool = False,
    ) -> tuple[bool, str]:
        """
        三步无损替换（P1-1）：
          1) 将 115 旧文件改名为临时备份名 bak_name（此时若失败旧文件原封不动）；
          2) 将已秒传成功的新文件从 tmp_name 改名为正式 target_name（若失败立即将旧文件从 bak_name 滚回 old_name）；
          3) 删除已改名为 bak_name 的旧文件（若仅此步失败，新文件已正确就位，记录警告即可）。
        AccountLockBusyError 向上透传，绝不吞掉。
        """
        assert self._api is not None
        if not new_fid:
            return False, "秒传返回缺少新文件 ID，已中止替换以保护 115 原文件"
        if not old_fid:
            # 无旧 fid 可删，仅将新文件改回正式名
            def _only_ren() -> None:
                assert self._api is not None
                with self._account_lock_if_controlled():
                    if tmp_name != target_name:
                        self._api.batch_rename([(new_fid, target_name)], old_names={new_fid: tmp_name}, allow_ext_change=True)

            self._run_with_sync_wait(_only_ren)
            return True, "已秒传完成"

        bak_name = _make_prefixed_temp_name("bak", old_name)

        # Step 1: 旧文件改备份名
        try:
            def _step1() -> None:
                assert self._api is not None
                with self._account_lock_if_controlled():
                    self._api.batch_rename([(old_fid, bak_name)], old_names={old_fid: old_name}, allow_ext_change=True)

            self._run_with_sync_wait(_step1)
        except AccountLockBusyError:
            raise
        except Exception as exc:
            # 旧文件完好无损；纯秒传清理临时新文件，实体上传保留新文件以免浪费 24h 上传配额（P1-12）
            if not keep_new_on_step1_fail and not self._halt_if_risk():
                try:
                    with self._account_lock_if_controlled():
                        self._api.batch_delete([new_fid])
                except Exception:
                    pass
                return False, f"替换阶段重命名旧文件失败（已保留 115 原文件）: {str(exc)[:140]}"
            return False, f"替换阶段重命名旧文件失败（已保留原文件及新上传临时文件 {tmp_name}，防浪费配额）: {str(exc)[:140]}"

        # Step 2: 新文件改正式名（失败则回滚旧文件）
        try:
            def _step2() -> None:
                assert self._api is not None
                with self._account_lock_if_controlled():
                    if tmp_name != target_name:
                        self._api.batch_rename([(new_fid, target_name)], old_names={new_fid: tmp_name}, allow_ext_change=True)

            self._run_with_sync_wait(_step2)
        except AccountLockBusyError:
            # 尽力滚回旧文件后再抛中断
            try:
                self._api.batch_rename([(old_fid, old_name)], old_names={old_fid: bak_name}, allow_ext_change=True)
            except Exception:
                pass
            raise
        except Exception as exc:
            try:
                with self._account_lock_if_controlled():
                    self._api.batch_rename([(old_fid, old_name)], old_names={old_fid: bak_name}, allow_ext_change=True)
            except Exception as rb_exc:
                self._log(f"[hub115-rapid] 严重警告: 回滚旧文件 {bak_name} -> {old_name} 失败: {rb_exc}")
                return False, f"替换中断：旧文件暂名 {bak_name}，新文件暂名 {tmp_name}，均未删除: {str(exc)[:100]}"
            return False, f"替换阶段新文件改名失败（已回滚恢复旧文件）: {str(exc)[:140]}"

        # Step 3: 删除旧文件备份（允许旧文件已被外部删除的幂等情形）
        try:
            def _step3() -> None:
                assert self._api is not None
                with self._account_lock_if_controlled():
                    self._api.batch_delete([old_fid])

            self._run_with_sync_wait(_step3)
            return True, "已秒传并覆盖 115 同名旧文件"
        except AccountLockBusyError:
            raise
        except Exception as exc:
            self._log(f"[hub115-rapid] 警告: 新文件 {target_name} 已就位，但清理备份旧文件 {bak_name} 失败: {exc}")
            return True, f"已覆盖成功（备份 {bak_name} 清理失败，可手动删除）"

    def _process_one_item(self, item: dict[str, Any]) -> None:
        if self._stop_event.is_set():
            return
        ctrl = self._read_control()
        if ctrl in ("pause", "cancel"):
            self._stop_event.set()
            return

        assert self._api is not None and self._conn is not None
        item_id = int(item["id"])
        gd_id = str(item["gd_id"])
        rel_dir = str(item["rel_dir"] or "")
        orig_name = str(item["name"])
        size = int(item["size"] or 0)
        sha1 = str(item["sha1"] or "").strip().upper()

        with self._db_lock, transaction(self._conn):
            self._conn.execute(
                "UPDATE rapid_jobs SET current_name = ?, heartbeat_at = ? WHERE id = ?",
                (orig_name, int(time.time()), self._job_id),
            )

        try:
            dm = self._ensure_dir_chain(rel_dir)
            file_index = self._get_file_index(dm)
        except (AccountLockBusyError, CallAbortedError):
            return
        except BatchFatalError as exc:
            self._trigger_abort("paused", _fatal_reason(exc))
            return
        except Exception as exc:
            err_s = str(exc)
            if self._halt_if_risk(err_s):
                return
            self._save_item_result(item_id, state="failed", reason=f"准备目标目录失败: {err_s[:200]}", dst_cid="")
            return

        # 冲突检查与目标名决策（同任务内重名绝不互删；每个占位携带独立 token 防并发误删，P1-2）
        target_name = orig_name
        replacing_old: Optional[dict[str, Any]] = None
        upload_name = orig_name
        tok = object()
        idx_lock = self._get_dir_lock(f"idx:{dm.cid}")

        def _alloc_renamed(base_name: str) -> str:
            stem, ext = _split_name_ext(base_name)
            k = 2
            while True:
                cand = sanitize_115_name(f"{stem} ({k}){ext}")
                if cand.casefold() not in file_index:
                    return cand
                k += 1

        with idx_lock:
            existing = file_index.get(orig_name.casefold())
            if existing is not None:
                is_same_sha1 = bool(sha1 and existing.get("sha1") == sha1)
                is_pending = bool(existing.get("pending"))
                is_by_job = bool(existing.get("by_job"))
                if is_same_sha1 and not is_pending:
                    self._record_hit_and_enqueue(rel_dir)
                    self._save_item_result(
                        item_id,
                        state="exists",
                        reason="目标目录已存在同名同 SHA-1 文件（跳过）",
                        fid=str(existing.get("fid") or ""),
                        pickcode=str(existing.get("pickcode") or ""),
                        dst_cid=dm.cid,
                    )
                    return
                if is_by_job or is_pending:
                    # 本任务自身同目录重名（如 GD 同名文件或展平模式），自动退回改名，绝不删除本任务刚秒传的文件
                    cand = _alloc_renamed(orig_name)
                    target_name = cand
                    upload_name = cand
                    file_index[cand.casefold()] = {
                        "fid": "", "sha1": sha1, "size": size, "name": cand,
                        "pending": True, "by_job": True, "_tok": tok,
                    }
                elif self._conflict == "skip":
                    self._save_item_result(
                        item_id,
                        state="conflict",
                        reason="目标目录已存在同名不同内容文件（已跳过）",
                        dst_cid=dm.cid,
                    )
                    return
                elif self._conflict == "rename":
                    cand = _alloc_renamed(orig_name)
                    target_name = cand
                    upload_name = cand
                    file_index[cand.casefold()] = {
                        "fid": "", "sha1": sha1, "size": size, "name": cand,
                        "pending": True, "by_job": True, "_tok": tok,
                    }
                else:
                    # replace（谷歌为主默认策略）：先以临时名验证秒传，命中后再三步无损替换
                    replacing_old = dict(existing)
                    upload_name = _make_prefixed_temp_name("rep", orig_name)
                    file_index[orig_name.casefold()] = {
                        **existing, "pending": True, "by_job": True, "_tok": tok,
                    }
            else:
                file_index[orig_name.casefold()] = {
                    "fid": "", "sha1": sha1, "size": size, "name": orig_name,
                    "pending": True, "by_job": True, "_tok": tok,
                }

        range_fn = self._make_gd_range_fn(gd_id, orig_name)
        res: Optional[dict[str, Any]] = None
        reconciled = False

        for attempt in range(2):
            try:
                def _do_rapid() -> dict[str, Any]:
                    assert self._api is not None
                    return self._api.rapid_upload(
                        filename=upload_name,
                        sha1=sha1,
                        filesize=size,
                        pid=dm.cid,
                        read_range_fn=range_fn,
                        round_context_fn=self._account_lock_if_controlled if self._controlled else None,
                    )

                res = self._run_with_sync_wait(_do_rapid)
                break
            except (AccountLockBusyError, CallAbortedError):
                self._release_placeholder(idx_lock, file_index, target_name, tok, replacing_old)
                return
            except GDriveAuthError as exc:
                self._release_placeholder(idx_lock, file_index, target_name, tok, replacing_old)
                if exc.invalid_grant:
                    self._trigger_abort("paused", f"Google 授权已失效: {exc}")
                else:
                    self._save_item_result(item_id, state="failed", reason=f"GD 认证错误: {str(exc)[:200]}", dst_cid=dm.cid)
                return
            except (RangeGuardError, GDriveApiError) as exc:
                self._release_placeholder(idx_lock, file_index, target_name, tok, replacing_old)
                self._save_item_result(item_id, state="failed", reason=str(exc)[:220], dst_cid=dm.cid)
                return
            except ProxyError as exc:
                self._release_placeholder(idx_lock, file_index, target_name, tok, replacing_old)
                self._save_item_result(item_id, state="failed", reason=f"代理错误: {str(exc)[:200]}", dst_cid=dm.cid)
                return
            except BatchFatalError as exc:
                self._release_placeholder(idx_lock, file_index, target_name, tok, replacing_old)
                self._trigger_abort("paused", _fatal_reason(exc))
                return
            except Exception as exc:
                err_s = str(exc)
                if self._halt_if_risk(err_s):
                    self._release_placeholder(idx_lock, file_index, target_name, tok, replacing_old)
                    return
                if not _is_ambiguous_upload_error(exc):
                    # 确定性失败直接标 failed，不做无效对账与重发（P1-7）
                    self._release_placeholder(idx_lock, file_index, target_name, tok, replacing_old)
                    self._save_item_result(item_id, state="failed", reason=f"秒传请求失败: {err_s[:200]}", dst_cid=dm.cid)
                    return

                # F3: 传输/写超时导致结果不明 -> 标记 uncertain 并列举目标目录核实是否已落地
                self._save_item_result(item_id, state="uncertain", reason=f"网络异常对账中: {err_s[:160]}", dst_cid=dm.cid)
                rec_status, found = self._reconcile_uncertain(dm.cid, upload_name, sha1)
                if rec_status == "found" and found is not None and found.get("file_id"):
                    res = {
                        "status": 2,
                        "reuse": True,
                        "file_id": found["file_id"],
                        "pickcode": found["pickcode"],
                    }
                    reconciled = True
                    break
                if rec_status == "error":
                    # 无法确认云端是否已落盘，保持 uncertain 绝不盲目重发制造重复文件
                    self._release_placeholder(idx_lock, file_index, target_name, tok, replacing_old)
                    self._save_item_result(item_id, state="uncertain", reason=f"对账查目录失败，请稍后重试核对: {err_s[:150]}", dst_cid=dm.cid)
                    return
                if attempt == 0 and not self._stop_event.is_set():
                    time.sleep(1.2)
                    continue
                self._release_placeholder(idx_lock, file_index, target_name, tok, replacing_old)
                self._save_item_result(item_id, state="failed", reason=f"秒传请求失败: {err_s[:200]}", dst_cid=dm.cid)
                return

        if res is None:
            self._release_placeholder(idx_lock, file_index, target_name, tok, replacing_old)
            return

        status = int(res.get("status") or 0)
        if status == 2 and (res.get("reuse") or res.get("file_id") or res.get("pickcode")):
            new_fid = str(res.get("file_id") or "").strip()
            new_pc = str(res.get("pickcode") or "").strip()
            if not new_fid:
                r_st, found = self._reconcile_uncertain(dm.cid, upload_name, sha1)
                if r_st == "found" and found:
                    new_fid = found["file_id"]
                    new_pc = new_pc or found["pickcode"]
                elif replacing_old is not None and self._should_abort_115():
                    self._release_placeholder(idx_lock, file_index, target_name, tok, replacing_old)
                    return

            replaced_ev: Optional[dict[str, Any]] = None
            reason_msg = "网络对账确认命中" if reconciled else ""

            if replacing_old is not None:
                old_fid = str(replacing_old.get("fid") or "").strip()
                old_name = str(replacing_old.get("name") or orig_name)
                try:
                    swap_ok, swap_msg = self._swap_replace_file(
                        old_fid=old_fid,
                        old_name=old_name,
                        new_fid=new_fid,
                        tmp_name=upload_name,
                        target_name=target_name,
                    )
                except AccountLockBusyError:
                    self._release_placeholder(idx_lock, file_index, target_name, tok, replacing_old)
                    return
                if not swap_ok:
                    self._release_placeholder(idx_lock, file_index, target_name, tok, replacing_old)
                    state = "pending" if self._halt_if_risk() else "failed"
                    self._save_item_result(item_id, state=state, reason=swap_msg, fid=new_fid, pickcode=new_pc, dst_cid=dm.cid)
                    return
                reason_msg = swap_msg
                if old_fid:
                    with self._meta_lock:
                        self._sync_consumed_fids.add(old_fid)
                    replaced_ev = {
                        "kind": "delete",
                        "is_dir": False,
                        "fid": old_fid,
                        "pid": dm.cid,
                        "name": old_name,
                    }

            with idx_lock:
                file_index[target_name.casefold()] = {
                    "fid": new_fid,
                    "sha1": sha1,
                    "size": size,
                    "name": target_name,
                    "pickcode": new_pc,
                    "by_job": True,
                    "pending": False,
                }

            self._save_item_result(
                item_id,
                state="ok",
                reason=reason_msg,
                fid=new_fid,
                pickcode=new_pc,
                dst_cid=dm.cid,
            )
            self._record_hit_and_enqueue(
                rel_dir,
                replaced_old=replaced_ev,
                file_item=(
                    {
                        "kind": "file",
                        "is_dir": False,
                        "fid": new_fid,
                        "pid": dm.cid,
                        "new_pid": dm.cid,
                        "name": target_name,
                        "new_name": target_name,
                        "sha1": sha1,
                        "size": size,
                        "pickcode": new_pc,
                    }
                    if new_fid
                    else None
                ),
            )
            return

        if status == 1:
            if self._transfer_mode == "rapid_then_upload" and self._upload_pool is not None and self._uploader is not None:
                # 实体上传兜底：保持占位不释放，直接提交给受 TransferBudget 约束的实体上传线程池
                self._save_item_result(
                    item_id,
                    state="need_upload",
                    reason="115 秒传未命中，排队等待实体分片上传",
                    dst_cid=dm.cid,
                )
                self._submit_upload_task(
                    item=item,
                    dm=dm,
                    idx_lock=idx_lock,
                    file_index=file_index,
                    target_name=target_name,
                    upload_name=upload_name,
                    tok=tok,
                    replacing_old=replacing_old,
                    init_res=res,
                )
                return
            self._release_placeholder(idx_lock, file_index, target_name, tok, replacing_old)
            miss_reason = "115 秒传未命中，已保留 115 同名旧文件" if replacing_old is not None else "115 秒传未命中（已跳过，未下载/上传）"
            self._save_item_result(item_id, state="miss", reason=miss_reason, dst_cid=dm.cid)
            return

        self._release_placeholder(idx_lock, file_index, target_name, tok, replacing_old)
        msg = str(res.get("statusmsg") or f"未知返回状态 status={status}")
        if self._halt_if_risk(msg):
            return
        self._save_item_result(item_id, state="failed", reason=msg[:220], dst_cid=dm.cid)

    @staticmethod
    def _release_placeholder(
        idx_lock: threading.Lock,
        file_index: dict[str, dict[str, Any]],
        target_name: str,
        tok: object,
        replacing_old: Optional[dict[str, Any]],
    ) -> None:
        """仅当索引条目仍属于当前线程本次写入的占位 token 时才回退，防覆盖其他线程已落盘的真实记录（P1-2）。"""
        key = target_name.casefold()
        with idx_lock:
            cur = file_index.get(key)
            if cur is None or cur.get("_tok") is not tok:
                return
            if replacing_old is not None:
                file_index[key] = replacing_old
            else:
                file_index.pop(key, None)

    def _submit_upload_task(
        self,
        *,
        item: dict[str, Any],
        dm: _DirMeta,
        idx_lock: threading.Lock,
        file_index: dict[str, dict[str, Any]],
        target_name: str,
        upload_name: str,
        tok: object,
        replacing_old: Optional[dict[str, Any]],
        init_res: Optional[dict[str, Any]] = None,
    ) -> None:
        assert self._upload_pool is not None
        fut = self._upload_pool.submit(
            self._run_one_upload,
            item=item,
            dm=dm,
            idx_lock=idx_lock,
            file_index=file_index,
            target_name=target_name,
            upload_name=upload_name,
            tok=tok,
            replacing_old=replacing_old,
            init_res=init_res,
        )
        with self._upload_futs_lock:
            self._upload_futs.add(fut)

    def _run_one_upload(
        self,
        *,
        item: dict[str, Any],
        dm: _DirMeta,
        idx_lock: threading.Lock,
        file_index: dict[str, dict[str, Any]],
        target_name: str,
        upload_name: str,
        tok: object,
        replacing_old: Optional[dict[str, Any]],
        init_res: Optional[dict[str, Any]] = None,
    ) -> None:
        """实体上传工作线程：严守 TransferBudget（<=5 文件 / <=2 通道 / <=10 总线程）与 24h 配额硬熔断。"""
        assert self._budget is not None and self._uploader is not None and self._conn is not None
        item_id = int(item["id"])
        gd_id = str(item["gd_id"])
        rel_dir = str(item["rel_dir"] or "")
        orig_name = str(item["name"])
        size = int(item["size"] or 0)
        sha1 = str(item["sha1"] or "").strip().upper()

        if not self._budget.acquire_file_base(self._stop_event):
            self._release_placeholder(idx_lock, file_index, target_name, tok, replacing_old)
            return
        try:
            if self._stop_event.is_set() or self._read_control() in ("pause", "cancel"):
                self._release_placeholder(idx_lock, file_index, target_name, tok, replacing_old)
                return
            def _finalize_uploaded_file(new_fid: str, new_pc: str, via_val: str, reason_in: str) -> None:
                replaced_ev: Optional[dict[str, Any]] = None
                reason_msg = reason_in
                if replacing_old is not None:
                    old_fid = str(replacing_old.get("fid") or "").strip()
                    old_name = str(replacing_old.get("name") or orig_name)
                    try:
                        swap_ok, swap_msg = self._swap_replace_file(
                            old_fid=old_fid,
                            old_name=old_name,
                            new_fid=new_fid,
                            tmp_name=upload_name,
                            target_name=target_name,
                            keep_new_on_step1_fail=(via_val == "upload"),
                        )
                    except AccountLockBusyError:
                        self._release_placeholder(idx_lock, file_index, target_name, tok, replacing_old)
                        return
                    if not swap_ok:
                        self._release_placeholder(idx_lock, file_index, target_name, tok, replacing_old)
                        state = "need_upload" if self._should_abort_115() else "failed"
                        self._save_item_result(item_id, state=state, reason=swap_msg, fid=new_fid, pickcode=new_pc, dst_cid=dm.cid)
                        return
                    reason_msg = f"{reason_in} · {swap_msg}"
                    if old_fid:
                        with self._meta_lock:
                            self._sync_consumed_fids.add(old_fid)
                        replaced_ev = {"kind": "delete", "is_dir": False, "fid": old_fid, "pid": dm.cid, "name": old_name}

                with idx_lock:
                    file_index[target_name.casefold()] = {
                        "fid": new_fid,
                        "sha1": sha1,
                        "size": size,
                        "name": target_name,
                        "pickcode": new_pc,
                        "by_job": True,
                        "pending": False,
                    }
                self._save_item_result(
                    item_id,
                    state="ok",
                    reason=reason_msg,
                    fid=new_fid,
                    pickcode=new_pc,
                    dst_cid=dm.cid,
                    via=via_val,
                )
                self._record_hit_and_enqueue(
                    rel_dir,
                    replaced_old=replaced_ev,
                    file_item=(
                        {
                            "kind": "file",
                            "is_dir": False,
                            "fid": new_fid,
                            "pid": dm.cid,
                            "new_pid": dm.cid,
                            "name": target_name,
                            "new_name": target_name,
                            "sha1": sha1,
                            "size": size,
                            "pickcode": new_pc,
                        }
                        if new_fid
                        else None
                    ),
                )
                self._log(f"[hub115-upload] 完成 ({via_val}): {target_name} ({size / 1e6:.1f} MB)")

            def _is_transient_cb_203(msg: str) -> bool:
                low = (msg or "").lower()
                # 仅排除明确的校验失败（如 code: 10002）；115 回调返回的 state=false 若属于服务端 curl 超时/服务异常仍应自动重试
                if "code': 10002" in low or '"code": 10002' in low or "校验文件失败" in low:
                    return False
                return (
                    "callbackfailed" in low
                    or "can not connect to your callbackurl" in low
                    or "error status : -1" in low
                    or "error status: -1" in low
                    or "timeout was reached" in low
                    or "curl exec failed" in low
                    or "服务异常" in low
                    or "系统繁忙" in low
                    or "502" in low
                    or "503" in low
                    or "504" in low
                    or "timeout" in low
                    or "timed out" in low
                    or "reset by peer" in low
                )

            cb_backoffs = (3.0, 8.0, 15.0)
            max_cb_attempts = 4 if size <= 256 * 1024 * 1024 else 1
            cur_init_res = init_res
            out = None
            for cb_attempt in range(max_cb_attempts):
                if self._stop_event.is_set() or self._read_control() in ("pause", "cancel"):
                    self._release_placeholder(idx_lock, file_index, target_name, tok, replacing_old)
                    return
                if cb_attempt == 0:
                    self._save_item_result(item_id, state="uploading", reason="GD 流式下载 + 115 OSS 分片上传中", dst_cid=dm.cid)
                else:
                    self._save_item_result(
                        item_id,
                        state="uploading",
                        reason=f"115 回调瞬断自动重试 ({cb_attempt}/{max_cb_attempts - 1})",
                        dst_cid=dm.cid,
                    )
                out = self._uploader.transfer_item(
                    item_id=item_id,
                    gd_id=gd_id,
                    upload_name=upload_name,
                    dst_cid=dm.cid,
                    size=size,
                    sha1=sha1,
                    init_res=cur_init_res,
                    display_name=orig_name,
                    rel_dir=rel_dir,
                )
                cur_init_res = None
                if out.status != "uncertain":
                    break
                # P1-11: HTTP 203/超时先对账，确认 115 是否已异步入库
                r_st, found = self._reconcile_uncertain(dm.cid, upload_name, sha1)
                if r_st == "found" and found and found.get("file_id"):
                    _finalize_uploaded_file(
                        str(found["file_id"]),
                        str(found.get("pickcode") or ""),
                        "upload",
                        "OSS 203 对账确认已入库",
                    )
                    return
                if not _is_transient_cb_203(out.reason):
                    break
                # 超大文件（>256 MiB）避免盲目重传消耗配额：等待 6s 复核一次对账即可
                if size > 256 * 1024 * 1024:
                    if self._stop_event.wait(6.0):
                        break
                    r_st2, found2 = self._reconcile_uncertain(dm.cid, upload_name, sha1)
                    if r_st2 == "found" and found2 and found2.get("file_id"):
                        _finalize_uploaded_file(
                            str(found2["file_id"]),
                            str(found2.get("pickcode") or ""),
                            "upload",
                            "OSS 203 延迟对账确认已入库",
                        )
                        return
                    break
                if cb_attempt + 1 >= max_cb_attempts:
                    break
                wait_s = cb_backoffs[min(cb_attempt, len(cb_backoffs) - 1)]
                self._log(
                    f"[hub115-upload] {orig_name} 遇到 115 回调瞬断 (203)，{wait_s:.0f}s 后第 {cb_attempt + 1}/{max_cb_attempts - 1} 次自动重试"
                )
                if self._stop_event.wait(wait_s) or self._read_control() in ("pause", "cancel"):
                    self._release_placeholder(idx_lock, file_index, target_name, tok, replacing_old)
                    self._save_item_result(item_id, state="need_upload", reason="回调重试期间任务暂停，待续传", dst_cid=dm.cid)
                    return
                # 退避后再核对一次目录，防止 115 延迟回调刚入库导致白传
                r_st3, found3 = self._reconcile_uncertain(dm.cid, upload_name, sha1)
                if r_st3 == "found" and found3 and found3.get("file_id"):
                    _finalize_uploaded_file(
                        str(found3["file_id"]),
                        str(found3.get("pickcode") or ""),
                        "upload",
                        "OSS 203 退避对账确认已入库",
                    )
                    return

            assert out is not None

            if out.status in ("uploaded", "rapid_ok"):
                new_fid = str(out.fid or "").strip()
                new_pc = str(out.pickcode or "").strip()
                if not new_fid:
                    r_st, found = self._reconcile_uncertain(dm.cid, upload_name, sha1)
                    if r_st == "found" and found:
                        new_fid = found["file_id"]
                        new_pc = new_pc or found["pickcode"]
                via_val = "upload" if out.status == "uploaded" else "rapid"
                _finalize_uploaded_file(new_fid, new_pc, via_val, out.reason)
                return

            if out.status in ("quota_deferred", "gd_quota"):
                self._release_placeholder(idx_lock, file_index, target_name, tok, replacing_old)
                self._save_item_result(
                    item_id,
                    state="quota_deferred",
                    reason=out.reason,
                    dst_cid=dm.cid,
                    defer_until=out.defer_until,
                )
                self._log(f"[hub115-upload] 配额延后: {orig_name} ({out.reason})")
                return

            if out.status == "too_large":
                self._release_placeholder(idx_lock, file_index, target_name, tok, replacing_old)
                self._save_item_result(item_id, state="too_large", reason=out.reason, dst_cid=dm.cid)
                return

            if out.status in ("paused", "cancelled"):
                self._release_placeholder(idx_lock, file_index, target_name, tok, replacing_old)
                self._save_item_result(item_id, state="need_upload", reason=out.reason, dst_cid=dm.cid)
                return

            if out.status == "uncertain":
                self._release_placeholder(idx_lock, file_index, target_name, tok, replacing_old)
                self._save_item_result(item_id, state="uncertain", reason=out.reason, dst_cid=dm.cid)
                return

            self._release_placeholder(idx_lock, file_index, target_name, tok, replacing_old)
            stopped = self._should_abort_115()  # 上传器把被拦下的请求也报成 failed
            self._save_item_result(item_id, state="need_upload" if stopped else "failed", reason=out.reason, dst_cid=dm.cid)
        except GDriveAuthError as exc:
            self._release_placeholder(idx_lock, file_index, target_name, tok, replacing_old)
            if exc.invalid_grant:
                self._trigger_abort("paused", f"Google 授权已失效: {exc}")
            else:
                self._save_item_result(item_id, state="failed", reason=f"GD 认证失败: {exc}", dst_cid=dm.cid)
        except BatchFatalError as exc:
            self._release_placeholder(idx_lock, file_index, target_name, tok, replacing_old)
            self._trigger_abort("paused", _fatal_reason(exc))
        except Exception as exc:
            self._release_placeholder(idx_lock, file_index, target_name, tok, replacing_old)
            state = "need_upload" if self._should_abort_115() else "failed"
            self._save_item_result(item_id, state=state, reason=f"实体上传异常: {str(exc)[:200]}", dst_cid=dm.cid)
        finally:
            self._budget.release_file_base()

    def _save_item_result(
        self,
        item_id: int,
        *,
        state: str,
        reason: str = "",
        fid: str = "",
        pickcode: str = "",
        dst_cid: str = "",
        via: str = "",
        defer_until: int = 0,
    ) -> None:
        """增量更新明细与 rapid_jobs 计数（O(1) 主键更新，避免万级条目每文件跑全表 GROUP BY 拖慢写锁）。"""
        assert self._conn is not None
        now = int(time.time())
        col_map = {
            "ok": "n_ok",
            "exists": "n_exists",
            "miss": "n_miss",
            "no_sha1": "n_no_sha1",
            "filtered": "n_filtered",
            "skipped": "n_filtered",
            "conflict": "n_conflict",
            "failed": "n_failed",
            "too_large": "n_failed",
            "quota_deferred": "n_deferred",
            "need_upload": "n_deferred",
            "uploading": "n_deferred",
        }
        with self._db_lock, transaction(self._conn):
            prev = self._conn.execute(
                "SELECT state, via, size FROM rapid_job_items WHERE id = ?",
                (int(item_id),),
            ).fetchone()
            self._conn.execute(
                "UPDATE rapid_job_items SET state = ?, reason = ?, fid = ?, pickcode = ?, dst_cid = ?, "
                "via = CASE WHEN ? <> '' THEN ? ELSE via END, "
                "defer_until = ?, attempts = attempts + 1, updated_at = ? WHERE id = ?",
                (state, reason[:300], fid, pickcode, dst_cid, via, via, int(defer_until or 0), now, int(item_id)),
            )
            if prev is not None:
                old_st = str(prev["state"] or "")
                old_via = str(prev["via"] or "")
                eff_via = via or old_via
                sz = int(prev["size"] or 0)
                if old_st != state or (state == "ok" and eff_via != old_via):
                    old_col = col_map.get(old_st)
                    new_col = col_map.get(state)
                    sets: list[str] = []
                    vals: list[Any] = []
                    if old_col and old_col != new_col:
                        sets.append(f"{old_col} = MAX(0, {old_col} - 1)")
                    if new_col and new_col != old_col:
                        sets.append(f"{new_col} = {new_col} + 1")
                    if old_st == "ok" and state != "ok":
                        sets.append("bytes_ok = MAX(0, bytes_ok - ?)")
                        vals.append(sz)
                    elif old_st != "ok" and state == "ok":
                        sets.append("bytes_ok = bytes_ok + ?")
                        vals.append(sz)
                    if state == "ok" and eff_via == "upload" and not (old_st == "ok" and old_via == "upload"):
                        sets.append("n_uploaded = n_uploaded + 1")
                        sets.append("bytes_uploaded = bytes_uploaded + ?")
                        vals.append(sz)
                    elif old_st == "ok" and old_via == "upload" and not (state == "ok" and eff_via == "upload"):
                        sets.append("n_uploaded = MAX(0, n_uploaded - 1)")
                        sets.append("bytes_uploaded = MAX(0, bytes_uploaded - ?)")
                        vals.append(sz)
                    if sets:
                        vals.append(self._job_id)
                        self._conn.execute(f"UPDATE rapid_jobs SET {', '.join(sets)} WHERE id = ?", vals)

    def _cleanup_empty_dirs(self) -> int:
        """
        清理任务新建（created_by_job=1）且整棵子树 hit==0 的 115 空目录：
          - 仅收集最顶层空子树（子目录随父空目录一并删除），复核为空后合并 1 次 batch_delete(200/批)，
            彻底避免逐个调用 fs_delete_open 触发 115 并发删除锁 code=990019！
        """
        if not self._clean_empty or self._api is None or self._halt_if_risk():
            return 0
        # P1-9: 空目录保护集合与镜像删除守卫完全一致，覆盖所有待续传/延后/失败/不确定条目，防删除后重试失联
        protected_rels: set[str] = set()
        if self._conn is not None:
            with self._db_lock:
                def_rows = self._conn.execute(
                    "SELECT DISTINCT rel_dir FROM rapid_job_items "
                    "WHERE job_id = ? AND state IN ('need_upload','uploading','quota_deferred','failed','too_large','uncertain')",
                    (self._job_id,),
                ).fetchall()
            for r in def_rows:
                cur = str(r["rel_dir"] or "").strip("/")
                while cur:
                    protected_rels.add(cur)
                    cur = cur.rsplit("/", 1)[0] if "/" in cur else ""

        with self._meta_lock:
            candidates = [
                dm for dm in self._rel_to_dir.values()
                if dm.rel_dir and dm.created_by_job and dm.hit <= 0 and dm.cid and dm.rel_dir not in protected_rels
            ]
        if not candidates:
            return 0
        # 由深到浅逐层核验整棵子树均无文件（绝不只查 limit=1，避免同级或子目录存在外部新文件时误删，Issue #16b）
        candidates.sort(key=lambda d: (d.rel_dir.count("/"), len(d.rel_dir)), reverse=True)
        confirmed_empty_rels: set[str] = set()
        confirmed_empty_cids: set[str] = set()  # 子项按 ID 核对：115 允许同名子目录，按名称会认错
        confirmed_by_rel: dict[str, _DirMeta] = {}
        for dm in candidates:
            try:
                page = self._api.list_dir_page(dm.cid, limit=200)
                cnt = int(page.get("count") or 0)
                sub_items = list(page.get("items") or [])
                if cnt == 0 and not sub_items:
                    confirmed_empty_cids.add(dm.cid)
                    confirmed_empty_rels.add(dm.rel_dir)
                    confirmed_by_rel[dm.rel_dir] = dm
                    continue
                # 若 count 大于本页返回数（说明有未列出的子项）则不能假定为空，直接保守跳过
                if cnt > len(sub_items):
                    continue
                if sub_items and all(it.get("is_dir") and str(it.get("id") or "") in confirmed_empty_cids for it in sub_items):
                    confirmed_empty_cids.add(dm.cid)
                    confirmed_empty_rels.add(dm.rel_dir)
                    confirmed_by_rel[dm.rel_dir] = dm
            except CallAbortedError:
                return 0
            except Exception as exc:
                self._log(f"[hub115-rapid] 检查空目录 {dm.rel_dir} 跳过: {exc}")

        # 仅删除已确认整棵子树均为空的最顶层目录
        confirmed_cids = [
            dm.cid for rel, dm in confirmed_by_rel.items()
            if dm.parent_rel not in confirmed_empty_rels
        ]

        if not confirmed_cids:
            return 0
        try:
            def _do_clean() -> dict[str, Any]:
                assert self._api is not None
                with self._account_lock_if_controlled():
                    return self._api.batch_delete(confirmed_cids, chunk_size=200)

            res = self._run_with_sync_wait(_do_clean)
            deleted = len(res.get("deleted_fids") or [])
        except Exception as exc:
            self._log(f"[hub115-rapid] 批量清理空目录异常: {exc}")
            deleted = 0
        if deleted > 0:
            self._log(f"[hub115-rapid] 任务 #{self._job_id} 已批量清理 {deleted} 个因未命中产生的空目录")
        return deleted

    def _maybe_hot_reload_limits(self) -> None:
        """检测 config.json 修改时间，2 秒内无感热更新同时上传数/通道/总连接/限速/24h 配额。"""
        cfg_p = getattr(self._cfg, "config_path", None)
        if not cfg_p or not cfg_p.is_file():
            return
        try:
            mt = cfg_p.stat().st_mtime_ns
        except OSError:
            return
        if self._cfg_mtime_ns == 0:
            self._cfg_mtime_ns = mt
            return
        if mt == self._cfg_mtime_ns:
            return
        self._cfg_mtime_ns = mt
        try:
            new_cfg = load_config(cfg_p)
            bk = new_cfg.backup
            sig = (bk.max_files, bk.lanes_per_file, bk.max_threads, bk.bwlimit_mbps, bk.daily_limit_bytes, bk.window_slack_min)
            if sig == self._last_lim_sig:
                return
            self._last_lim_sig = sig
            self._cfg = new_cfg
            if self._budget is not None:
                self._budget.update_limits(
                    max_files=bk.max_files,
                    lanes_per_file=bk.lanes_per_file,
                    max_threads=bk.max_threads,
                )
            if self._rate_lim is not None:
                self._rate_lim.set_mbps(bk.bwlimit_mbps)
            if self._quota is not None:
                self._quota.update_limits(
                    daily_limit_bytes=bk.daily_limit_bytes,
                    window_slack_min=bk.window_slack_min,
                )
            self._log(
                f"[hub115-upload] 检测到资源限制更新，已实时热生效: 并发文件={bk.max_files}/10 | "
                f"单文件顺序通道=1 | OSS连接上限={bk.max_threads} | "
                f"限速={'不限' if bk.bwlimit_mbps <= 0 else f'{bk.bwlimit_mbps}MB/s'} | "
                f"24h上限={bk.daily_limit_bytes / 1e9:.0f}GB"
            )
        except Exception as exc:
            self._log(f"[hub115-upload] 热重载配置忽略异常: {exc}")

    def _start_heartbeat(self, stop_ev: threading.Event) -> threading.Thread:
        def _hb() -> None:
            tick = 0
            while not stop_ev.wait(2.0):
                if self._conn is None:
                    break
                tick += 1
                self._maybe_hot_reload_limits()
                if tick % 2 != 0:
                    continue
                try:
                    with self._db_lock, transaction(self._conn):
                        self._conn.execute(
                            "UPDATE rapid_jobs SET heartbeat_at = ? WHERE id = ?",
                            (int(time.time()), self._job_id),
                        )
                    if self._quota is not None:
                        with self._db_lock:
                            self._quota.heartbeat_reservations(self._conn)
                except Exception:
                    pass

        t = threading.Thread(target=_hb, name=f"hub115-rapid-hb-{self._job_id}", daemon=True)
        t.start()
        return t

    def _save_sync_stats(self) -> None:
        """将镜像同步统计（复用/清理/熔断说明）持久化到 rapid_jobs.options_json['_sync_stats']。"""
        assert self._conn is not None
        with self._db_lock, transaction(self._conn):
            row = self._conn.execute("SELECT options_json FROM rapid_jobs WHERE id = ?", (self._job_id,)).fetchone()
            if row is None:
                return
            try:
                opts = json.loads(row["options_json"] or "{}")
                if not isinstance(opts, dict):
                    opts = {}
            except Exception:
                opts = {}
            opts["_sync_stats"] = dict(self._sync_stats)
            self._conn.execute(
                "UPDATE rapid_jobs SET options_json = ? WHERE id = ?",
                (json.dumps(opts, ensure_ascii=False), self._job_id),
            )

    def _is_managed_file(self, rel_dir: str, ent: Mapping[str, Any]) -> bool:
        if self._file_filter == "media" and extract_file_ext(ent["name"]).lower() not in self._media_exts:
            return False
        return not self._filter.excludes(rel_dir, ent["name"], ent["size"], ent.get("mtime"))

    def _collect_prune_scopes(self) -> set[str]:
        """计算镜像同步允许操作/清理的相对目录边界：contents/flatten 覆盖整个 dst_cid；keep_root 严格限于所选顶层目录内。"""
        if self._dir_mode in ("contents", "flatten"):
            return {""}
        assert self._conn is not None
        with self._db_lock:
            rows = self._conn.execute(
                "SELECT DISTINCT rel_dir FROM rapid_job_dirs WHERE job_id = ? AND depth = 0 AND rel_dir <> ''",
                (self._job_id,),
            ).fetchall()
        return {str(r["rel_dir"]).strip("/").casefold() for r in rows if str(r["rel_dir"] or "").strip("/")}

    @staticmethod
    def _in_prune_scope(rel_dir_cf: str, scopes: set[str]) -> bool:
        if "" in scopes:
            return True
        if not scopes:
            return False
        for s in scopes:
            if rel_dir_cf == s or rel_dir_cf.startswith(s + "/"):
                return True
        return False

    def _load_emby_sqlite_snapshot(self) -> Optional[tuple[list[dict[str, Any]], list[dict[str, Any]]]]:
        """当目标属于已启用 Emby 映射且已有本地实时基线时，0 次 115 API 直接从 SQLite 构建完整子树快照。"""
        if not self._controlled or not self._dst_cid or self._dst_cid == "0":
            return None
        assert self._conn is not None
        with self._db_lock:
            m_row = self._conn.execute(
                "SELECT id FROM mappings WHERE cloud_cid = ? LIMIT 1",
                (self._dst_cid,),
            ).fetchone()
            mapping_id = int(m_row["id"]) if m_row is not None else 0
            if not mapping_id:
                d_row = self._conn.execute(
                    "SELECT mapping_id FROM master_dirs WHERE cid = ? LIMIT 1",
                    (self._dst_cid,),
                ).fetchone()
                if d_row is not None:
                    mapping_id = int(d_row["mapping_id"])
            if not mapping_id:
                return None

            dir_rows = self._conn.execute(
                "SELECT cid, parent_cid, name FROM master_dirs WHERE mapping_id = ?",
                (mapping_id,),
            ).fetchall()
            file_rows = self._conn.execute(
                "SELECT fid, parent_cid, pickcode, sha1, size, name, mtime FROM master_files "
                "WHERE mapping_id = ? AND state IN ('synced','legacy')",
                (mapping_id,),
            ).fetchall()

        if not dir_rows and not file_rows:
            return None
        flat_dirs = [
            {"id": str(r["cid"]), "parent_id": str(r["parent_cid"]), "name": str(r["name"])}
            for r in dir_rows
        ]
        flat_files = [
            {
                "id": str(r["fid"]),
                "parent_id": str(r["parent_cid"]),
                "pickcode": str(r["pickcode"] or ""),
                "sha1": str(r["sha1"] or "").strip().upper(),
                "size": int(r["size"] or 0),
                "name": str(r["name"]),
                "mtime": int(r["mtime"] or 0),
            }
            for r in file_rows
        ]
        return flat_dirs, flat_files

    def _prediff_mirror_sync(self) -> None:
        """
        镜像同步模式（sync_mode='sync'）阶段 1.5：
          1) 目标位于已启用 Emby 映射且（仅视频+字幕 或 映射规模 >5,000 文件）时，直接 0-API 读取本地实时 SQLite 基线；
             否则调用 api115 高倍效 list_dirs_flat(5,000/页) + list_files_flat(1,150/页) 一次性拉平 115 目标全树；
          2) 同路径同 SHA-1 文件一次性批量标 exists（0 秒传）；
          3) GD 上重命名或移动的文件，若 115 多余文件中存在相同 40 位 SHA-1，直接使用 batch_move(50,000/批) +
             batch_rename(1,000/批) 原位复用，零秒传开销且 Emby 保留 MediaInfo；
          4) 将完整快照注入引擎内存索引，阶段二对已存在目录 0 次额外 list_dir_children。
        """
        assert self._conn is not None and self._api is not None
        if not self._dst_cid or self._dst_cid == "0":
            self._sync_stats["prune_held"] = "禁止对 115 根目录执行镜像同步"
            self._save_sync_stats()
            return
        t0 = time.monotonic()
        with self._db_lock, transaction(self._conn):
            self._conn.execute(
                "UPDATE rapid_jobs SET current_name = ?, heartbeat_at = ? WHERE id = ?",
                ("加载 115 目标目录全量索引并比对…", int(time.time()), self._job_id),
            )

        with self._db_lock:
            if self._conn.execute(
                "SELECT 1 FROM rapid_job_dirs WHERE job_id = ? AND depth >= ? LIMIT 1", (self._job_id, MAX_SCAN_DEPTH)
            ).fetchone():
                self._scan_incomplete = f"GD 源目录达到 {MAX_SCAN_DEPTH} 层上限，更深的内容没有扫描"

        self._sync_snapshot_from_sqlite = False
        flat_dirs: list[dict[str, Any]] = []
        flat_files: list[dict[str, Any]] = []
        snap_src = "云端平铺快照"

        partial = False
        emby_snap = self._load_emby_sqlite_snapshot() if self._controlled else None
        if emby_snap is not None and (self._file_filter == "media" or len(emby_snap[1]) > 5000):
            flat_dirs, flat_files = emby_snap
            self._sync_snapshot_from_sqlite = True
            snap_src = "Emby 本地索引 (0 API)"
        else:
            info = self._api.get_item_info(self._dst_cid)
            fcnt = int(info.get("file_count") or 0)
            dcnt = int(info.get("folder_count") or 0)
            partial = fcnt == 0 and dcnt == 0
            flat_dirs = self._api.list_dirs_flat(self._dst_cid) if dcnt > 0 else []
            flat_files, _, reported = self._api.list_files_flat(self._dst_cid) if fcnt > 0 else ([], [], 0)
            if reported > len(flat_files) or (fcnt > 0 and reported == 0):
                partial = True
                self._scan_incomplete = f"115 目标平铺文件不完整（实得 {len(flat_files)} / 报告 {reported}）"

        children_by_p: dict[str, list[tuple[str, str]]] = {}
        for d in flat_dirs:
            did_s = str(d.get("id") or "").strip()
            pid_s = str(d.get("parent_id") or "").strip()
            nm_s = str(d.get("name") or "").strip()
            if did_s and nm_s:
                children_by_p.setdefault(pid_s, []).append((did_s, nm_s))

        cid_to_rel: dict[str, str] = {self._dst_cid: ""}
        rel_to_dm: dict[str, _DirMeta] = {}
        sub_cache: dict[str, dict[str, str]] = {self._dst_cid: {}}
        file_idx: dict[str, dict[str, dict[str, Any]]] = {self._dst_cid: {}}
        live_dirs_cf: dict[str, _DirMeta] = {}
        scopes = self._collect_prune_scopes()

        bfs = [self._dst_cid]
        bi = 0
        while bi < len(bfs):
            pc = bfs[bi]
            bi += 1
            prel = cid_to_rel[pc]
            smap = sub_cache.setdefault(pc, {})
            for cc, cname in children_by_p.get(pc, ()):
                smap[cname.casefold()] = cc
                if cc not in cid_to_rel:
                    crel = f"{prel}/{cname}" if prel else cname
                    cid_to_rel[cc] = crel
                    dm = _DirMeta(
                        rel_dir=crel,
                        parent_rel=prel,
                        name=cname,
                        cid=cc,
                        parent_cid=pc,
                        created_by_job=False,
                        fresh_in_proc=False,
                    )
                    rel_to_dm[crel] = dm
                    if crel.casefold() in live_dirs_cf and crel.casefold() in scopes:
                        self._scan_incomplete = f"115 目标端有多个同名或只差大小写的「{crel}」，分不清哪个是外层目录"
                    live_dirs_cf[crel.casefold()] = dm
                    sub_cache.setdefault(cc, {})
                    file_idx.setdefault(cc, {})
                    bfs.append(cc)

        live_files: dict[tuple[str, str], dict[str, Any]] = {}
        dup_dirs_cf: set[str] = set()
        for f in flat_files:
            pcid = str(f.get("parent_id") or "").strip()
            rdir = cid_to_rel.get(pcid)
            if rdir is None:
                if not self._sync_snapshot_from_sqlite:  # 本地索引快照可能含目标目录之外的文件
                    partial = True
                    self._scan_incomplete = "115 目标目录列表不完整（有文件找不到父目录）"
                continue
            nm = str(f.get("name") or "")
            if not nm:
                continue
            ent = {
                "fid": str(f.get("id") or ""),
                "pid": pcid,
                "rel_dir": rdir,
                "sha1": str(f.get("sha1") or "").strip().upper(),
                "size": int(f.get("size") or 0),
                "name": nm,
                "pickcode": str(f.get("pickcode") or ""),
                "mtime": int(f.get("mtime") or 0),
                "by_job": False,
            }
            file_idx.setdefault(pcid, {})[nm.casefold()] = ent
            lkey = (rdir.casefold(), nm.casefold())
            prev_lf = live_files.get(lkey)
            if prev_lf is not None and str(prev_lf.get("fid") or "") != ent["fid"]:
                cur_d = rdir.casefold()
                while cur_d:
                    dup_dirs_cf.add(cur_d)
                    cur_d = cur_d.rsplit("/", 1)[0] if "/" in cur_d else ""
            live_files[lkey] = ent

        self._sync_tree = (children_by_p, Counter(str(f.get("parent_id") or "").strip() for f in flat_files))
        self._sync_live_files = live_files
        self._sync_dup_dirs = dup_dirs_cf
        self._sync_live_dirs = live_dirs_cf
        if partial:  # 缺项的缓存会让阶段二把漏掉的文件当作不存在而重复上传，改为逐目录列举
            rel_to_dm, sub_cache, file_idx = {}, {}, {}
        with self._meta_lock:
            for rk, dmv in rel_to_dm.items():
                self._rel_to_dir.setdefault(rk, dmv)
            for pk, smv in sub_cache.items():
                self._subdir_cache[pk] = smv
            # 若快照来自本地 Emby SQLite 且过滤模式为全部文件（含 nfo/图片），不预封 _dir_file_index，
            # 仅对真正需要写入非媒体文件的目录按需实时列一次，防漏检已存在的 nfo/图片
            if (not self._sync_snapshot_from_sqlite) or self._file_filter == "media":
                for ck, fiv in file_idx.items():
                    self._dir_file_index[ck] = fiv

        # 加载全部 GD 清单，先批量跳过完全一致项
        with self._db_lock:
            all_items = self._conn.execute(
                "SELECT id, rel_dir, name, sha1, size, state FROM rapid_job_items WHERE job_id = ?",
                (self._job_id,),
            ).fetchall()

        gd_expected_paths: set[tuple[str, str]] = set()
        pending_items: list[dict[str, Any]] = []
        for r in all_items:
            st_r = str(r["state"])
            gd_expected_paths.add((str(r["rel_dir"] or "").strip("/").casefold(), str(r["name"]).casefold()))
            if st_r == "pending":
                pending_items.append(dict(r))

        exact_hits: list[tuple[str, str, str, int, int]] = []
        exact_ids: set[int] = set()
        now_ts = int(time.time())
        for it in pending_items:
            sha1_u = str(it["sha1"] or "").strip().upper()
            if len(sha1_u) != 40:
                continue
            key = (str(it["rel_dir"] or "").strip("/").casefold(), str(it["name"]).casefold())
            lf = live_files.get(key)
            if lf is not None and lf["sha1"] == sha1_u:
                iid = int(it["id"])
                exact_ids.add(iid)
                exact_hits.append((lf["fid"], lf["pickcode"], lf["pid"], now_ts, iid))

        if exact_hits:
            with self._db_lock, transaction(self._conn):
                self._conn.executemany(
                    "UPDATE rapid_job_items SET state = 'exists', "
                    "reason = '镜像同步对比：115 目标已完全一致（跳过）', "
                    "fid = ?, pickcode = ?, dst_cid = ?, updated_at = ? WHERE id = ?",
                    exact_hits,
                )
                rapid_job_recount(self._conn, self._job_id, in_tx=True)

        # Step B: 批量移动 / 批量改名复用 115 多余同 SHA-1 文件（充分利用 batch_move 50,000/批 + batch_rename 1,000/批）
        rem_pending = [it for it in pending_items if int(it["id"]) not in exact_ids]
        surplus_by_sha1: dict[str, deque[dict[str, Any]]] = {}
        for (r_cf, n_cf), lf in live_files.items():
            if (r_cf, n_cf) in gd_expected_paths:
                continue
            if not self._in_prune_scope(r_cf, scopes):
                continue
            if not self._is_managed_file(r_cf, lf):
                continue
            if len(lf["sha1"]) == 40 and lf["fid"]:
                surplus_by_sha1.setdefault(lf["sha1"], deque()).append(lf)

        move_groups: dict[str, list[tuple[dict[str, Any], dict[str, Any], _DirMeta]]] = {}
        pure_renames: list[tuple[dict[str, Any], dict[str, Any], _DirMeta]] = []
        planned_move_names: dict[str, set[str]] = {}

        if rem_pending and surplus_by_sha1 and not self._scan_incomplete and self._read_control() not in ("pause", "cancel"):
            for it in rem_pending:
                sha1_u = str(it["sha1"] or "").strip().upper()
                dq = surplus_by_sha1.get(sha1_u)
                if not dq:
                    continue
                rel_d = str(it["rel_dir"] or "").strip("/")
                t_key = (rel_d.casefold(), str(it["name"]).casefold())
                # 若目标路径当前已有同名不同内容文件，交由阶段二 replace 流程处理
                if t_key in live_files:
                    continue
                try:
                    dst_dm = self._ensure_dir_chain(rel_d)
                except Exception:
                    continue
                src_f = dq[0]
                src_pid = str(src_f["pid"])
                dst_idx = self._dir_file_index.setdefault(dst_dm.cid, {})
                dst_planned = planned_move_names.setdefault(dst_dm.cid, set())
                if src_pid == dst_dm.cid:
                    if str(it["name"]).casefold() in dst_idx or str(it["name"]).casefold() in dst_planned:
                        continue
                    dq.popleft()
                    dst_planned.add(str(it["name"]).casefold())
                    pure_renames.append((it, src_f, dst_dm))
                else:
                    # 移动时先以原名进入目标目录，检查目标目录无原名冲突且目标名无冲突
                    old_ncf = str(src_f["name"]).casefold()
                    new_ncf = str(it["name"]).casefold()
                    if old_ncf in dst_idx or old_ncf in dst_planned or new_ncf in dst_idx or new_ncf in dst_planned:
                        continue
                    dq.popleft()
                    dst_planned.add(old_ncf)
                    dst_planned.add(new_ncf)
                    move_groups.setdefault(dst_dm.cid, []).append((it, src_f, dst_dm))

        # 执行批量移动（每目标目录 1 次 batch_move，最多 50,000/批）
        post_move_renames: list[tuple[dict[str, Any], dict[str, Any], _DirMeta]] = list(pure_renames)
        reused_done: list[tuple[dict[str, Any], dict[str, Any], _DirMeta, str]] = []
        fs_move_items: list[dict[str, Any]] = []
        fs_rename_items: list[dict[str, Any]] = []

        for dst_cid_g, entries in move_groups.items():
            fids_g = [e[1]["fid"] for e in entries]
            try:
                def _do_bm() -> dict[str, Any]:
                    assert self._api is not None
                    with self._account_lock_if_controlled():
                        return self._api.batch_move(fids_g, dst_cid_g, check_conflict=True)

                bm_res = self._run_with_sync_wait(_do_bm)
                moved_set = set(str(x) for x in (bm_res.get("moved_fids") or []))
            except Exception as exc:
                self._sync_tree[1].subtract(str(e[1]["pid"]) for e in entries)  # 结果不明按已移走计
                self._log(f"[hub115-rapid] 批量移动复用跳过 (dst={dst_cid_g}): {exc}")
                continue
            for it, src_f, dst_dm in entries:
                if src_f["fid"] not in moved_set:
                    continue
                self._sync_stats["moved"] += 1
                self._sync_consumed_fids.add(src_f["fid"])
                old_pid = str(src_f["pid"])
                self._sync_tree[1][old_pid] -= 1  # 删目录前按移动后的文件数核对
                with self._meta_lock:
                    old_idx = self._dir_file_index.get(old_pid)
                    if old_idx:
                        old_idx.pop(str(src_f["name"]).casefold(), None)
                    self._dir_file_index.setdefault(dst_dm.cid, {})[str(src_f["name"]).casefold()] = {
                        **src_f, "pid": dst_dm.cid, "by_job": True,
                    }
                fs_move_items.append(
                    {
                        "is_dir": False,
                        "fid": src_f["fid"],
                        "pid": old_pid,
                        "new_pid": dst_dm.cid,
                        "name": src_f["name"],
                        "sha1": src_f["sha1"],
                        "size": src_f["size"],
                        "pickcode": src_f["pickcode"],
                    }
                )
                if str(src_f["name"]) != str(it["name"]):
                    post_move_renames.append((it, {**src_f, "pid": dst_dm.cid}, dst_dm))
                else:
                    reused_done.append((it, src_f, dst_dm, "镜像同步：115 批量移动复用（0 秒传）"))

        # 执行批量改名（>=5 自动走 Cookie fs_rename 1,000/批，<5 走 OpenAPI）
        if post_move_renames:
            ren_pairs = [(e[1]["fid"], str(e[0]["name"])) for e in post_move_renames]
            old_names_map = {e[1]["fid"]: str(e[1]["name"]) for e in post_move_renames}
            try:
                def _do_br() -> dict[str, Any]:
                    assert self._api is not None
                    with self._account_lock_if_controlled():
                        return self._api.batch_rename(ren_pairs, old_names=old_names_map, allow_ext_change=True)

                br_res = self._run_with_sync_wait(_do_br)
                renamed_set = set(str(x) for x in (br_res.get("renamed_fids") or []))
            except Exception as exc:
                self._log(f"[hub115-rapid] 批量改名复用异常: {exc}")
                renamed_set = set()
            for it, src_f, dst_dm in post_move_renames:
                if src_f["fid"] not in renamed_set:
                    continue
                self._sync_stats["renamed"] += 1
                self._sync_consumed_fids.add(src_f["fid"])
                with self._meta_lock:
                    didx = self._dir_file_index.setdefault(dst_dm.cid, {})
                    didx.pop(str(src_f["name"]).casefold(), None)
                    didx[str(it["name"]).casefold()] = {
                        **src_f, "name": str(it["name"]), "pid": dst_dm.cid, "by_job": True,
                    }
                fs_rename_items.append(
                    {
                        "is_dir": False,
                        "fid": src_f["fid"],
                        "pid": dst_dm.cid,
                        "name": src_f["name"],
                        "new_name": str(it["name"]),
                        "sha1": src_f["sha1"],
                        "size": src_f["size"],
                        "pickcode": src_f["pickcode"],
                    }
                )
                reused_done.append((it, src_f, dst_dm, "镜像同步：115 批量移动/改名复用（0 秒传）"))

        if reused_done:
            now_r = int(time.time())
            upd_rows = [
                (reason_s, src_f["fid"], src_f["pickcode"], dst_dm.cid, now_r, int(it["id"]))
                for it, src_f, dst_dm, reason_s in reused_done
            ]
            with self._db_lock, transaction(self._conn):
                self._conn.executemany(
                    "UPDATE rapid_job_items SET state = 'exists', reason = ?, fid = ?, pickcode = ?, dst_cid = ?, updated_at = ? WHERE id = ?",
                    upd_rows,
                )
                rapid_job_recount(self._conn, self._job_id, in_tx=True)

            # 同步目录命中计数并先落新建目录事件，再按序发 move / rename 到 fs_ops（暂缓 Emby 刷新，任务结束后统一推）
            for it, _sf, _dm, _rs in reused_done:
                self._record_hit_and_enqueue(str(it["rel_dir"] or ""))
            self._flush_fs_ops(defer_emby=True, bump_seq=False)

            if self._controlled:
                if fs_move_items:
                    with self._db_lock:
                        fs_ops_add(
                            self._conn,
                            op="move",
                            uid=self._uid,
                            payload={
                                "target_mappings": list(self._target_mappings),
                                "job_id": self._job_id,
                                "defer_emby": True,
                                "items": fs_move_items,
                            },
                            cloud_state="done",
                            local_state="queued",
                        )
                    self._fs_emby_deferred = True
                if fs_rename_items:
                    with self._db_lock:
                        fs_ops_add(
                            self._conn,
                            op="rename",
                            uid=self._uid,
                            payload={
                                "target_mappings": list(self._target_mappings),
                                "job_id": self._job_id,
                                "defer_emby": True,
                                "items": fs_rename_items,
                            },
                            cloud_state="done",
                            local_state="queued",
                        )
                    self._fs_emby_deferred = True

        self._save_sync_stats()
        self._log(
            f"[hub115-rapid] 任务 #{self._job_id} 镜像预对比完成 [{snap_src}] ({time.monotonic() - t0:.2f}s): "
            f"115 目标 {len(flat_dirs)} 目录 / {len(flat_files)} 文件 | "
            f"完全一致跳过 {len(exact_hits)} | 批量移动复用 {self._sync_stats['moved']} | "
            f"批量改名复用 {self._sync_stats['renamed']} | 剩余待秒传 {len(rem_pending) - len(reused_done)}"
        )

    def _delete_in_chunks(self, ids: list[str], deleted: set[str]) -> None:
        """逐批记下已删 ID，中途停下时已删的部分仍能通知本地。"""

        def _do() -> None:
            assert self._api is not None
            with self._account_lock_if_controlled():
                for i in range(0, len(ids), 200):
                    res = self._api.batch_delete(ids[i : i + 200], chunk_size=200)
                    deleted.update(str(x) for x in (res.get("deleted_fids") or []))

        self._run_with_sync_wait(_do)

    def _mirror_prune_surplus(self) -> None:
        """
        镜像同步阶段三（rclone sync 删除阶段）：
          - 严格安全守卫：仅当 GD 源非空、且无任何 failed / uncertain 项时执行；
          - 批量删除（batch_delete 200/批）115 目标中源目录已不存在的多余文件与空目录；
          - 同步写入 fs_ops(op='delete', confirm_local=...) 立即清理本地 STRM 并通知 Emby。
        """
        if self._sync_mode != "sync" or not self._dst_cid or self._dst_cid == "0":
            return
        assert self._conn is not None and self._api is not None
        t0 = time.monotonic()
        if self._scan_incomplete:
            self._sync_stats["prune_held"] = f"安全保护：{self._scan_incomplete}，已暂缓镜像清理防误删"
            self._save_sync_stats()
            self._log(f"[hub115-rapid] {self._sync_stats['prune_held']}")
            return

        with self._db_lock:
            row_st = self._conn.execute(
                "SELECT COUNT(*) AS tot, "
                "SUM(CASE WHEN state IN ('failed','too_large') THEN 1 ELSE 0 END) AS nf, "
                "SUM(CASE WHEN state = 'uncertain' THEN 1 ELSE 0 END) AS nu, "
                "SUM(CASE WHEN state IN ('need_upload','uploading','quota_deferred') THEN 1 ELSE 0 END) AS nd "
                "FROM rapid_job_items WHERE job_id = ?",
                (self._job_id,),
            ).fetchone()
            tot_gd = int(row_st["tot"] or 0)
            nf = int(row_st["nf"] or 0)
            nu = int(row_st["nu"] or 0)
            nd = int(row_st["nd"] or 0)

        if tot_gd == 0 and self._sync_live_files:
            msg = "安全熔断：Google Drive 源目录为 0 个文件，已拒绝清空 115 目标目录"
            self._sync_stats["prune_held"] = msg
            self._save_sync_stats()
            self._log(f"[hub115-rapid] {msg}")
            return

        if nf > 0 or nu > 0 or nd > 0:
            parts_w = []
            if nd > 0:
                parts_w.append(f"{nd} 个待上传/配额延后")
            if nf > 0:
                parts_w.append(f"{nf} 个失败")
            if nu > 0:
                parts_w.append(f"{nu} 个待核对")
            msg = f"安全保护：存在 {'、'.join(parts_w)} 项，整条规则已暂缓镜像删除防缺片（待全部传完后自动清理）"
            self._sync_stats["prune_held"] = msg
            self._save_sync_stats()
            self._log(f"[hub115-rapid] {msg}")
            return

        scopes = self._collect_prune_scopes()
        if not scopes:
            return

        with self._db_lock:
            item_rows = self._conn.execute(
                "SELECT rel_dir, name, state FROM rapid_job_items WHERE job_id = ?",
                (self._job_id,),
            ).fetchall()
            dir_rows = self._conn.execute(
                "SELECT rel_dir FROM rapid_job_dirs WHERE job_id = ? AND rel_dir <> ''",
                (self._job_id,),
            ).fetchall()

        gd_expected_paths: set[tuple[str, str]] = set()
        gd_expected_dirs: set[str] = {""}
        for r in item_rows:
            rdir_cf = str(r["rel_dir"] or "").strip("/").casefold()
            gd_expected_paths.add((rdir_cf, str(r["name"]).casefold()))
            if str(r["state"]) in ("filtered", "skipped"):
                continue
            # 记录文件所有祖先目录为期望存在
            cur = rdir_cf
            while cur:
                gd_expected_dirs.add(cur)
                cur = cur.rsplit("/", 1)[0] if "/" in cur else ""
        # 注：若开启 clean_empty_dirs，不保留仅含 miss 文件的空目录；仅保留含有效文件或未清理的目录
        if not self._clean_empty:
            for dr in dir_rows:
                cur = str(dr["rel_dir"] or "").strip("/").casefold()
                while cur:
                    gd_expected_dirs.add(cur)
                    cur = cur.rsplit("/", 1)[0] if "/" in cur else ""

        # 受保护的已启用 Emby 映射根 CID（绝不允许删除映射根自身）
        protected_cids: set[str] = set()
        with self._db_lock:
            for mr in self._conn.execute("SELECT cloud_cid FROM mappings WHERE cloud_cid <> ''").fetchall():
                protected_cids.add(str(mr["cloud_cid"]))

        surplus_files: list[dict[str, Any]] = []
        kept_dirs_cf: set[str] = set(gd_expected_dirs) | set(self._sync_dup_dirs)

        for (r_cf, n_cf), lf in self._sync_live_files.items():
            fid = str(lf.get("fid") or "")
            if not fid or fid in self._sync_consumed_fids:
                continue
            in_scope = self._in_prune_scope(r_cf, scopes)
            managed = self._is_managed_file(r_cf, lf)
            if in_scope and managed and (r_cf, n_cf) not in gd_expected_paths:
                surplus_files.append(lf)
            else:
                # 该文件被保留（受控命中或过滤跳过或不在清理范围），其全部祖先目录不可删
                cur = r_cf
                while cur:
                    kept_dirs_cf.add(cur)
                    cur = cur.rsplit("/", 1)[0] if "/" in cur else ""

        # 计算多余空目录（严格在 prune_scopes 内、不在 kept_dirs_cf、非受保护 Emby 根，且最深优先批量删除）
        surplus_dirs: list[_DirMeta] = []
        for r_cf, dm in self._sync_live_dirs.items():
            if not r_cf or r_cf in kept_dirs_cf:
                continue
            if not self._in_prune_scope(r_cf, scopes):
                continue
            if dm.cid in protected_cids:
                continue
            surplus_dirs.append(dm)

        # 仅保留最顶层多余目录删除即可（删除父空目录时 115 自动删除其下已确认全部多余的子空目录），进一步减少 API 次数
        surplus_dir_cf_set = {d.rel_dir.casefold() for d in surplus_dirs}
        top_surplus_dirs = [
            d for d in surplus_dirs
            if d.parent_rel.casefold() not in surplus_dir_cf_set
        ]
        top_surplus_dirs.sort(key=lambda d: d.rel_dir.count("/"), reverse=True)

        if not self._sync_snapshot_from_sqlite:  # 删目录前核对递归总数，防平铺列表漏项
            children, file_parents = self._sync_tree
            for dm in top_surplus_dirs:
                subtree = [dm.cid]
                for cid in subtree:
                    subtree.extend(c for c, _ in children.get(cid, ()))
                info = self._api.get_item_info(dm.cid)
                if info["file_count"] > sum(file_parents[c] for c in subtree) or info["folder_count"] >= len(subtree):
                    self._sync_stats["prune_held"] = f"安全保护：115 目标目录 {dm.rel_dir} 列表不完整，已暂缓镜像清理防误删"
                    self._save_sync_stats()
                    self._log(f"[hub115-rapid] {self._sync_stats['prune_held']}")
                    return

        deleted_file_items: list[dict[str, Any]] = []
        if surplus_files:
            with self._db_lock, transaction(self._conn):
                self._conn.execute(
                    "UPDATE rapid_jobs SET current_name = ?, heartbeat_at = ? WHERE id = ?",
                    (f"镜像同步：批量清理 {len(surplus_files)} 个多余文件…", int(time.time()), self._job_id),
                )
            fids_del = [f["fid"] for f in surplus_files]
            del_set: set[str] = set()
            try:
                self._delete_in_chunks(fids_del, del_set)
            except Exception as exc:
                self._sync_stats["prune_held"] = f"批量删除多余文件异常: {str(exc)[:160]}"
                self._save_sync_stats()
                self._log(f"[hub115-rapid] {self._sync_stats['prune_held']}")
                top_surplus_dirs = []  # 已删掉的部分照常记事件

            for lf in surplus_files:
                if lf["fid"] in del_set:
                    deleted_file_items.append(
                        {
                            "is_dir": False,
                            "fid": lf["fid"],
                            "pid": lf["pid"],
                            "name": lf["name"],
                            "sha1": lf["sha1"],
                            "size": lf["size"],
                            "pickcode": lf["pickcode"],
                        }
                    )
            self._sync_stats["pruned_files"] = len(deleted_file_items)

        deleted_dir_items: list[dict[str, Any]] = []
        if top_surplus_dirs:
            # 若快照来自本地 Emby SQLite（仅含视频/字幕），删目录前先确认云端目录确实为空，防止误删含未建索引 .nfo/图片的目录
            verified_dirs: list[_DirMeta] = []
            if self._sync_snapshot_from_sqlite:
                for dm in top_surplus_dirs:
                    try:
                        pg = self._api.list_dir_page(dm.cid, limit=1)
                        if int(pg.get("count") or 0) == 0:
                            verified_dirs.append(dm)
                    except Exception:
                        continue
            else:
                verified_dirs = top_surplus_dirs

            dcids_del = [d.cid for d in verified_dirs]
            dd_set: set[str] = set()
            if dcids_del:
                try:
                    self._delete_in_chunks(dcids_del, dd_set)
                except Exception as exc:
                    self._log(f"[hub115-rapid] 批量清理多余目录部分异常: {exc}")
            for dm in verified_dirs:
                if dm.cid in dd_set:
                    deleted_dir_items.append(
                        {
                            "is_dir": True,
                            "fid": dm.cid,
                            "pid": dm.parent_cid,
                            "name": dm.name,
                        }
                    )
            self._sync_stats["pruned_dirs"] = len(deleted_dir_items)

        # 写入 fs_ops(op='delete') 清理本地 STRM（先落已上传批次保持时序，并暂缓至任务结束后统一推 Emby）
        all_del_fs = deleted_file_items + deleted_dir_items
        if self._controlled and all_del_fs:
            self._flush_fs_ops(defer_emby=True, bump_seq=False)
            with self._db_lock:
                fs_ops_add(
                    self._conn,
                    op="delete",
                    uid=self._uid,
                    payload={
                        "target_mappings": list(self._target_mappings),
                        "confirm_local": max(len(deleted_file_items), len(all_del_fs)),
                        "job_id": self._job_id,
                        "defer_emby": True,
                        "items": all_del_fs,
                    },
                    cloud_state="done",
                    cloud_detail={"job_id": self._job_id, "files": len(deleted_file_items), "dirs": len(deleted_dir_items)},
                    local_state="queued",
                )
            self._fs_emby_deferred = True

        self._save_sync_stats()
        if deleted_file_items or deleted_dir_items:
            self._log(
                f"[hub115-rapid] 任务 #{self._job_id} 镜像清理完成 ({time.monotonic() - t0:.2f}s): "
                f"批量删除多余文件 {len(deleted_file_items)} 个、目录 {len(deleted_dir_items)} 个"
            )

    def _prediff_against_115(self) -> None:
        """
        阶段 1.5：115 目标全局内存预对比（彻底取代逐子目录串行列举）：
          - Tier 1（0 API）：目标在已启用 Emby 映射内时，直接读本地 SQLite master_dirs + master_files 子树，
            毫秒级批量将同名同 SHA-1 的已有视频/字幕标为 exists（0 次 115 请求）；
          - Tier 2（平铺快照）：若经过 Tier 1 后仍有 >=3 个不同子目录待处理且目标目录文件数 <=25,000，
            直接调用 115 高倍效 list_dirs_flat(5,000/页) + list_files_flat(1,150/页) 一次性拉平目标目录，
            在内存完成全部文件（含 nfo/图片）预比对并预热 _rel_to_dir / _subdir_cache / _dir_file_index，
            后续多线程秒传阶段对已存在目录 0 次额外 list_dir_children！
        """
        assert self._conn is not None and self._api is not None
        t0 = time.monotonic()

        with self._db_lock:
            pending_rows = self._conn.execute(
                "SELECT id, rel_dir, name, sha1 FROM rapid_job_items "
                "WHERE job_id = ? AND state = 'pending'",
                (self._job_id,),
            ).fetchall()
        if not pending_rows:
            return

        # ---- Tier 1: 本地 Emby SQLite 索引 0-API 秒级预对比
        matched_ids: set[int] = set()
        if self._controlled and self._dst_cid and self._dst_cid != "0":
            try:
                t1_hits: list[tuple[str, str, str, int, int]] = []
                now_ts = int(time.time())
                with self._db_lock:
                    m_row = self._conn.execute(
                        "SELECT id FROM mappings WHERE cloud_cid = ? LIMIT 1",
                        (self._dst_cid,),
                    ).fetchone()
                    mapping_id = int(m_row["id"]) if m_row is not None else 0
                    if not mapping_id:
                        d_row = self._conn.execute(
                            "SELECT mapping_id FROM master_dirs WHERE cid = ? LIMIT 1",
                            (self._dst_cid,),
                        ).fetchone()
                        if d_row is not None:
                            mapping_id = int(d_row["mapping_id"])

                    if mapping_id:
                        dir_rows = self._conn.execute(
                            "SELECT cid, parent_cid, name FROM master_dirs WHERE mapping_id = ?",
                            (mapping_id,),
                        ).fetchall()
                        children_by_p: dict[str, list[tuple[str, str]]] = {}
                        for dr in dir_rows:
                            children_by_p.setdefault(str(dr["parent_cid"]), []).append((str(dr["cid"]), str(dr["name"])))

                        cid_to_rel: dict[str, str] = {self._dst_cid: ""}
                        bfs = [self._dst_cid]
                        idx_b = 0
                        while idx_b < len(bfs):
                            pc = bfs[idx_b]
                            idx_b += 1
                            prel = cid_to_rel[pc]
                            for cc, cname in children_by_p.get(pc, ()):
                                if cc not in cid_to_rel:
                                    cid_to_rel[cc] = f"{prel}/{cname}" if prel else cname
                                    bfs.append(cc)

                        file_rows = self._conn.execute(
                            "SELECT fid, parent_cid, pickcode, sha1, name FROM master_files "
                            "WHERE mapping_id = ? AND state IN ('synced','legacy') AND sha1 <> ''",
                            (mapping_id,),
                        ).fetchall()
                        local_map: dict[tuple[str, str], tuple[str, str, str, str]] = {}
                        for fr in file_rows:
                            pcid = str(fr["parent_cid"])
                            rdir = cid_to_rel.get(pcid)
                            if rdir is None:
                                continue
                            local_map[(rdir.casefold(), str(fr["name"]).casefold())] = (
                                str(fr["fid"]),
                                str(fr["pickcode"] or ""),
                                str(fr["sha1"]).strip().upper(),
                                pcid,
                            )

                        for pr in pending_rows:
                            sha1_u = str(pr["sha1"] or "").strip().upper()
                            if len(sha1_u) != 40:
                                continue
                            key = (str(pr["rel_dir"] or "").strip("/").casefold(), str(pr["name"]).casefold())
                            hit = local_map.get(key)
                            if hit is not None and hit[2] == sha1_u:
                                iid = int(pr["id"])
                                matched_ids.add(iid)
                                t1_hits.append((hit[0], hit[1], hit[3], now_ts, iid))

                if t1_hits:
                    with self._db_lock, transaction(self._conn):
                        self._conn.executemany(
                            "UPDATE rapid_job_items SET state = 'exists', "
                            "reason = '本地 Emby 索引预对比：115 已存在同名同 SHA-1（0 API 跳过）', "
                            "fid = ?, pickcode = ?, dst_cid = ?, updated_at = ? WHERE id = ?",
                            t1_hits,
                        )
                        rapid_job_recount(self._conn, self._job_id, in_tx=True)
                    self._log(
                        f"[hub115-rapid] 任务 #{self._job_id} 本地索引 0-API 预对比完成 ({time.monotonic() - t0:.2f}s): "
                        f"秒跳过 {len(t1_hits)} 个已存在文件，剩余 {len(pending_rows) - len(t1_hits)} 个待处理"
                    )
            except Exception as exc:
                self._log(f"[hub115-rapid] 本地索引预对比跳过（回退实时列举）: {exc}")

        rem_rows = [pr for pr in pending_rows if int(pr["id"]) not in matched_ids]
        if not rem_rows or not self._dst_cid or self._dst_cid == "0":
            return

        # ---- Tier 2: 对剩余涉及 >=3 个子目录的目标，若目标目录 <=25,000 文件则一次性平铺快照（2~5 次 API 替代几十上百次逐目录列举）
        rem_dirs = {str(pr["rel_dir"] or "").strip("/") for pr in rem_rows}
        if len(rem_dirs) < 3:
            return
        if self._read_control() in ("pause", "cancel"):
            return

        try:
            t2_start = time.monotonic()
            info = self._api.get_item_info(self._dst_cid)
            fcnt = int(info.get("file_count") or 0)
            dcnt = int(info.get("folder_count") or 0)
            if fcnt == 0 and dcnt == 0:
                return
            if fcnt > 25000 or dcnt > 15000:
                self._log(
                    f"[hub115-rapid] 目标目录规模较大 ({fcnt} 文件 / {dcnt} 目录)，采用按需局部列举模式"
                )
                return

            flat_dirs = self._api.list_dirs_flat(self._dst_cid) if dcnt > 0 else []
            flat_files, _, reported = self._api.list_files_flat(self._dst_cid) if fcnt > 0 else ([], [], 0)
            partial = reported > len(flat_files) or (fcnt > 0 and reported == 0)

            children_by_p2: dict[str, list[tuple[str, str]]] = {}
            for d in flat_dirs:
                did_s = str(d.get("id") or "").strip()
                pid_s = str(d.get("parent_id") or "").strip()
                nm_s = str(d.get("name") or "").strip()
                if did_s and nm_s:
                    children_by_p2.setdefault(pid_s, []).append((did_s, nm_s))

            cid_to_rel2: dict[str, str] = {self._dst_cid: ""}
            rel_to_dm2: dict[str, _DirMeta] = {}
            sub_cache2: dict[str, dict[str, str]] = {self._dst_cid: {}}
            file_idx2: dict[str, dict[str, dict[str, Any]]] = {self._dst_cid: {}}

            bfs2 = [self._dst_cid]
            i2 = 0
            while i2 < len(bfs2):
                pc = bfs2[i2]
                i2 += 1
                prel = cid_to_rel2[pc]
                sub_map = sub_cache2.setdefault(pc, {})
                for cc, cname in children_by_p2.get(pc, ()):
                    sub_map[cname.casefold()] = cc
                    if cc not in cid_to_rel2:
                        crel = f"{prel}/{cname}" if prel else cname
                        cid_to_rel2[cc] = crel
                        rel_to_dm2[crel] = _DirMeta(
                            rel_dir=crel,
                            parent_rel=prel,
                            name=cname,
                            cid=cc,
                            parent_cid=pc,
                            created_by_job=False,
                            fresh_in_proc=False,
                        )
                        sub_cache2.setdefault(cc, {})
                        file_idx2.setdefault(cc, {})
                        bfs2.append(cc)

            live_map: dict[tuple[str, str], dict[str, Any]] = {}
            for f in flat_files:
                pcid = str(f.get("parent_id") or "").strip()
                rdir = cid_to_rel2.get(pcid)
                if rdir is None:
                    partial = True
                    continue
                nm = str(f.get("name") or "")
                if not nm:
                    continue
                ent = {
                    "fid": str(f.get("id") or ""),
                    "sha1": str(f.get("sha1") or "").strip().upper(),
                    "size": int(f.get("size") or 0),
                    "name": nm,
                    "pickcode": str(f.get("pickcode") or ""),
                    "by_job": False,
                }
                file_idx2.setdefault(pcid, {})[nm.casefold()] = ent
                live_map[(rdir.casefold(), nm.casefold())] = {**ent, "dst_cid": pcid}

            # 注入实时平铺快照至引擎缓存（阶段二对这些已存在目录 0 次额外 list_dir_children）
            if partial:  # 缺项的缓存会导致重复上传；查到的同名同 SHA-1 仍可跳过
                rel_to_dm2, sub_cache2, file_idx2 = {}, {}, {}
            with self._meta_lock:
                for rel_k, dm_v in rel_to_dm2.items():
                    self._rel_to_dir.setdefault(rel_k, dm_v)
                for p_k, sm_v in sub_cache2.items():
                    self._subdir_cache[p_k] = sm_v
                for c_k, fi_v in file_idx2.items():
                    self._dir_file_index[c_k] = fi_v

            # 批量跳过实盘已存在同名同 SHA-1 文件
            t2_hits: list[tuple[str, str, str, int, int]] = []
            now_ts2 = int(time.time())
            for pr in rem_rows:
                sha1_u = str(pr["sha1"] or "").strip().upper()
                if len(sha1_u) != 40:
                    continue
                key = (str(pr["rel_dir"] or "").strip("/").casefold(), str(pr["name"]).casefold())
                hit = live_map.get(key)
                if hit is not None and hit["sha1"] == sha1_u:
                    t2_hits.append((hit["fid"], hit["pickcode"], hit["dst_cid"], now_ts2, int(pr["id"])))

            if t2_hits:
                with self._db_lock, transaction(self._conn):
                    self._conn.executemany(
                        "UPDATE rapid_job_items SET state = 'exists', "
                        "reason = '115 全局快照预对比：已存在同名同 SHA-1（跳过）', "
                        "fid = ?, pickcode = ?, dst_cid = ?, updated_at = ? WHERE id = ?",
                        t2_hits,
                    )
                    rapid_job_recount(self._conn, self._job_id, in_tx=True)

            self._log(
                f"[hub115-rapid] 任务 #{self._job_id} 115 全局快照预对比完成 ({time.monotonic() - t2_start:.2f}s): "
                f"载入 {len(flat_dirs)} 目录 / {len(flat_files)} 文件，批量跳过 {len(t2_hits)} 个已存在项，"
                f"剩余 {len(rem_rows) - len(t2_hits)} 个进入秒传"
            )
        except CallAbortedError:
            raise
        except Exception as exc:
            if self._halt_if_risk():
                raise
            self._log(f"[hub115-rapid] 115 全局快照预热失败（自动回退按目录列举）: {exc}")

    def run(self) -> int:
        """执行完整秒传任务生命周期（跨进程单实例互斥 + 状态机条件抢占 + 心跳 + 优雅退出）。"""
        self._cfg.db_path.parent.mkdir(parents=True, exist_ok=True)
        # P1-6: 全局跨进程单任务互斥锁（CLI 手动跑与面板 Runner 互不冲突）
        try:
            proc_guard = acquire_lock_with_wait(
                _RAPID_SINGLETON_LOCK,
                lock_dir=self._cfg.db_path.parent,
                wait_seconds=0.0,
                busy_exc_cls=AccountLockBusyError,
                label="跨云秒传单任务锁",
            )
        except AccountLockBusyError as exc:
            self._log(f"[hub115-rapid] 已有其他秒传任务进程正在运行，本次退出让行 (exit=75): {exc}")
            return 75

        prev_sigterm = None
        if threading.current_thread() is threading.main_thread() and hasattr(signal, "SIGTERM"):
            def _on_sigterm(_signum: Any, _frame: Any) -> None:
                self._sigterm_received = True
                self._stop_event.set()

            try:
                prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)
            except Exception:
                prev_sigterm = None

        conn = connect(self._cfg.db_path, readonly=False, check_same_thread=False)
        self._conn = conn
        hb_stop = threading.Event()
        hb_thread: Optional[threading.Thread] = None
        try:
            job = rapid_job_get(conn, self._job_id)
            if job is None:
                self._log(f"[hub115-rapid] 未找到任务 #{self._job_id}")
                return 1
            dst_ep_chk = job.get("dst_endpoint") if isinstance(job.get("dst_endpoint"), dict) else {}
            if int(dst_ep_chk.get("account_id") or 0) != 0:
                msg = f"安全拦截：RapidEngine 仅允许操作 115 主账号 (account_id=0)，拒绝执行任务 #{self._job_id} (account_id={dst_ep_chk.get('account_id')})"
                self._log(f"[hub115-rapid] {msg}")
                with transaction(conn):
                    conn.execute(
                        "UPDATE rapid_jobs SET state = 'failed', finished_at = ?, error = ? WHERE id = ?",
                        (int(time.time()), msg, self._job_id),
                    )
                return 1
            if not job.get("drive_id"):
                with transaction(conn):
                    conn.execute(
                        "UPDATE rapid_jobs SET state = 'failed', finished_at = ?, error = '关联的 Google Drive 已被删除' WHERE id = ?",
                        (int(time.time()), self._job_id),
                    )
                return 1

            # P1-6: 条件状态迁移，仅允许 queued / paused 合法进入 scanning（禁止拉活已完成/已终止任务）
            now = int(time.time())
            with transaction(conn):
                claimed = conn.execute(
                    "UPDATE rapid_jobs SET state = 'scanning', pid = ?, started_at = COALESCE(started_at, ?), "
                    "heartbeat_at = ?, error = '', wait_reason = '', cooldown_until = 0 WHERE id = ? AND state IN ('queued','paused')",
                    (os.getpid(), now, now, self._job_id),
                ).rowcount
            if claimed == 0:
                self._log(f"[hub115-rapid] 任务 #{self._job_id} 当前状态为 {job.get('state')}，无法重复启动")
                return 1

            if self._wait_out_risk_cooldown(conn):
                return 0

            hb_thread = self._start_heartbeat(hb_stop)

            drive_id = int(job["drive_id"])
            opts = job.get("options") if isinstance(job.get("options"), dict) else {}
            self._rule_id = int(job["rule_id"]) if job.get("rule_id") is not None else None
            self._dst_cid = str(job.get("dst_cid") or "0")
            self._target_mappings = list(job.get("target_mappings_list") or [])
            self._controlled = bool(self._target_mappings)
            self._transfer_mode = str(opts.get("transfer_mode") or "rapid_only").strip().lower()
            if self._transfer_mode not in ("rapid_only", "rapid_then_upload"):
                self._transfer_mode = "rapid_only"
            self._sync_mode = str(opts.get("sync_mode") or "copy").strip().lower()
            if self._sync_mode not in ("copy", "sync"):
                self._sync_mode = "copy"
            raw_dm = str(opts.get("dir_mode") or "").strip().lower()
            self._dir_mode = raw_dm if raw_dm in ("contents", "keep_root", "flatten") else (
                "keep_root" if bool(opts.get("preserve_structure", True)) else "flatten"
            )
            self._file_filter = str(opts.get("file_filter") or "all").strip().lower()
            self._conflict = str(opts.get("conflict") or self._cfg.rapid.default_conflict or "replace").strip().lower()
            if self._conflict not in ("replace", "skip", "rename"):
                self._conflict = "replace"
            self._clean_empty = bool(opts.get("clean_empty_dirs", self._cfg.rapid.clean_empty_dirs))
            max_c = max(1, min(5, int(self._cfg.rapid.max_concurrency or 5)))
            concurrency = max(1, min(max_c, int(opts.get("concurrency") or self._cfg.rapid.concurrency or 4)))

            registry = CloudRegistry(lambda: self._cfg)
            rt = registry.get_drive_runtime(drive_id)
            gd = GDriveClient(
                client_id=rt.client_id,
                client_secret=rt.client_secret,
                refresh_token=rt.refresh_token,
                proxy=rt.proxy,
                rate=rt.rate,
                on_refresh_token_rotated=lambda nrt: registry.update_refresh_token(drive_id, nrt),
                on_auth_expired=lambda msg: registry.update_status(drive_id, status="auth_expired", last_error=msg),
            )
            self._gd = gd

            # ---- 阶段一：流式扫描 GD 源目录
            mode_lbl = "镜像同步(rclone sync)" if self._sync_mode == "sync" else "增量复制(copy)"
            self._log(
                f"[hub115-rapid] 启动任务 #{self._job_id} [{mode_lbl}] ({rt.name} -> 115:{job.get('dst_path') or self._dst_cid}, "
                f"并发={concurrency}, 策略={self._conflict}, 层级={self._dir_mode})"
            )
            scanner = RapidScanner(
                conn,
                self._db_lock,
                self._cfg,
                gd,
                self._job_id,
                options=opts,
                check_control=self._read_control,
                logger=self._logger,
            )
            self._filter = scanner._filter  # 镜像清理与扫描用同一套过滤规则
            try:
                scan_res = scanner.run(list(job.get("src") or []))
            except (GDriveAuthError, GDriveApiError, ProxyError) as exc:
                st_out = "paused" if isinstance(exc, GDriveAuthError) else "failed"
                with self._db_lock, transaction(conn):
                    conn.execute(
                        "UPDATE rapid_jobs SET state = ?, pid = NULL, error = ?, finished_at = ? WHERE id = ?",
                        (st_out, str(exc)[:400], None if st_out == "paused" else int(time.time()), self._job_id),
                    )
                self._log(f"[hub115-rapid] 任务 #{self._job_id} 扫描阶段中断: {exc}")
                return 0 if st_out == "paused" else 1

            if scan_res in ("paused", "cancelled"):
                with self._db_lock, transaction(conn):
                    conn.execute(
                        "UPDATE rapid_jobs SET state = ?, control = '', pid = NULL, finished_at = ? WHERE id = ?",
                        (scan_res, int(time.time()) if scan_res == "cancelled" else None, self._job_id),
                    )
                return 0

            # ---- 阶段二：初始化 115 客户端并启动 3–5 线程秒传 / 实体上传兜底
            # P1-12: 与 Web 面板和 CLI 统一使用 resolve_master_uid(cfg) 作为配额账本键，杜绝分裂
            self._uid = resolve_master_uid(self._cfg)
            api, gate = create_client(
                cookie_path=self._cfg.account.cookie_path,
                auth_cookie_path=self._cfg.account.auth_cookie_path,
                open_token_path=self._cfg.account.open_token_path,
                open_app_id=self._cfg.account.open_app_id,
                cookie_only=self._cfg.account.cookie_only,
                rate=self._cfg.account.rate,
                max_calls=0,
                retries=2,
                timeout=20.0,
                logger=self._logger,
            )
            self._api = api
            self._gate = gate
            pause = getattr(gate, "pause", None)
            if pause is not None:
                pause.should_abort = self._should_abort_115

            # 若开启「秒传优先 + 实体上传兜底」，提前初始化配额账本以便按剩余额度精准唤醒（P1-10）
            if self._transfer_mode == "rapid_then_upload":
                bk = self._cfg.backup
                self._quota = QuotaLedger(
                    daily_limit_bytes=bk.daily_limit_bytes,
                    window_slack_min=bk.window_slack_min,
                )
                with self._db_lock:
                    self._quota.gc_stale(conn)

            self._load_existing_dir_meta()
            with self._db_lock, transaction(conn):
                conn.execute(
                    "UPDATE rapid_jobs SET state = 'running', wait_reason = '', cooldown_until = 0, heartbeat_at = ? WHERE id = ?",
                    (int(time.time()), self._job_id),
                )
                now_wake = int(time.time())
                # 1) 断点续跑的 need_upload / uploading 无条件恢复待处理
                conn.execute(
                    "UPDATE rapid_job_items SET state = 'pending', defer_until = 0, updated_at = ? "
                    "WHERE job_id = ? AND state IN ('need_upload','uploading')",
                    (now_wake, self._job_id),
                )
                # 2) P1-10: 对已到期的 quota_deferred，按当前 24h 剩余可用配额择优唤醒，避免全量惊群重跑 initupload
                due_rows = conn.execute(
                    "SELECT i.id, i.size, "
                    "  COALESCE((SELECT MAX(u.bytes_done) FROM upload_sessions u "
                    "            WHERE u.job_id = i.job_id AND u.item_id = i.id AND u.state IN ('active','completing')), 0) AS done_b "
                    "FROM rapid_job_items i "
                    "WHERE i.job_id = ? AND i.state = 'quota_deferred' AND (i.defer_until = 0 OR i.defer_until <= ?) "
                    "ORDER BY i.id ASC",
                    (self._job_id, now_wake),
                ).fetchall()
                if due_rows:
                    if self._quota is not None:
                        snap_q = self._quota.get_snapshot(conn, self._uid)
                        avail_b = int(snap_q.get("remaining_bytes") or 0)
                        wake_ids: list[int] = []
                        still_deferred: list[tuple[int, int]] = []
                        for dr in due_rows:
                            rem_b = max(0, int(dr["size"] or 0) - int(dr["done_b"] or 0))
                            if rem_b <= avail_b:
                                wake_ids.append(int(dr["id"]))
                                avail_b -= rem_b
                            else:
                                nxt_ts = self._quota.predict_wait_until(conn, self._uid, rem_b)
                                still_deferred.append((max(now_wake + 120, nxt_ts), int(dr["id"])))
                        if wake_ids:
                            ph_w = ",".join("?" for _ in wake_ids)
                            conn.execute(
                                f"UPDATE rapid_job_items SET state = 'pending', defer_until = 0, updated_at = ? "
                                f"WHERE id IN ({ph_w})",
                                (now_wake, *wake_ids),
                            )
                        if still_deferred:
                            conn.executemany(
                                "UPDATE rapid_job_items SET defer_until = ?, updated_at = ? WHERE id = ?",
                                [(ts_v, now_wake, iid_v) for ts_v, iid_v in still_deferred],
                            )
                    else:
                        conn.execute(
                            "UPDATE rapid_job_items SET state = 'pending', defer_until = 0, updated_at = ? "
                            "WHERE job_id = ? AND state = 'quota_deferred' AND (defer_until = 0 OR defer_until <= ?)",
                            (now_wake, self._job_id, now_wake),
                        )

            # ---- 阶段 1.5：115 目标全局内存预对比（镜像模式全树快照+批量移动改名复用；复制模式本地 0-API + 平铺快照预热）
            self._run_115_phase(self._prediff_mirror_sync if self._sync_mode == "sync" else self._prediff_against_115)

            # 若开启「秒传优先 + 实体上传兜底」，初始化并发护栏、OSS 直连客户端、实时双向遥测与流式上传器
            if self._transfer_mode == "rapid_then_upload":
                bk = self._cfg.backup
                assert self._quota is not None
                self._last_lim_sig = (
                    bk.max_files,
                    bk.lanes_per_file,
                    bk.max_threads,
                    bk.bwlimit_mbps,
                    bk.daily_limit_bytes,
                    bk.window_slack_min,
                )
                self._budget = TransferBudget(
                    max_files=bk.max_files,
                    lanes_per_file=bk.lanes_per_file,
                    max_threads=bk.max_threads,
                )
                self._rate_lim = ByteRateLimiter(bk.bwlimit_mbps)
                self._oss = OssMultipartClient(lambda force: api.get_upload_token(force_refresh=force))
                self._telemetry = TransferTelemetry(self._cfg.db_path, job_id=self._job_id)
                self._uploader = StreamingUploader(
                    conn=conn,
                    db_lock=self._db_lock,
                    api=api,
                    oss=self._oss,
                    gd=gd,
                    quota=self._quota,
                    budget=self._budget,
                    rate_limiter=self._rate_lim,
                    uid=self._uid,
                    job_id=self._job_id,
                    preferred_part_mb=bk.part_size_mb,
                    buffer_budget_mb=bk.buffer_budget_mb,
                    round_context_fn=self._account_lock_if_controlled if self._controlled else None,
                    stop_event=self._stop_event,
                    read_control_fn=self._read_control,
                    telemetry=self._telemetry,
                    drive_name=str(job.get("drive_name") or rt.name or ""),
                    dst_path=str(job.get("dst_path") or self._dst_cid),
                    logger=self._logger,
                )
                # 线程池固定 10 worker，实际并发上限完全由 TransferBudget.max_files(1..10) 动态热控制
                self._upload_pool = ThreadPoolExecutor(max_workers=10, thread_name_prefix="hub115-ossup")
                self._log(
                    f"[hub115-upload] 已启用实体分片上传兜底 (sequential+sha1): 24h上限={bk.daily_limit_bytes / 1e9:.0f}GB | "
                    f"并发文件={bk.max_files} | 单文件顺序通道=1 | 分片={bk.part_size_mb}MiB | "
                    f"缓冲池={bk.buffer_budget_mb}MiB | 限速={'不限' if bk.bwlimit_mbps <= 0 else f'{bk.bwlimit_mbps}MB/s'}"
                )

            worker_unhandled_err = False
            with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="hub115-rapid") as pool:
                in_flight = set()
                cursor_rel = ""
                cursor_name = ""
                cursor_id = 0
                has_cursor = False
                batch_lim = max(20, concurrency * 8)
                while not self._stop_event.is_set():
                    ctrl = self._read_control()
                    if ctrl in ("pause", "cancel"):
                        self._stop_event.set()
                        break

                    with self._db_lock:
                        if not has_cursor:
                            rows = conn.execute(
                                "SELECT id, gd_id, rel_dir, name, size, sha1, mime "
                                "FROM rapid_job_items WHERE job_id = ? AND state IN ('pending','uncertain') "
                                "ORDER BY rel_dir ASC, name ASC, id ASC LIMIT ?",
                                (self._job_id, batch_lim),
                            ).fetchall()
                        else:
                            rows = conn.execute(
                                "SELECT id, gd_id, rel_dir, name, size, sha1, mime "
                                "FROM rapid_job_items WHERE job_id = ? AND state IN ('pending','uncertain') "
                                "AND (rel_dir > ? OR (rel_dir = ? AND (name > ? OR (name = ? AND id > ?)))) "
                                "ORDER BY rel_dir ASC, name ASC, id ASC LIMIT ?",
                                (self._job_id, cursor_rel, cursor_rel, cursor_name, cursor_name, cursor_id, batch_lim),
                            ).fetchall()
                    if not rows:
                        break
                    for r in rows:
                        if self._stop_event.is_set():
                            break
                        ctrl = self._read_control()
                        if ctrl in ("pause", "cancel"):
                            self._stop_event.set()
                            break
                        it = dict(r)
                        cursor_rel = str(it["rel_dir"] or "")
                        cursor_name = str(it["name"] or "")
                        cursor_id = int(it["id"])
                        has_cursor = True
                        fut = pool.submit(self._process_one_item, it)
                        in_flight.add(fut)
                        while len(in_flight) >= concurrency * 2:
                            done_f, in_flight = wait(in_flight, timeout=0.5, return_when=FIRST_COMPLETED)
                            for df in done_f:
                                try:
                                    df.result()
                                except Exception as exc:
                                    worker_unhandled_err = True
                                    self._log(f"[hub115-rapid] worker 未捕获异常: {exc}")
                            if self._stop_event.is_set() or self._read_control() in ("pause", "cancel"):
                                self._stop_event.set()
                                break
                if in_flight:
                    done_all, _ = wait(in_flight)
                    for df in done_all:
                        try:
                            df.result()
                        except Exception as exc:
                            worker_unhandled_err = True
                            self._log(f"[hub115-rapid] worker 收尾异常: {exc}")

            # 等待所有已入队的实体分片上传任务收尾（轮询控制信号，超时强断卡死 OSS socket 避免「终止中…」卡死）
            if self._upload_pool is not None:
                with self._upload_futs_lock:
                    pending_u = set(self._upload_futs)
                oss_interrupted = False
                stop_wait_t0: Optional[float] = None
                while pending_u:
                    done_u, pending_u = wait(pending_u, timeout=0.5)
                    for df in done_u:
                        try:
                            df.result()
                        except Exception as exc:
                            worker_unhandled_err = True
                            self._log(f"[hub115-upload] 上传线程异常: {exc}")
                    if pending_u:
                        ctrl_w = self._read_control()
                        if self._stop_event.is_set() or ctrl_w in ("pause", "cancel"):
                            self._stop_event.set()
                            if stop_wait_t0 is None:
                                stop_wait_t0 = time.monotonic()
                            waited_u = time.monotonic() - stop_wait_t0
                            if (
                                not oss_interrupted
                                and self._oss is not None
                                and ((ctrl_w == "cancel" and waited_u >= 2.5) or waited_u >= 6.0)
                            ):
                                oss_interrupted = True
                                self._oss.interrupt_all()
                self._upload_pool.shutdown(wait=True)
                self._upload_pool = None

            ctrl_end = self._read_control()
            now_end = int(time.time())
            with self._db_lock:
                rapid_job_recount(conn, self._job_id)

            def _sync_rule_summary() -> None:
                if self._rule_id is not None:
                    try:
                        # P0-1: 延迟导入避免 backup <-> rapid 循环导入
                        from ..backup.rules import backup_rule_record_result

                        with self._db_lock:
                            j_cur = rapid_job_get(conn, self._job_id)
                            if j_cur is not None:
                                backup_rule_record_result(conn, self._rule_id, j_cur)
                    except Exception:
                        pass

            def _abort_open_sessions_on_cancel() -> None:
                if self._oss is None:
                    return
                try:
                    with self._db_lock:
                        srows = conn.execute(
                            "SELECT id, bucket, object, upload_id FROM upload_sessions "
                            "WHERE job_id = ? AND state IN ('active','completing')",
                            (self._job_id,),
                        ).fetchall()
                    for sr in srows:
                        uid_o = str(sr["upload_id"] or "")
                        ok_ab = self._oss.abort(str(sr["bucket"]), str(sr["object"]), uid_o) if uid_o else True
                        with self._db_lock, transaction(conn):
                            conn.execute(
                                "UPDATE upload_sessions SET state = ?, updated_at = ? WHERE id = ?",
                                ("aborted" if ok_ab else "orphan", int(time.time()), int(sr["id"])),
                            )
                except Exception as exc_ab:
                    self._log(f"[hub115-upload] 终止任务清理 OSS 分片会话告警: {exc_ab}")

            def _finish_stopped(ctrl: str) -> bool:
                self._halt_if_risk()
                cooling = self._abort_state is not None and self._abort_state[0] == "queued"
                if self._abort_state is not None and not (cooling and ctrl == "cancel"):
                    st_out, cd_until, reason = self._abort_state
                    wait = "risk" if st_out == "queued" else ""
                    with self._db_lock, transaction(conn):
                        # 冷却排队期间用户已点暂停的，按暂停收尾
                        conn.execute(
                            "UPDATE rapid_jobs SET state = CASE WHEN ? = 'queued' AND control = 'pause' THEN 'paused' ELSE ? END, "
                            "wait_reason = ?, control = '', pid = NULL, cooldown_until = ?, error = ?, "
                            "current_name = '', finished_at = ? WHERE id = ?",
                            (st_out, st_out, wait, cd_until, reason, now_end if st_out == "failed" else None, self._job_id),
                        )
                    _sync_rule_summary()
                    self._log(f"[hub115-rapid] 任务 #{self._job_id} 已暂停/中止 ({st_out}): {reason}")
                    return True

                if ctrl == "cancel":
                    with self._exempt_115("cancelling"):
                        _abort_open_sessions_on_cancel()
                        self._cleanup_empty_dirs()
                    with self._db_lock, transaction(conn):
                        conn.execute(
                            "UPDATE rapid_jobs SET state = 'cancelled', control = '', pid = NULL, current_name = '', finished_at = ? WHERE id = ?",
                            (now_end, self._job_id),
                        )
                    _sync_rule_summary()
                    self._log(f"[hub115-rapid] 任务 #{self._job_id} 已终止")
                    return True

                if ctrl == "pause" or self._sigterm_received:
                    with self._db_lock, transaction(conn):
                        conn.execute(
                            "UPDATE rapid_jobs SET state = 'paused', control = '', pid = NULL, current_name = '' WHERE id = ?",
                            (self._job_id,),
                        )
                    _sync_rule_summary()
                    self._log(f"[hub115-rapid] 任务 #{self._job_id} 已暂停")
                    return True
                return False

            if _finish_stopped(ctrl_end):
                return 0

            # 检查是否仍有因 24h 配额延后的文件：置为 queued + cooldown_until 并主动退出释放单任务锁，到点由 Runner 自动唤醒！
            with self._db_lock:
                def_row = conn.execute(
                    "SELECT COUNT(*) AS cnt, MIN(CASE WHEN defer_until > 0 THEN defer_until ELSE NULL END) AS min_ts "
                    "FROM rapid_job_items WHERE job_id = ? AND state IN ('quota_deferred','need_upload','uploading')",
                    (self._job_id,),
                ).fetchone()
                n_def_left = int(def_row["cnt"] or 0)
                min_def_ts = int(def_row["min_ts"] or 0)

            if n_def_left > 0:
                wake_at = max(now_end + 60, min_def_ts if min_def_ts > 0 else now_end + 600)
                if self._sync_mode == "sync":
                    self._mirror_prune_surplus()  # 会触发安全守卫写入 prune_held 说明并暂缓清理
                # P1-12: 条件更新避免覆盖用户并发提交的 cancel/pause 指令
                with self._db_lock, transaction(conn):
                    upd_q = conn.execute(
                        "UPDATE rapid_jobs SET state = 'queued', wait_reason = 'quota', cooldown_until = ?, "
                        "control = '', pid = NULL, current_name = '' "
                        "WHERE id = ? AND state IN ('running','waiting_sync','scanning') AND control = ''",
                        (wake_at, self._job_id),
                    ).rowcount
                if upd_q == 0:
                    ctrl_race = self._read_control()
                    if ctrl_race == "cancel":
                        _abort_open_sessions_on_cancel()
                        with self._db_lock, transaction(conn):
                            conn.execute(
                                "UPDATE rapid_jobs SET state = 'cancelled', control = '', pid = NULL, current_name = '', finished_at = ? WHERE id = ?",
                                (now_end, self._job_id),
                            )
                    else:
                        with self._db_lock, transaction(conn):
                            conn.execute(
                                "UPDATE rapid_jobs SET state = 'paused', control = '', pid = NULL, current_name = '' WHERE id = ?",
                                (self._job_id,),
                            )
                    _sync_rule_summary()
                    return 0
                _sync_rule_summary()
                self._log(
                    f"[hub115-rapid] 任务 #{self._job_id} 触发 24h 配额保护，剩余 {n_def_left} 个文件延后至 "
                    f"{time.strftime('%m-%d %H:%M', time.localtime(wake_at))} 自动续传（已释放进程锁）"
                )
                return 0

            # 结束前复查是否还有因未捕获异常遗留的 pending 条目，避免误标 done
            with self._db_lock:
                left_pending = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM rapid_job_items WHERE job_id = ? AND state = 'pending'",
                        (self._job_id,),
                    ).fetchone()[0]
                )
            if left_pending > 0 or worker_unhandled_err:
                with self._db_lock, transaction(conn):
                    conn.execute(
                        "UPDATE rapid_jobs SET state = 'paused', control = '', pid = NULL, current_name = '', "
                        "error = ? WHERE id = ?",
                        (f"存在 {left_pending} 个未处理项（工作线程异常），点击「继续」可续跑", self._job_id),
                    )
                _sync_rule_summary()
                return 1

            self._run_115_phase(self._cleanup_empty_dirs)
            if self._sync_mode == "sync":
                self._run_115_phase(self._mirror_prune_surplus)
            if _finish_stopped(self._read_control()):
                return 0
            with self._db_lock, transaction(conn):
                conn.execute(
                    "UPDATE rapid_jobs SET state = 'done', wait_reason = '', cooldown_until = 0, control = '', "
                    "pid = NULL, current_name = '', finished_at = ? WHERE id = ?",
                    (now_end, self._job_id),
                )
            _sync_rule_summary()
            final_j = rapid_job_get(conn, self._job_id) or {}
            self._log(
                f"[hub115-rapid] 任务 #{self._job_id} 完成: 成功={final_j.get('n_ok', 0)} (实体上传={final_j.get('n_uploaded', 0)}) "
                f"已存在={final_j.get('n_exists', 0)} 未命中={final_j.get('n_miss', 0)} 冲突={final_j.get('n_conflict', 0)} 失败={final_j.get('n_failed', 0)}"
            )
            return 0
        except Exception as exc:
            self._log(f"[hub115-rapid] 任务 #{self._job_id} 异常退出: {type(exc).__name__}: {exc}")
            try:
                with self._db_lock, transaction(conn):
                    conn.execute(
                        "UPDATE rapid_jobs SET state = 'failed', pid = NULL, finished_at = ?, error = ? WHERE id = ?",
                        (int(time.time()), f"{type(exc).__name__}: {exc}"[:400], self._job_id),
                    )
            except Exception:
                pass
            return 1
        finally:
            # P1-6: 异常退出时必须先通知停止并等待上传线程池全部收敛释放预占，再关闭 SQLite 连接
            self._stop_event.set()
            if self._upload_pool is not None:
                try:
                    self._upload_pool.shutdown(wait=True, cancel_futures=True)
                except Exception:
                    pass
                self._upload_pool = None
            hb_stop.set()
            if hb_thread is not None:
                hb_thread.join(timeout=2.0)
            try:
                self._finalize_fs_ops()
            except Exception:
                pass
            if prev_sigterm is not None:
                try:
                    signal.signal(signal.SIGTERM, prev_sigterm)
                except Exception:
                    pass
            if self._telemetry is not None:
                try:
                    self._telemetry.close()
                except Exception:
                    pass
                self._telemetry = None
            if self._oss is not None:
                try:
                    self._oss.close()
                except Exception:
                    pass
            if self._gd is not None:
                try:
                    self._gd.close()
                except Exception:
                    pass
            if self._gate is not None:
                try:
                    self._gate.close()
                except Exception:
                    pass
            try:
                conn.close()
            except Exception:
                pass
            try:
                proc_guard.__exit__(None, None, None)
            except Exception:
                pass


__all__ = ["RapidEngine"]
