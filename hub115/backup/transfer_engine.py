# -*- coding: utf-8 -*-
"""
全组合通用跨存储备份传输引擎（backup/transfer_engine.py）：
  - 覆盖除 `gdrive → 115`（沿用原生高速 RapidEngine）之外的全部源/目标组合：
      * local  → 115    （本机高速算 SHA-1 → 115 4.0 秒传优先 → 未命中直连 OSS sequential+sha1 + 24h 750GB 熔断）
      * 115    → gdrive （115 CDN 流式零拷贝读取 → Google Drive Resumable 16/32 MiB 分片直传，零落盘）
      * local  → gdrive （本机零拷贝读取 → Google Drive Resumable 分片上传，支持团队盘）
      * gdrive → gdrive （跨盘流式直传）
      * 115    → local  （115 CDN 流式下载 → .hub115.part 临时文件 → SHA-1 校验 → os.replace 原子落盘）
      * gdrive → local  （GD 连续流下载 → .hub115.part 临时文件 → SHA-1 校验 → os.replace 原子落盘）
      * local  → local  （本机高效流式同步）
  - 全组合共享 rapid_jobs / rapid_job_items 任务表、暂停/继续/终止/失败重试、
    2 秒运行期热重载并发/限速、TransferTelemetry 双向实时速率与严格镜像 sync 防误删守卫。
"""

from __future__ import annotations

import base64
import hashlib
import os
import queue
import signal
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any, Optional

from api115 import (
    SIMPLE_PUT_THRESHOLD,
    BatchFatalError,
    OssError,
    OssMultipartClient,
    P115ApiClient,
    compute_part_size,
    create_client,
)

from ..clouds import CloudRegistry, ProxyError
from ..clouds.gdrive.api import GDriveApiError, GDriveClient
from ..clouds.gdrive.auth import GDriveAuthError
from ..clouds.gdrive.upload import GDriveUploadQuotaError, GDriveWriter
from ..core.config import HubConfig, load_config
from ..core.db import connect, fs_ops_add, transaction
from ..core.locks import AccountLockBusyError, acquire_lock_with_wait
from ..rapid.budget import ByteRateLimiter, TransferBudget
from ..rapid.dao import rapid_job_get, rapid_job_recount
from ..rapid.quota import FileExceedsDailyLimitError, QuotaLedger, resolve_master_uid
from ..rapid.scanner import sanitize_115_name
from ..rapid.telemetry import TransferTelemetry
from .endpoints import LocalBrowseService, extract_job_endpoints
from .filters import BackupFileFilter
from .p115_stream import P115DownloadError, P115StreamReader, scan_115_tree

LogFn = Callable[[str], None]
_RAPID_SINGLETON_LOCK = "hub115-gd-rapid"
_HASH_CHUNK = 1024 * 1024  # 1 MiB 零拷贝块


def _split_name_ext(name: str) -> tuple[str, str]:
    stem, ext = os.path.splitext(name)
    return (stem, ext) if stem else (name, "")


def _hash_local_file(
    path: str,
    *,
    stop_event: Optional[threading.Event] = None,
    check_ctrl: Optional[Callable[[], str]] = None,
) -> tuple[str, str, int]:
    """高速计算本机文件 (整文件 SHA-1 大写, 前 128 KiB preid 大写, 实际大小)。"""
    sha_full = hashlib.sha1()
    sha_pre = hashlib.sha1()
    pre_rem = 128 * 1024
    total = 0
    buf = bytearray(_HASH_CHUNK)
    mv = memoryview(buf)
    with open(path, "rb") as fp:
        while True:
            if (stop_event is not None and stop_event.is_set()) or (check_ctrl is not None and check_ctrl() in ("pause", "cancel")):
                raise InterruptedError((check_ctrl() if check_ctrl else "pause") or "pause")
            n = fp.readinto(mv)
            if not n:
                break
            sl = mv[:n]
            sha_full.update(sl)
            if pre_rem > 0:
                take = min(pre_rem, n)
                sha_pre.update(sl[:take])
                pre_rem -= take
            total += n
    return sha_full.hexdigest().upper(), sha_pre.hexdigest().upper(), total


def _read_local_range(path: str, range_spec: str) -> bytes:
    s_i, e_i = map(int, str(range_spec).split("-", 1))
    length = max(0, e_i - s_i + 1)
    with open(path, "rb") as fp:
        fp.seek(s_i)
        return fp.read(length)


class UniversalTransferEngine:
    """任意「源端点 → 目标端点」跨云/本机备份执行引擎。"""

    def __init__(self, cfg: HubConfig, job_id: int, *, logger: Optional[LogFn] = None) -> None:
        self._cfg = cfg
        self._job_id = int(job_id)
        self._logger = logger
        self._conn: Optional[sqlite3.Connection] = None
        self._db_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._meta_lock = threading.Lock()
        self._cfg_mtime_ns: int = 0
        self._last_lim_sig: tuple[Any, ...] = ()

        self._src_ep: dict[str, Any] = {}
        self._dst_ep: dict[str, Any] = {}
        self._rule_id: Optional[int] = None
        self._transfer_mode: str = "rapid_then_upload"
        self._sync_mode: str = "copy"
        self._dir_mode: str = "contents"
        self._conflict: str = "replace"
        self._clean_empty: bool = True
        self._filter: BackupFileFilter = BackupFileFilter()

        self._api115: Optional[P115ApiClient] = None
        self._gate115: Any = None
        self._oss: Optional[OssMultipartClient] = None
        self._gd_src: Optional[GDriveClient] = None
        self._gd_dst: Optional[GDriveClient] = None
        self._gd_writer: Optional[GDriveWriter] = None

        self._quota: Optional[QuotaLedger] = None
        self._budget: Optional[TransferBudget] = None
        self._rate_lim: Optional[ByteRateLimiter] = None
        self._telemetry: Optional[TransferTelemetry] = None
        self._uid: str = "default"
        self._target_mappings: list[str] = []

        # 目标目录索引缓存：rel_dir(casefold) -> dir_id / abs_path
        self._dst_dir_cache: dict[str, str] = {}
        self._dst_dir_locks: dict[str, threading.Lock] = {}
        self._dst_files_index: dict[str, dict[str, dict[str, Any]]] = {}  # rel_dir_cf -> {name_cf: meta}
        self._dst_dirs_existing: dict[str, str] = {}  # rel_dir_cf -> id/path（供 sync 清理空目录）
        self._src_expected_keys: set[tuple[str, str]] = set()  # (rel_dir_cf, name_cf)
        self._src_expected_dirs: set[str] = set()
        self._sync_stats: dict[str, Any] = {
            "moved": 0,
            "renamed": 0,
            "pruned_files": 0,
            "pruned_dirs": 0,
            "prune_held": "",
        }
        self._fs_ops_buf: list[dict[str, Any]] = []
        self._fs_ops_last_flush = time.monotonic()

    def _log(self, msg: str) -> None:
        if self._logger:
            self._logger(msg)

    def _read_control(self) -> str:
        if self._stop_event.is_set() or self._conn is None:
            return "pause"
        try:
            with self._db_lock:
                row = self._conn.execute("SELECT control FROM rapid_jobs WHERE id = ?", (self._job_id,)).fetchone()
            return str(row["control"] or "") if row is not None else ""
        except Exception:
            return ""

    def _set_current(self, text: str) -> None:
        if self._conn is None:
            return
        try:
            with self._db_lock, transaction(self._conn):
                self._conn.execute(
                    "UPDATE rapid_jobs SET current_name = ?, heartbeat_at = ? WHERE id = ?",
                    (str(text or "")[:240], int(time.time()), self._job_id),
                )
        except Exception:
            pass

    def _save_item_state(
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
        bytes_sent: Optional[int] = None,
        sha1: str = "",
    ) -> None:
        assert self._conn is not None
        now = int(time.time())
        with self._db_lock, transaction(self._conn):
            if bytes_sent is not None:
                self._conn.execute(
                    "UPDATE rapid_job_items SET state=?, reason=?, fid=?, pickcode=?, dst_cid=?, "
                    "via=CASE WHEN ?<>'' THEN ? ELSE via END, "
                    "sha1=CASE WHEN ?<>'' THEN ? ELSE sha1 END, "
                    "defer_until=?, bytes_sent=?, attempts=attempts+1, updated_at=? WHERE id=?",
                    (
                        state,
                        reason[:300],
                        fid,
                        pickcode,
                        dst_cid,
                        via,
                        via,
                        sha1,
                        sha1,
                        int(defer_until or 0),
                        int(bytes_sent),
                        now,
                        int(item_id),
                    ),
                )
            else:
                self._conn.execute(
                    "UPDATE rapid_job_items SET state=?, reason=?, fid=?, pickcode=?, dst_cid=?, "
                    "via=CASE WHEN ?<>'' THEN ? ELSE via END, "
                    "sha1=CASE WHEN ?<>'' THEN ? ELSE sha1 END, "
                    "defer_until=?, attempts=attempts+1, updated_at=? WHERE id=?",
                    (
                        state,
                        reason[:300],
                        fid,
                        pickcode,
                        dst_cid,
                        via,
                        via,
                        sha1,
                        sha1,
                        int(defer_until or 0),
                        now,
                        int(item_id),
                    ),
                )
            rapid_job_recount(self._conn, self._job_id, in_tx=True)

    def _flush_fs_ops(self, *, force: bool = False) -> None:
        if not self._target_mappings or self._conn is None:
            return
        with self._meta_lock:
            if not self._fs_ops_buf:
                return
            if not force and len(self._fs_ops_buf) < 30 and (time.monotonic() - self._fs_ops_last_flush) < 8.0:
                return
            batch = list(self._fs_ops_buf)
            self._fs_ops_buf.clear()
            self._fs_ops_last_flush = time.monotonic()
        with self._db_lock, transaction(self._conn):
            for op in batch:
                fs_ops_add(self._conn, op, in_tx=True)
            self._conn.execute("UPDATE rapid_jobs SET fs_ops_seq = fs_ops_seq + 1 WHERE id = ?", (self._job_id,))

    def _maybe_hot_reload_limits(self) -> None:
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
                self._budget.update_limits(max_files=bk.max_files, lanes_per_file=bk.lanes_per_file, max_threads=bk.max_threads)
            if self._rate_lim is not None:
                self._rate_lim.set_mbps(bk.bwlimit_mbps)
            if self._quota is not None:
                self._quota.update_limits(daily_limit_bytes=bk.daily_limit_bytes, window_slack_min=bk.window_slack_min)
            self._log(f"[hub115-backup] 资源限制已热生效: 并发={bk.max_files}/10 | 限速={'不限' if bk.bwlimit_mbps <= 0 else f'{bk.bwlimit_mbps}MB/s'}")
        except Exception:
            pass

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

        t = threading.Thread(target=_hb, name=f"hub115-univ-hb-{self._job_id}", daemon=True)
        t.start()
        return t

    # ============================================================ 1. 源端扫描（Local / 115 / GDrive）

    def _scan_source(self) -> str:
        assert self._conn is not None
        with self._db_lock:
            already = bool(
                self._conn.execute(
                    "SELECT 1 FROM rapid_job_items WHERE job_id = ? LIMIT 1", (self._job_id,)
                ).fetchone()
            )
        if already:
            # 续跑：直接还原预期集合（供 sync 清理用）
            with self._db_lock:
                rows = self._conn.execute(
                    "SELECT rel_dir, name, state FROM rapid_job_items WHERE job_id = ?", (self._job_id,)
                ).fetchall()
            for r in rows:
                if str(r["state"]) in ("filtered", "skipped"):
                    continue
                rd = str(r["rel_dir"] or "").strip("/")
                nm = str(r["name"] or "")
                self._src_expected_keys.add((rd.casefold(), nm.casefold()))
                self._add_expected_dir_chain(rd)
            return "done"

        sk = self._src_ep["kind"]
        files: list[dict[str, Any]] = []
        if sk == "local":
            st, files = self._scan_local_source()
        elif sk == "115":
            assert self._api115 is not None
            root_nm = os.path.basename(str(self._src_ep.get("path") or "").rstrip("/"))
            st, files, _dirs = scan_115_tree(
                self._api115,
                str(self._src_ep["id"]),
                dir_mode=self._dir_mode,
                root_name=root_nm,
                file_filter=self._filter,
                check_control=self._read_control,
                on_progress=self._set_current,
            )
        elif sk == "gdrive":
            st, files = self._scan_gdrive_source()
        else:
            raise ValueError(f"不支持的源类型: {sk!r}")

        if st != "done":
            return st

        now = int(time.time())
        rows_ins: list[tuple[Any, ...]] = []
        for f in files:
            rdir = str(f.get("rel_dir") or "").strip("/")
            nm = str(f.get("name") or "").strip()
            if not nm:
                continue
            if self._dst_ep["kind"] == "115":
                nm = sanitize_115_name(nm)
            st_i = str(f.get("state") or "pending")
            if st_i not in ("filtered", "skipped"):
                self._src_expected_keys.add((rdir.casefold(), nm.casefold()))
                self._add_expected_dir_chain(rdir)
            rows_ins.append(
                (
                    self._job_id,
                    str(f.get("src_id") or ""),
                    rdir,
                    nm,
                    max(0, int(f.get("size") or 0)),
                    str(f.get("sha1") or "").upper(),
                    str(f.get("mime") or str(int(f.get("mtime") or 0))),
                    st_i,
                    str(f.get("reason") or ""),
                    now,
                )
            )

        with self._db_lock, transaction(self._conn):
            for i in range(0, len(rows_ins), 2000):
                self._conn.executemany(
                    "INSERT OR IGNORE INTO rapid_job_items("
                    "job_id, gd_id, rel_dir, name, size, sha1, mime, state, reason, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    rows_ins[i : i + 2000],
                )
            self._conn.execute("UPDATE rapid_jobs SET current_name = '', heartbeat_at = ? WHERE id = ?", (now, self._job_id))
            rapid_job_recount(self._conn, self._job_id, in_tx=True)

        self._log(f"[hub115-backup] 任务 #{self._job_id} 源端扫描完成 ({sk}): 共 {len(rows_ins)} 个文件")
        return "done"

    def _add_expected_dir_chain(self, rel_dir: str) -> None:
        rd = str(rel_dir or "").strip("/")
        if not rd:
            return
        parts = rd.split("/")
        for i in range(1, len(parts) + 1):
            self._src_expected_dirs.add("/".join(parts[:i]).casefold())

    def _scan_local_source(self) -> tuple[str, list[dict[str, Any]]]:
        lbs = LocalBrowseService(lambda: self._cfg)
        root_abs = lbs.assert_allowed_path(str(self._src_ep["path"]), must_exist=True, role="src")
        root_name = os.path.basename(root_abs.rstrip(os.sep))
        base_rel = root_name if self._dir_mode == "keep_root" else ""
        files: list[dict[str, Any]] = []
        q: deque[tuple[str, str, int]] = deque([(root_abs, base_rel, 0)])
        visited_real: set[str] = {os.path.realpath(root_abs)}
        scanned_d = 0

        while q:
            ctrl = self._read_control()
            if ctrl in ("pause", "cancel"):
                return ("cancelled" if ctrl == "cancel" else "paused"), files
            cur_abs, cur_rel, depth = q.popleft()
            scanned_d += 1
            if scanned_d == 1 or scanned_d % 20 == 0:
                self._set_current(f"扫描本机目录 ({scanned_d} 目录 / {len(files)} 文件)…")
            try:
                with os.scandir(cur_abs) as it:
                    entries = sorted(it, key=lambda e: e.name.casefold())
            except OSError as exc:
                self._log(f"[hub115-backup] 跳过无权访问的本机目录 {cur_abs}: {exc}")
                continue
            for entry in entries:
                try:
                    is_d = entry.is_dir(follow_symlinks=True)
                except OSError:
                    continue
                ep = os.path.normpath(entry.path)
                if is_d:
                    if depth >= 40:
                        continue
                    blk, _ = lbs.is_blocked(ep)
                    if blk:
                        continue
                    next_rel = (f"{cur_rel}/{entry.name}" if cur_rel else entry.name) if self._dir_mode != "flatten" else ""
                    skip_d, _ = self._filter.should_skip_dir(entry.name, next_rel)
                    if skip_d:
                        continue
                    rp = os.path.realpath(ep)
                    if rp in visited_real:
                        continue
                    visited_real.add(rp)
                    q.append((ep, next_rel, depth + 1))
                else:
                    try:
                        st = entry.stat(follow_symlinks=True)
                        sz = int(st.st_size)
                        mt = int(st.st_mtime)
                    except OSError:
                        continue
                    keep, why = self._filter.evaluate_file(entry.name, rel_dir=cur_rel, size=sz, mtime=mt)
                    state = "pending" if keep else "filtered"
                    reason = "" if keep else why
                    if keep and sz <= 0 and self._dst_ep["kind"] == "115":
                        state, reason = "no_sha1", "空文件 (0 B，115 不支持空文件秒传)"
                    files.append(
                        {
                            "src_id": ep,
                            "rel_dir": cur_rel,
                            "name": entry.name,
                            "size": sz,
                            "sha1": "",
                            "mtime": mt,
                            "state": state,
                            "reason": reason,
                        }
                    )
        return "done", files

    def _scan_gdrive_source(self) -> tuple[str, list[dict[str, Any]]]:
        assert self._gd_src is not None
        root_id = str(self._src_ep["id"] or "root")
        root_name = os.path.basename(str(self._src_ep.get("path") or "").rstrip("/"))
        start_rel = root_name if (self._dir_mode == "keep_root" and root_name and root_id != "root") else ""
        did = str(self._src_ep.get("shared_drive_id") or "")
        q: deque[tuple[str, str, int, str]] = deque([(root_id, start_rel, 0, did)])
        visited: set[str] = {root_id}
        files: list[dict[str, Any]] = []
        scanned = 0

        while q:
            ctrl = self._read_control()
            if ctrl in ("pause", "cancel"):
                return ("cancelled" if ctrl == "cancel" else "paused"), files
            fid, cur_rel, depth, cur_did = q.popleft()
            scanned += 1
            if scanned == 1 or scanned % 10 == 0:
                self._set_current(f"扫描 GD 目录 ({scanned} 目录 / {len(files)} 文件)…")
            tok = ""
            while True:
                page = self._gd_src.list_folder(
                    fid,
                    drive_id=cur_did,
                    corpus_kind="shared_drive" if cur_did else "my_drive",
                    page_token=tok,
                    page_size=1000,
                    order_by="",
                )
                for it in page["items"]:
                    if it.get("trashed"):
                        continue
                    nm = str(it.get("name") or "").strip()
                    if not nm:
                        continue
                    if it.get("is_dir"):
                        sub_id = str(it["id"])
                        if sub_id in visited or depth >= 40:
                            continue
                        next_rel = (f"{cur_rel}/{nm}" if cur_rel else nm) if self._dir_mode != "flatten" else ""
                        skip_d, _ = self._filter.should_skip_dir(nm, next_rel)
                        if skip_d:
                            continue
                        visited.add(sub_id)
                        q.append((sub_id, next_rel, depth + 1, str(it.get("drive_id") or cur_did or "")))
                    else:
                        if it.get("is_native_doc") or it.get("is_shortcut"):
                            continue
                        sz = max(0, int(it.get("size") or 0))
                        sha1 = str(it.get("sha1") or "").strip().upper()
                        mt = int(it.get("mtime") or 0)
                        keep, why = self._filter.evaluate_file(nm, rel_dir=cur_rel, size=sz, mtime=mt)
                        files.append(
                            {
                                "src_id": str(it["id"]),
                                "rel_dir": cur_rel,
                                "name": nm,
                                "size": sz,
                                "sha1": sha1,
                                "mtime": mt,
                                "state": "pending" if keep else "filtered",
                                "reason": "" if keep else why,
                            }
                        )
                tok = str(page.get("next_page_token") or "")
                if not tok:
                    break
        return "done", files

    # ============================================================ 2. 目标端快照预对比与目录确保

    def _preload_dest_snapshot(self) -> None:
        dk = self._dst_ep["kind"]
        if dk == "local":
            lbs = LocalBrowseService(lambda: self._cfg)
            root_abs = lbs.assert_allowed_path(str(self._dst_ep["path"]), must_exist=False, role="dst")
            os.makedirs(root_abs, exist_ok=True)
            self._dst_dir_cache[""] = root_abs
            q: deque[tuple[str, str]] = deque([(root_abs, "")])
            while q:
                cur_abs, cur_rel = q.popleft()
                try:
                    with os.scandir(cur_abs) as it:
                        for entry in it:
                            if entry.name.endswith(".hub115.part"):
                                continue
                            ep = os.path.normpath(entry.path)
                            if entry.is_dir(follow_symlinks=False):
                                nrel = f"{cur_rel}/{entry.name}" if cur_rel else entry.name
                                self._dst_dir_cache[nrel.casefold()] = ep
                                self._dst_dirs_existing[nrel.casefold()] = ep
                                q.append((ep, nrel))
                            else:
                                try:
                                    sz = int(entry.stat(follow_symlinks=False).st_size)
                                except OSError:
                                    sz = -1
                                self._dst_files_index.setdefault(cur_rel.casefold(), {})[entry.name.casefold()] = {
                                    "id": ep,
                                    "name": entry.name,
                                    "size": sz,
                                    "sha1": "",
                                }
                except OSError:
                    continue
        elif dk == "115":
            assert self._api115 is not None
            rcid = str(self._dst_ep["id"] or "0")
            self._dst_dir_cache[""] = rcid
            # 若目标目录在 115 下可平铺拉取，一次性载入避免逐目录 list
            try:
                self._set_current("加载 115 目标目录快照…")
                flat_dirs, flat_files = self._api115.iter_files_flat(rcid)
                id_to_rel: dict[str, str] = {rcid: ""}
                for d in flat_dirs:
                    cid_d = str(d.get("cid") or d.get("id") or "")
                    pid_d = str(d.get("pid") or "")
                    nm_d = str(d.get("name") or "")
                    if not cid_d or not nm_d:
                        continue
                    prel = id_to_rel.get(pid_d)
                    if prel is None:
                        continue
                    rel = f"{prel}/{nm_d}" if prel else nm_d
                    id_to_rel[cid_d] = rel
                    self._dst_dir_cache[rel.casefold()] = cid_d
                    self._dst_dirs_existing[rel.casefold()] = cid_d
                for f in flat_files:
                    pid_f = str(f.get("pid") or f.get("cid") or "")
                    nm_f = str(f.get("name") or "")
                    prel = id_to_rel.get(pid_f)
                    if prel is None or not nm_f:
                        continue
                    self._dst_files_index.setdefault(prel.casefold(), {})[nm_f.casefold()] = {
                        "id": str(f.get("fid") or f.get("id") or ""),
                        "pickcode": str(f.get("pickcode") or f.get("pc") or ""),
                        "name": nm_f,
                        "size": int(f.get("size") or 0),
                        "sha1": str(f.get("sha1") or "").upper(),
                    }
            except Exception as exc:
                self._log(f"[hub115-backup] 115 目标平铺快照失败（回退按目录列举）: {exc}")
        elif dk == "gdrive":
            assert self._gd_dst is not None
            root_id = str(self._dst_ep["id"] or "root")
            did = str(self._dst_ep.get("shared_drive_id") or "")
            self._dst_dir_cache[""] = root_id
            q_gd: deque[tuple[str, str, int]] = deque([(root_id, "", 0)])
            seen: set[str] = {root_id}
            while q_gd:
                fid, cur_rel, depth = q_gd.popleft()
                if depth > 25:
                    continue
                tok = ""
                while True:
                    page = self._gd_dst.list_folder(
                        fid,
                        drive_id=did,
                        corpus_kind="shared_drive" if did else "my_drive",
                        page_token=tok,
                        page_size=1000,
                        order_by="",
                    )
                    for it in page["items"]:
                        if it.get("trashed"):
                            continue
                        nm = str(it.get("name") or "")
                        if not nm:
                            continue
                        if it.get("is_dir"):
                            sid = str(it["id"])
                            if sid not in seen:
                                seen.add(sid)
                                nrel = f"{cur_rel}/{nm}" if cur_rel else nm
                                self._dst_dir_cache[nrel.casefold()] = sid
                                self._dst_dirs_existing[nrel.casefold()] = sid
                                q_gd.append((sid, nrel, depth + 1))
                        else:
                            self._dst_files_index.setdefault(cur_rel.casefold(), {})[nm.casefold()] = {
                                "id": str(it["id"]),
                                "name": nm,
                                "size": int(it.get("size") or 0),
                                "sha1": str(it.get("sha1") or "").upper(),
                            }
                    tok = str(page.get("next_page_token") or "")
                    if not tok:
                        break

    def _ensure_dest_dir(self, rel_dir: str) -> str:
        rd = str(rel_dir or "").strip("/")
        key = rd.casefold()
        with self._meta_lock:
            hit = self._dst_dir_cache.get(key)
            if hit is not None:
                return hit
            lk = self._dst_dir_locks.setdefault(key, threading.Lock())

        with lk:
            with self._meta_lock:
                hit2 = self._dst_dir_cache.get(key)
                if hit2 is not None:
                    return hit2
            parent_rel, leaf = rd.rsplit("/", 1) if "/" in rd else ("", rd)
            parent_id = self._ensure_dest_dir(parent_rel)
            dk = self._dst_ep["kind"]
            if dk == "local":
                target = os.path.normpath(os.path.join(parent_id, leaf))
                os.makedirs(target, exist_ok=True)
                new_id = target
            elif dk == "115":
                assert self._api115 is not None
                cid_new = self._api115.ensure_dir(parent_id, leaf)
                new_id = str(cid_new)
            elif dk == "gdrive":
                assert self._gd_writer is not None
                res = self._gd_writer.create_folder(parent_id, leaf)
                new_id = str(res["id"])
            else:
                raise ValueError(f"不支持的目标类型: {dk!r}")
            with self._meta_lock:
                self._dst_dir_cache[key] = new_id
            return new_id

    # ============================================================ 3. 源流适配器

    def _open_src_reader(self, src_id: str, size: int) -> tuple[Callable[[int, int, bytearray], int], Callable[[], None]]:
        """返回 (read_exact_at(offset, want, buf)->got, close_fn)。"""
        sk = self._src_ep["kind"]
        if sk == "local":
            fp = open(src_id, "rb")
            pos = [0]

            def _read_local(offset: int, want: int, buf: bytearray) -> int:
                if pos[0] != offset:
                    fp.seek(offset)
                    pos[0] = offset
                mv = memoryview(buf)
                got = 0
                while got < want:
                    step = min(_HASH_CHUNK, want - got)
                    n = fp.readinto(mv[got : got + step])
                    if not n:
                        break
                    got += n
                    pos[0] += n
                return got

            return _read_local, fp.close

        if sk == "115":
            assert self._api115 is not None
            reader = P115StreamReader(self._api115, src_id, expected_size=size, timeout=60.0)

            def _read_115(offset: int, want: int, buf: bytearray) -> int:
                return reader.read_exact_at(offset, want, buf, check_stop=self._read_control)

            return _read_115, reader.close

        if sk == "gdrive":
            assert self._gd_src is not None
            holder: list[Any] = [None]
            pos_g = [0]

            def _close_gd() -> None:
                if holder[0] is not None:
                    try:
                        holder[0].abort()
                    except Exception:
                        pass
                    holder[0] = None

            def _read_gd(offset: int, want: int, buf: bytearray) -> int:
                mv = memoryview(buf)
                got = 0
                retries = 0
                while got < want:
                    ctrl = self._read_control()
                    if ctrl in ("pause", "cancel"):
                        raise InterruptedError(ctrl)
                    t_off = offset + got
                    if holder[0] is None or pos_g[0] != t_off:
                        _close_gd()
                        holder[0] = self._gd_src.open_stream(src_id, offset=t_off, expected_size=size, timeout=60.0)
                        pos_g[0] = t_off
                    step = min(_HASH_CHUNK, want - got)
                    try:
                        n = int(holder[0].readinto(mv[got : got + step]) or 0)
                    except Exception as exc:
                        _close_gd()
                        retries += 1
                        if retries > 5:
                            raise GDriveApiError(f"GD 下载流多次中断: {exc}", retryable=True) from exc
                        time.sleep(min(8.0, 0.8 * (2 ** (retries - 1))))
                        continue
                    if n <= 0:
                        _close_gd()
                        if t_off >= size and size > 0:
                            break
                        retries += 1
                        if retries > 4:
                            raise GDriveApiError(f"GD 下载流提前结束 ({t_off}/{size})", retryable=True)
                        time.sleep(1.0)
                        continue
                    got += n
                    pos_g[0] += n
                return got

            return _read_gd, _close_gd

        raise ValueError(f"不支持的源类型: {sk!r}")

    # ============================================================ 4. 单文件传输执行（按目标类型分流）

    def _resolve_conflict(self, rel_dir: str, name: str, size: int, sha1: str) -> tuple[str, str, Optional[dict[str, Any]]]:
        """返回 (action: 'skip'|'proceed', final_name, existing_entry_or_None)。"""
        with self._meta_lock:
            dmap = self._dst_files_index.get(rel_dir.casefold()) or {}
            ex = dmap.get(name.casefold())
        if ex is None:
            return "proceed", name, None

        ex_sz = int(ex.get("size") or -1)
        ex_sha = str(ex.get("sha1") or "").upper()
        # 同名同 SHA-1 直接跳过（若目标为本机则按需核对本机 SHA-1）
        if ex_sz == size and size >= 0:
            if sha1 and ex_sha and sha1 == ex_sha:
                return "skip", name, ex
            if self._dst_ep["kind"] == "local" and sha1 and ex.get("id") and os.path.isfile(str(ex["id"])):
                try:
                    loc_sha, _, _ = _hash_local_file(str(ex["id"]), stop_event=self._stop_event, check_ctrl=self._read_control)
                    if loc_sha == sha1:
                        return "skip", name, ex
                except InterruptedError:
                    raise
                except Exception:
                    pass
            elif not sha1 and self._dst_ep["kind"] in ("local", "gdrive") and ex_sz == size:
                # 双方均无 SHA-1 且同名同大小视为已存在
                return "skip", name, ex

        if self._conflict == "skip":
            return "skip", name, ex
        if self._conflict == "rename":
            stem, ext = _split_name_ext(name)
            with self._meta_lock:
                dmap2 = self._dst_files_index.get(rel_dir.casefold()) or {}
                for idx in range(1, 100):
                    cand = f"{stem} ({idx}){ext}"
                    if cand.casefold() not in dmap2:
                        return "proceed", cand, None
        return "proceed", name, ex

    def _process_one_item(self, item: dict[str, Any]) -> None:
        assert self._budget is not None
        item_id = int(item["id"])
        src_id = str(item["gd_id"])
        rel_dir = str(item["rel_dir"] or "").strip("/")
        name = str(item["name"])
        size = max(0, int(item["size"] or 0))
        sha1 = str(item["sha1"] or "").strip().upper()
        mtime = 0
        try:
            mtime = int(str(item.get("mime") or "0"))
        except ValueError:
            mtime = 0

        if not self._budget.acquire_file_base(self._stop_event):
            return
        try:
            ctrl = self._read_control()
            if ctrl in ("pause", "cancel") or self._stop_event.is_set():
                return

            # 本机源按需在工作线程并发算 SHA-1（用于 115 秒传与端到端完整性校验）
            preid = ""
            if self._src_ep["kind"] == "local" and not sha1:
                if not os.path.isfile(src_id):
                    self._save_item_state(item_id, state="failed", reason=f"本机源文件不存在: {src_id}")
                    return
                sha1, preid, real_sz = _hash_local_file(src_id, stop_event=self._stop_event, check_ctrl=self._read_control)
                size = real_sz

            act, final_name, existing = self._resolve_conflict(rel_dir, name, size, sha1)
            if act == "skip":
                why = "目标已存在同名同内容文件（跳过）" if (existing and int(existing.get("size") or -1) == size) else "冲突策略=跳过"
                self._save_item_state(
                    item_id,
                    state="exists",
                    reason=why,
                    fid=str((existing or {}).get("id") or ""),
                    pickcode=str((existing or {}).get("pickcode") or ""),
                    sha1=sha1,
                )
                return

            dst_parent = self._ensure_dest_dir(rel_dir)
            dk = self._dst_ep["kind"]
            if dk == "115":
                self._transfer_to_115(item_id, src_id, rel_dir, final_name, dst_parent, size, sha1, preid, existing)
            elif dk == "gdrive":
                self._transfer_to_gdrive(item_id, src_id, rel_dir, final_name, dst_parent, size, sha1, existing)
            elif dk == "local":
                self._transfer_to_local(item_id, src_id, rel_dir, final_name, dst_parent, size, sha1, mtime, existing)
        except InterruptedError:
            self._save_item_state(item_id, state="need_upload", reason="任务暂停/取消，保留待续传")
        except GDriveUploadQuotaError as exc:
            self._save_item_state(
                item_id,
                state="quota_deferred",
                reason=str(exc)[:260],
                defer_until=int(time.time()) + 6 * 3600,
            )
        except GDriveAuthError as exc:
            self._save_item_state(item_id, state="failed", reason=f"GD 认证失效: {exc}")
            if exc.invalid_grant:
                self._stop_event.set()
        except BatchFatalError as exc:
            self._save_item_state(item_id, state="failed", reason=f"115 主账号失效: {exc}")
            self._stop_event.set()
        except Exception as exc:
            self._save_item_state(item_id, state="failed", reason=f"传输异常: {type(exc).__name__}: {exc}"[:260])
        finally:
            if self._telemetry is not None:
                self._telemetry.finish_item(item_id)
            self._budget.release_file_base()

    # ---------- 目标 1：上传到 115（local → 115：秒传优先 + OSS sequential+sha1 + 24h 防封熔断） ----------
    def _transfer_to_115(
        self,
        item_id: int,
        src_id: str,
        rel_dir: str,
        final_name: str,
        dst_cid: str,
        size: int,
        sha1: str,
        preid: str,
        existing: Optional[dict[str, Any]],
    ) -> None:
        assert self._api115 is not None and self._quota is not None and self._conn is not None
        if size <= 0 or len(sha1) != 40:
            self._save_item_state(item_id, state="no_sha1", reason="空文件或缺少 SHA-1，无法上传到 115")
            return

        # 若同名覆盖，先删旧 115 文件（或采用上传后替换）
        if existing is not None and self._conflict == "replace" and existing.get("id"):
            try:
                self._api115.delete_files([str(existing["id"])])
            except Exception:
                pass

        # 1) 115 4.0 秒传优先（0 配额消耗！）
        ir = self._api115.upload_init_full(
            filename=final_name,
            sha1=sha1,
            filesize=size,
            pid=dst_cid,
            preid=preid,
            read_range_fn=(lambda sc: _read_local_range(src_id, sc)) if self._src_ep["kind"] == "local" else None,
        )
        st_i = int(ir.get("status") or 0)
        if st_i == 2:
            fid = str(ir.get("file_id") or "")
            pc = str(ir.get("pickcode") or "")
            self._save_item_state(item_id, state="ok", via="rapid", reason="115 4.0 秒传命中（0 实体流量）", fid=fid, pickcode=pc, dst_cid=dst_cid, sha1=sha1)
            self._record_115_fs_op(dst_cid, fid, pc, final_name, sha1, size)
            return
        if self._transfer_mode == "rapid_only":
            self._save_item_state(item_id, state="miss", reason="纯秒传模式：115 秒传未命中（跳过）", dst_cid=dst_cid, sha1=sha1)
            return
        if st_i != 1:
            self._save_item_state(item_id, state="failed", reason=f"115 初始化上传异常 status={st_i}: {ir.get('statusmsg') or ''}", dst_cid=dst_cid, sha1=sha1)
            return

        bucket = str(ir.get("bucket") or "").strip()
        obj_key = str(ir.get("object") or "").strip()
        cb_dict = dict(ir.get("callback") or {})
        cb_str = str(cb_dict.get("callback") or "")
        cbv_str = str(cb_dict.get("callback_var") or "")
        part_size = compute_part_size(size, self._cfg.backup.part_size_mb)

        # 2) 24h 滚动配额预占（默认 750 GB / 代码硬顶 790 GB）
        try:
            with self._db_lock:
                res_id, defer_ts = self._quota.reserve_file(
                    self._conn,
                    uid=self._uid,
                    job_id=self._job_id,
                    item_id=item_id,
                    filesize=size,
                    part_size=part_size,
                )
        except FileExceedsDailyLimitError as exc:
            self._save_item_state(item_id, state="too_large", reason=str(exc), dst_cid=dst_cid, sha1=sha1)
            return
        if res_id is None:
            self._save_item_state(item_id, state="quota_deferred", reason="24h 实体上传配额不足，延后自动续传", defer_until=defer_ts, dst_cid=dst_cid, sha1=sha1)
            return

        assert self._oss is not None
        telem = self._telemetry
        self._save_item_state(item_id, state="uploading", reason="本机流式读取 + 115 OSS 分片上传中", dst_cid=dst_cid, sha1=sha1)
        if telem is not None:
            telem.start_item(
                item_id=item_id,
                name=final_name,
                rel_dir=rel_dir,
                drive_name=str(self._src_ep.get("drive_name") or "本机目录"),
                dst_path=str(self._dst_ep.get("path") or "/"),
                src_kind=self._src_ep["kind"],
                dst_kind="115",
                size=size,
                part_size=part_size,
                lanes=1,
            )
            telem.set_phase(item_id, "transferring")

        bytes_sent_tot = 0
        quota_hit = [0]

        def _before_put(nb: int) -> None:
            nonlocal bytes_sent_tot
            if nb <= 0:
                return
            with self._db_lock:
                ok_q, def_t = self._quota.consume_part_before_put(self._conn, uid=self._uid, reservation_id=int(res_id), part_bytes=int(nb))
            if not ok_q:
                quota_hit[0] = int(def_t or 0)
                raise RuntimeError("__QUOTA_STOP__")
            bytes_sent_tot += int(nb)

        read_fn, close_src = self._open_src_reader(src_id, size)
        upload_id = ""
        try:
            if size < SIMPLE_PUT_THRESHOLD:
                buf = bytearray(size)
                n = read_fn(0, size, buf)
                if telem is not None:
                    telem.on_dl_bytes(item_id, n)
                if self._rate_lim is not None:
                    self._rate_lim.wait(n, self._stop_event)
                md5_b64 = base64.b64encode(hashlib.md5(memoryview(buf)[:n]).digest()).decode("ascii")
                cb_res = self._oss.put_object_simple(
                    bucket,
                    obj_key,
                    memoryview(buf)[:n],
                    callback=cb_str,
                    callback_var=cbv_str,
                    md5_b64=md5_b64,
                    before_send=_before_put,
                    on_progress=(lambda nb: telem.on_up_bytes(item_id, 1, nb)) if telem is not None else None,
                    on_attempt_start=(lambda: telem.on_part_attempt_start(item_id, 1)) if telem is not None else None,
                )
                if telem is not None:
                    telem.on_part_committed(item_id, 1, n)
                fid = str(cb_res.get("file_id") or "")
                pc = str(cb_res.get("pickcode") or "")
                self._save_item_state(item_id, state="ok", via="upload", reason="实体上传完成 (Simple PUT)", fid=fid, pickcode=pc, dst_cid=dst_cid, bytes_sent=bytes_sent_tot, sha1=sha1)
                self._record_115_fs_op(dst_cid, fid, pc, final_name, sha1, size)
                return

            upload_id = self._oss.initiate(bucket, obj_key, enable_sha1=True, sequential=True)
            # 双缓冲异步预读队列：读取+MD5 与 OSS 发送完全重叠
            part_q: queue.Queue[Optional[tuple[int, bytearray, int, str]]] = queue.Queue(maxsize=2)
            pipe_stop = threading.Event()
            prod_err: list[Exception] = []

            def _producer() -> None:
                try:
                    off = 0
                    pno = 1
                    while off < size and not pipe_stop.is_set():
                        if self._stop_event.is_set() or self._read_control() in ("pause", "cancel"):
                            pipe_stop.set()
                            break
                        want = min(part_size, size - off)
                        b = bytearray(want)
                        got = read_fn(off, want, b)
                        if got <= 0:
                            raise RuntimeError(f"源文件提前结束 ({off}/{size})")
                        if telem is not None:
                            telem.on_dl_bytes(item_id, got)
                        if self._rate_lim is not None:
                            self._rate_lim.wait(got, self._stop_event)
                        md5_b64 = base64.b64encode(hashlib.md5(memoryview(b)[:got]).digest()).decode("ascii")
                        while not pipe_stop.is_set():
                            try:
                                part_q.put((pno, b, got, md5_b64), timeout=0.5)
                                break
                            except queue.Full:
                                if self._stop_event.is_set() or self._read_control() in ("pause", "cancel"):
                                    pipe_stop.set()
                                    break
                        off += got
                        pno += 1
                except Exception as exc:
                    prod_err.append(exc)
                    pipe_stop.set()
                finally:
                    part_q.put(None)

            pt = threading.Thread(target=_producer, daemon=True)
            pt.start()
            parts_done: list[tuple[int, str]] = []
            try:
                while True:
                    itm = part_q.get()
                    if itm is None:
                        break
                    pno, b, got, md5_b64 = itm
                    if pipe_stop.is_set():
                        continue
                    etag = self._oss.upload_part(
                        bucket,
                        obj_key,
                        upload_id,
                        pno,
                        memoryview(b)[:got],
                        md5_b64=md5_b64,
                        before_send=_before_put,
                        on_progress=(lambda nb, _p=pno: telem.on_up_bytes(item_id, _p, nb)) if telem is not None else None,
                        on_attempt_start=(lambda _p=pno: telem.on_part_attempt_start(item_id, _p)) if telem is not None else None,
                    )
                    parts_done.append((pno, etag))
                    if telem is not None:
                        telem.on_part_committed(item_id, pno, got)
            except Exception:
                pipe_stop.set()
                raise
            finally:
                pt.join(timeout=5.0)

            if prod_err:
                raise prod_err[0]
            if self._stop_event.is_set() or self._read_control() in ("pause", "cancel"):
                self._oss.abort(bucket, obj_key, upload_id)
                raise InterruptedError(self._read_control() or "pause")

            if telem is not None:
                telem.set_phase(item_id, "completing")
            cb_res = self._oss.complete(bucket, obj_key, upload_id, parts_done, callback=cb_str, callback_var=cbv_str)
            fid = str(cb_res.get("file_id") or "")
            pc = str(cb_res.get("pickcode") or "")
            self._save_item_state(item_id, state="ok", via="upload", reason=f"实体分片上传完成 ({len(parts_done)} 片)", fid=fid, pickcode=pc, dst_cid=dst_cid, bytes_sent=bytes_sent_tot, sha1=sha1)
            self._record_115_fs_op(dst_cid, fid, pc, final_name, sha1, size)
        except RuntimeError as exc:
            if str(exc) == "__QUOTA_STOP__":
                if upload_id:
                    self._oss.abort(bucket, obj_key, upload_id)
                self._save_item_state(item_id, state="quota_deferred", reason="触发 24h 配额硬熔断，等待额度释放自动续传", defer_until=quota_hit[0], dst_cid=dst_cid, bytes_sent=bytes_sent_tot, sha1=sha1)
                return
            raise
        except OssError as exc:
            if exc.status_code == 203:
                self._save_item_state(item_id, state="uncertain", reason=f"OSS 已合并但 115 回调异常 (203): {str(exc)[:180]}", dst_cid=dst_cid, bytes_sent=bytes_sent_tot, sha1=sha1)
                return
            if upload_id:
                self._oss.abort(bucket, obj_key, upload_id)
            raise
        finally:
            close_src()
            with self._db_lock:
                self._quota.release_reservation(self._conn, res_id)

    def _record_115_fs_op(self, dst_cid: str, fid: str, pc: str, name: str, sha1: str, size: int) -> None:
        if not self._target_mappings or not fid:
            return
        with self._meta_lock:
            self._fs_ops_buf.append(
                {
                    "kind": "file",
                    "is_dir": False,
                    "fid": fid,
                    "pid": dst_cid,
                    "new_pid": dst_cid,
                    "name": name,
                    "new_name": name,
                    "sha1": sha1,
                    "size": size,
                    "pickcode": pc,
                }
            )
        self._flush_fs_ops(force=False)

    # ---------- 目标 2：上传到 Google Drive（115/本机/GD → GD Resumable 分片直传） ----------
    def _transfer_to_gdrive(
        self,
        item_id: int,
        src_id: str,
        rel_dir: str,
        final_name: str,
        dst_parent_id: str,
        size: int,
        sha1: str,
        existing: Optional[dict[str, Any]],
    ) -> None:
        assert self._gd_writer is not None
        telem = self._telemetry
        chunk_mb = max(8, min(64, int(self._cfg.backup.part_size_mb or 16)))
        chunk_bytes = chunk_mb * 1024 * 1024
        self._save_item_state(item_id, state="uploading", reason="流式读取 + Google Drive 分片上传中", dst_cid=dst_parent_id, sha1=sha1)
        if telem is not None:
            telem.start_item(
                item_id=item_id,
                name=final_name,
                rel_dir=rel_dir,
                drive_name=str(self._src_ep.get("drive_name") or self._src_ep["kind"]),
                dst_path=str(self._dst_ep.get("path") or "/"),
                src_kind=self._src_ep["kind"],
                dst_kind="gdrive",
                size=size,
                part_size=chunk_bytes,
                lanes=1,
            )
            telem.set_phase(item_id, "transferring")

        read_fn, close_src = self._open_src_reader(src_id, size)
        try:
            def _read_tracked(offset: int, want: int, buf: bytearray) -> int:
                got = read_fn(offset, want, buf)
                if got > 0:
                    if telem is not None:
                        telem.on_dl_bytes(item_id, got)
                    if self._rate_lim is not None:
                        self._rate_lim.wait(got, self._stop_event)
                return got

            cur_part = [1]

            def _on_up(nb: int) -> None:
                if telem is not None:
                    telem.on_up_bytes(item_id, cur_part[0], nb)

            def _on_commit(pno: int, length: int) -> None:
                cur_part[0] = pno + 1
                if telem is not None:
                    telem.on_part_committed(item_id, pno, length)

            ex_id = str(existing["id"]) if (existing is not None and self._conflict == "replace" and existing.get("id")) else ""
            meta = self._gd_writer.upload_stream(
                parent_id=dst_parent_id,
                filename=final_name,
                size=size,
                read_chunk_at=_read_tracked,
                existing_file_id=ex_id,
                chunk_mb=chunk_mb,
                stop_event=self._stop_event,
                check_control=self._read_control,
                on_progress=_on_up,
                on_chunk_committed=_on_commit,
            )
            new_id = str(meta.get("id") or ex_id or "")
            new_sha = str(meta.get("sha1Checksum") or sha1 or "").upper()
            self._save_item_state(
                item_id,
                state="ok",
                via="upload",
                reason="Google Drive 分片上传完成",
                fid=new_id,
                dst_cid=dst_parent_id,
                bytes_sent=size,
                sha1=new_sha,
            )
        finally:
            close_src()

    # ---------- 目标 3：下载/同步到本机目录（115/GD/本机 → 本机原子校验落盘） ----------
    def _transfer_to_local(
        self,
        item_id: int,
        src_id: str,
        rel_dir: str,
        final_name: str,
        dst_dir_abs: str,
        size: int,
        sha1: str,
        mtime: int,
        existing: Optional[dict[str, Any]],
    ) -> None:
        telem = self._telemetry
        dst_final = os.path.normpath(os.path.join(dst_dir_abs, final_name))
        dst_part = dst_final + ".hub115.part"
        part_sz = 16 * 1024 * 1024
        self._save_item_state(item_id, state="uploading", reason="流式下载写入本机中", dst_cid=dst_dir_abs, sha1=sha1)
        if telem is not None:
            telem.start_item(
                item_id=item_id,
                name=final_name,
                rel_dir=rel_dir,
                drive_name=str(self._src_ep.get("drive_name") or self._src_ep["kind"]),
                dst_path=str(self._dst_ep.get("path") or "/"),
                src_kind=self._src_ep["kind"],
                dst_kind="local",
                size=size,
                part_size=part_sz,
                lanes=1,
            )
            telem.set_phase(item_id, "transferring")

        read_fn, close_src = self._open_src_reader(src_id, size)
        try:
            sha_h = hashlib.sha1()
            buf = bytearray(_HASH_CHUNK)
            off = 0
            pno = 1
            p_acc = 0
            with open(dst_part, "wb") as out_f:
                while off < size:
                    if self._stop_event.is_set() or self._read_control() in ("pause", "cancel"):
                        raise InterruptedError(self._read_control() or "pause")
                    want = min(len(buf), size - off)
                    got = read_fn(off, want, buf)
                    if got <= 0:
                        break
                    mv = memoryview(buf)[:got]
                    if telem is not None:
                        telem.on_dl_bytes(item_id, got)
                    if self._rate_lim is not None:
                        self._rate_lim.wait(got, self._stop_event)
                    sha_h.update(mv)
                    out_f.write(mv)
                    if telem is not None:
                        telem.on_up_bytes(item_id, pno, got)
                    off += got
                    p_acc += got
                    if p_acc >= part_sz:
                        if telem is not None:
                            telem.on_part_committed(item_id, pno, p_acc)
                        pno += 1
                        p_acc = 0
            if off != size and size > 0:
                raise RuntimeError(f"下载长度不完整 ({off}/{size})")
            calc_sha = sha_h.hexdigest().upper()
            if sha1 and len(sha1) == 40 and calc_sha != sha1:
                try:
                    os.remove(dst_part)
                except OSError:
                    pass
                raise RuntimeError(f"落盘 SHA-1 校验不一致 (期望 {sha1[:10]} 实得 {calc_sha[:10]})")
            os.replace(dst_part, dst_final)
            if mtime > 0:
                try:
                    os.utime(dst_final, (mtime, mtime))
                except OSError:
                    pass
            self._save_item_state(
                item_id,
                state="ok",
                via="upload",
                reason="已下载校验并落盘本机",
                fid=dst_final,
                dst_cid=dst_dir_abs,
                bytes_sent=off,
                sha1=calc_sha,
            )
        except Exception:
            try:
                if os.path.exists(dst_part):
                    os.remove(dst_part)
            except OSError:
                pass
            raise
        finally:
            close_src()

    # ============================================================ 5. 严格镜像 sync 多余项清理

    def _prune_mirror_extras(self) -> None:
        if self._sync_mode != "sync" or self._conn is None:
            return
        # 严格守卫：只要有任何失败/待核对/延后/未完成项，整条规则暂缓清理目标多余文件防误删！
        with self._db_lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM rapid_job_items WHERE job_id=? AND state IN ('pending','uploading','need_upload','quota_deferred','failed','too_large','uncertain','miss')",
                (self._job_id,),
            ).fetchone()
        pending_bad = int(row[0] or 0) if row is not None else 0
        if pending_bad > 0:
            self._sync_stats["prune_held"] = f"安全保护：存在 {pending_bad} 个未完成/延后/失败项，暂缓清理目标多余文件"
            self._log(f"[hub115-backup] {self._sync_stats['prune_held']}")
            return

        dk = self._dst_ep["kind"]
        pruned_f = 0
        pruned_d = 0
        # 1) 删除多余文件
        del_ids_115: list[str] = []
        for rdir_cf, fmap in self._dst_files_index.items():
            for nm_cf, ent in fmap.items():
                if (rdir_cf, nm_cf) in self._src_expected_keys:
                    continue
                if dk == "local":
                    try:
                        os.remove(str(ent["id"]))
                        pruned_f += 1
                    except OSError:
                        pass
                elif dk == "gdrive" and self._gd_writer is not None:
                    try:
                        self._gd_writer.trash_file(str(ent["id"]))
                        pruned_f += 1
                    except Exception:
                        pass
                elif dk == "115" and ent.get("id"):
                    del_ids_115.append(str(ent["id"]))

        if del_ids_115 and self._api115 is not None:
            for i in range(0, len(del_ids_115), 200):
                try:
                    self._api115.delete_files(del_ids_115[i : i + 200])
                    pruned_f += len(del_ids_115[i : i + 200])
                except Exception:
                    pass

        # 2) 按深度从深到浅清理空目录
        if self._clean_empty:
            extra_dirs = sorted(
                [(k, v) for k, v in self._dst_dirs_existing.items() if k not in self._src_expected_dirs],
                key=lambda kv: (-kv[0].count("/"), kv[0]),
            )
            del_dirs_115: list[str] = []
            for _k, did in extra_dirs:
                if dk == "local":
                    try:
                        os.rmdir(str(did))
                        pruned_d += 1
                    except OSError:
                        pass
                elif dk == "gdrive" and self._gd_writer is not None:
                    try:
                        self._gd_writer.trash_file(str(did))
                        pruned_d += 1
                    except Exception:
                        pass
                elif dk == "115":
                    del_dirs_115.append(str(did))
            if del_dirs_115 and self._api115 is not None:
                for i in range(0, len(del_dirs_115), 200):
                    try:
                        self._api115.delete_files(del_dirs_115[i : i + 200])
                        pruned_d += len(del_dirs_115[i : i + 200])
                    except Exception:
                        pass

        self._sync_stats["pruned_files"] = pruned_f
        self._sync_stats["pruned_dirs"] = pruned_d
        if pruned_f or pruned_d:
            self._log(f"[hub115-backup] 镜像清理完成：已清理 {pruned_f} 文件 / {pruned_d} 空目录")

    # ============================================================ 6. 主入口生命周期

    def _init_clients(self) -> None:
        sk = self._src_ep["kind"]
        dk = self._dst_ep["kind"]
        need_115 = (sk == "115" or dk == "115")
        if need_115:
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
            self._api115 = api
            self._gate115 = gate
            if dk == "115":
                self._oss = OssMultipartClient(lambda force: api.get_upload_token(force_refresh=force))
                self._quota = QuotaLedger(
                    daily_limit_bytes=self._cfg.backup.daily_limit_bytes,
                    window_slack_min=self._cfg.backup.window_slack_min,
                )

        if sk == "gdrive" or dk == "gdrive":
            reg = CloudRegistry(lambda: self._cfg)

            def _make_gd(did: int) -> GDriveClient:
                rt = reg.get_drive_runtime(did)
                return GDriveClient(
                    client_id=rt.client_id,
                    client_secret=rt.client_secret,
                    refresh_token=rt.refresh_token,
                    proxy=rt.proxy,
                    rate=rt.rate,
                    on_refresh_token_rotated=lambda nrt: reg.update_refresh_token(did, nrt),
                    on_auth_expired=lambda msg: reg.update_status(did, status="auth_expired", last_error=msg),
                )

            if sk == "gdrive":
                self._gd_src = _make_gd(int(self._src_ep["drive_id"]))
            if dk == "gdrive":
                if sk == "gdrive" and int(self._src_ep["drive_id"]) == int(self._dst_ep["drive_id"]):
                    self._gd_dst = self._gd_src
                else:
                    self._gd_dst = _make_gd(int(self._dst_ep["drive_id"]))
                assert self._gd_dst is not None
                self._gd_writer = GDriveWriter(self._gd_dst)

    def run(self) -> int:
        self._cfg.db_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            proc_guard = acquire_lock_with_wait(
                _RAPID_SINGLETON_LOCK,
                lock_dir=self._cfg.db_path.parent,
                wait_seconds=0.0,
                busy_exc_cls=AccountLockBusyError,
                label="跨云备份单任务锁",
            )
        except AccountLockBusyError:
            return 75

        prev_sigterm = None
        if threading.current_thread() is threading.main_thread() and hasattr(signal, "SIGTERM"):
            try:
                prev_sigterm = signal.signal(signal.SIGTERM, lambda _s, _f: self._stop_event.set())
            except Exception:
                prev_sigterm = None

        conn = connect(self._cfg.db_path, readonly=False, check_same_thread=False)
        self._conn = conn
        hb_stop = threading.Event()
        hb_thread: Optional[threading.Thread] = None
        try:
            job = rapid_job_get(conn, self._job_id)
            if job is None:
                return 1
            now = int(time.time())
            with transaction(conn):
                claimed = conn.execute(
                    "UPDATE rapid_jobs SET state='scanning', pid=?, started_at=COALESCE(started_at, ?), heartbeat_at=?, error='' "
                    "WHERE id=? AND state IN ('queued','paused')",
                    (os.getpid(), now, now, self._job_id),
                ).rowcount
            if claimed == 0:
                return 1

            self._src_ep, self._dst_ep = extract_job_endpoints(job)
            opts = job.get("options") if isinstance(job.get("options"), dict) else {}
            self._rule_id = int(job["rule_id"]) if job.get("rule_id") is not None else None
            self._target_mappings = list(job.get("target_mappings_list") or [])
            self._transfer_mode = str(opts.get("transfer_mode") or "rapid_then_upload").strip().lower()
            self._sync_mode = str(opts.get("sync_mode") or "copy").strip().lower()
            self._dir_mode = str(opts.get("dir_mode") or "contents").strip().lower()
            self._conflict = str(opts.get("conflict") or "replace").strip().lower()
            self._clean_empty = bool(opts.get("clean_empty_dirs", True))
            filt_raw = opts.get("filters") if isinstance(opts.get("filters"), Mapping) else {}
            if not filt_raw and opts.get("file_filter"):
                filt_raw = {"preset": opts.get("file_filter")}
            self._filter = BackupFileFilter(
                filt_raw,
                video_exts=self._cfg.filters.video_exts,
                sub_exts=self._cfg.subtitles.exts,
            )

            bk = self._cfg.backup
            self._last_lim_sig = (bk.max_files, bk.lanes_per_file, bk.max_threads, bk.bwlimit_mbps, bk.daily_limit_bytes, bk.window_slack_min)
            self._budget = TransferBudget(max_files=bk.max_files, lanes_per_file=1, max_threads=bk.max_threads)
            self._rate_lim = ByteRateLimiter(bk.bwlimit_mbps)
            self._telemetry = TransferTelemetry(self._cfg.db_path, job_id=self._job_id)

            hb_thread = self._start_heartbeat(hb_stop)
            self._log(
                f"[hub115-backup] 启动全向备份任务 #{self._job_id}: "
                f"{self._src_ep['kind']}:{self._src_ep['path']} -> {self._dst_ep['kind']}:{self._dst_ep['path']} "
                f"(sync={self._sync_mode}, conflict={self._conflict}, 并发={bk.max_files})"
            )

            self._init_clients()
            if self._quota is not None:
                with self._db_lock:
                    self._quota.gc_stale(conn)

            # 阶段 1：源扫描
            scan_st = self._scan_source()
            if scan_st in ("paused", "cancelled"):
                with self._db_lock, transaction(conn):
                    conn.execute(
                        "UPDATE rapid_jobs SET state=?, control='', pid=NULL, finished_at=? WHERE id=?",
                        (scan_st, int(time.time()) if scan_st == "cancelled" else None, self._job_id),
                    )
                return 0

            # 阶段 2：目标预对比快照 + 恢复待处理项
            self._preload_dest_snapshot()
            with self._db_lock, transaction(conn):
                conn.execute(
                    "UPDATE rapid_jobs SET state='running', wait_reason='', cooldown_until=0, heartbeat_at=? WHERE id=?",
                    (int(time.time()), self._job_id),
                )
                conn.execute(
                    "UPDATE rapid_job_items SET state='pending', updated_at=? WHERE job_id=? AND state IN ('need_upload','uploading')",
                    (int(time.time()), self._job_id),
                )
                conn.execute(
                    "UPDATE rapid_job_items SET state='pending', defer_until=0, updated_at=? "
                    "WHERE job_id=? AND state='quota_deferred' AND (defer_until=0 OR defer_until<=?)",
                    (int(time.time()), self._job_id, int(time.time())),
                )
                rapid_job_recount(conn, self._job_id, in_tx=True)

            # 阶段 3：高并发流式传输（固定 10 worker 由 TransferBudget 实时热控）
            with self._db_lock:
                pending_rows = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT id, gd_id, rel_dir, name, size, sha1, mime FROM rapid_job_items "
                        "WHERE job_id=? AND state IN ('pending','uncertain') ORDER BY rel_dir ASC, name ASC, id ASC",
                        (self._job_id,),
                    ).fetchall()
                ]

            if pending_rows:
                with ThreadPoolExecutor(max_workers=10, thread_name_prefix="hub115-univ") as pool:
                    futs = set()
                    for row in pending_rows:
                        if self._stop_event.is_set() or self._read_control() in ("pause", "cancel"):
                            self._stop_event.set()
                            break
                        futs.add(pool.submit(self._process_one_item, row))
                    if futs:
                        wait(futs)

            self._flush_fs_ops(force=True)
            if not self._stop_event.is_set() and self._read_control() not in ("pause", "cancel"):
                self._prune_mirror_extras()

            # 阶段 4：状态收敛（支持配额延后自动排队唤醒）
            ctrl_end = self._read_control()
            now_end = int(time.time())
            with self._db_lock, transaction(conn):
                rapid_job_recount(conn, self._job_id, in_tx=True)
                # 持久化 _sync_stats
                orow = conn.execute("SELECT options_json FROM rapid_jobs WHERE id=?", (self._job_id,)).fetchone()
                try:
                    import json as _json
                    o_cur = _json.loads((orow["options_json"] if orow else "{}") or "{}")
                    if not isinstance(o_cur, dict):
                        o_cur = {}
                    o_cur["_sync_stats"] = self._sync_stats
                    conn.execute("UPDATE rapid_jobs SET options_json=? WHERE id=?", (_json.dumps(o_cur, ensure_ascii=False), self._job_id))
                except Exception:
                    pass

                def_row = conn.execute(
                    "SELECT COUNT(*) AS c, MIN(CASE WHEN defer_until>0 THEN defer_until ELSE ? END) AS nxt "
                    "FROM rapid_job_items WHERE job_id=? AND state='quota_deferred'",
                    (now_end + 1800, self._job_id),
                ).fetchone()
                n_qdef = int(def_row["c"] or 0) if def_row else 0
                nxt_def = int(def_row["nxt"] or (now_end + 1800)) if def_row else (now_end + 1800)

                if ctrl_end == "cancel":
                    final_st = "cancelled"
                    conn.execute("UPDATE rapid_jobs SET state='cancelled', control='', pid=NULL, finished_at=? WHERE id=?", (now_end, self._job_id))
                elif ctrl_end == "pause" or self._stop_event.is_set():
                    final_st = "paused"
                    conn.execute("UPDATE rapid_jobs SET state='paused', control='', pid=NULL WHERE id=?", (self._job_id,))
                elif n_qdef > 0:
                    final_st = "queued"
                    conn.execute(
                        "UPDATE rapid_jobs SET state='queued', wait_reason='quota', cooldown_until=?, control='', pid=NULL WHERE id=?",
                        (max(now_end + 60, nxt_def), self._job_id),
                    )
                else:
                    final_st = "done"
                    conn.execute("UPDATE rapid_jobs SET state='done', control='', pid=NULL, finished_at=? WHERE id=?", (now_end, self._job_id))

            if self._rule_id is not None:
                try:
                    from .rules import backup_rule_record_result

                    with self._db_lock:
                        j_cur = rapid_job_get(conn, self._job_id)
                        if j_cur is not None:
                            backup_rule_record_result(conn, self._rule_id, j_cur)
                except Exception:
                    pass

            self._log(f"[hub115-backup] 任务 #{self._job_id} 结束: state={final_st}")
            return 0
        except Exception as exc:
            self._log(f"[hub115-backup] 任务 #{self._job_id} 运行异常: {type(exc).__name__}: {exc}")
            try:
                with self._db_lock, transaction(conn):
                    conn.execute(
                        "UPDATE rapid_jobs SET state='failed', pid=NULL, finished_at=?, error=? WHERE id=?",
                        (int(time.time()), f"{type(exc).__name__}: {exc}"[:400], self._job_id),
                    )
            except Exception:
                pass
            return 1
        finally:
            self._stop_event.set()
            hb_stop.set()
            if hb_thread is not None:
                hb_thread.join(timeout=2.0)
            if self._telemetry is not None:
                try:
                    self._telemetry.close()
                except Exception:
                    pass
            if self._oss is not None:
                try:
                    self._oss.close()
                except Exception:
                    pass
            if self._gd_src is not None:
                try:
                    self._gd_src.close()
                except Exception:
                    pass
            if self._gd_dst is not None and self._gd_dst is not self._gd_src:
                try:
                    self._gd_dst.close()
                except Exception:
                    pass
            if self._gate115 is not None:
                try:
                    self._gate115.close()
                except Exception:
                    pass
            if prev_sigterm is not None:
                try:
                    signal.signal(signal.SIGTERM, prev_sigterm)
                except Exception:
                    pass
            try:
                conn.close()
            except Exception:
                pass
            proc_guard.release()


__all__ = ["UniversalTransferEngine"]
