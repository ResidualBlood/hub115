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
import errno
import hashlib
import json
import os
import queue
import signal
import sqlite3
import threading
import time
from collections import Counter, deque
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import closing
from itertools import chain
from pathlib import Path
from typing import Any, Optional

from api115 import (
    DEFAULT_FILES_PAGE_SIZE,
    SIMPLE_PUT_THRESHOLD,
    BatchFatalError,
    CallAbortedError,
    OssCancelledError,
    OssError,
    OssMultipartClient,
    P115ApiClient,
    compute_part_size,
    create_client,
)
from api115.errors import CookieUnconfirmedError
from api115.utils import RISK_PAT, iter_export_tree

from ..clouds import CloudRegistry, ProxyError
from ..clouds.p115 import P115ExtraAccountRegistry
from ..clouds.gdrive.api import GDriveApiError, GDriveClient
from ..clouds.gdrive.auth import GDriveAuthError
from ..clouds.gdrive.upload import GDriveUploadQuotaError, GDriveWriter
from ..core.config import HubConfig, load_config
from ..core.db import connect, fs_ops_add, transaction
from ..core.locks import AccountLockBusyError, acquire_lock_with_wait
from ..rapid.budget import ByteRateLimiter, TransferBudget
from ..rapid.dao import parse_job_row, rapid_job_get, rapid_job_recount
from ..rapid.quota import FileExceedsDailyLimitError, QuotaLedger, resolve_master_uid
from ..rapid.scanner import sanitize_115_name
from ..rapid.telemetry import TransferTelemetry
from ..drive.policy import DirCachePolicyStore
from .endpoints import LocalBrowseService, extract_job_endpoints
from .filters import BackupFileFilter
from .p115_stream import P115DownloadError, P115StreamReader, scan_115_tree
from ..storages import StorageBrowseService, StorageDriver, StorageEntry, StorageError, StorageMountRegistry
from ..storages.base import join_rel_path, normalize_rel_path


def _is_mount_ep(ep: Mapping[str, Any]) -> bool:
    k = str(ep.get("kind") or "")
    return k in ("smb", "sftp") or (k == "local" and int(ep.get("mount_id") or 0) > 0)


def _has_drive_prefix(seg: str) -> bool:
    return bool(os.path.splitdrive(seg)[0]) or (len(seg) >= 2 and seg[1] == ":" and seg[0].isalpha())


def _validate_safe_filename(name: str) -> str:
    """校验写入本机/挂载目标的单级文件或目录名，严防 '..'、'.'、斜杠、空字节及盘符穿越。"""
    raw = str(name or "")
    stripped = raw.strip()
    if not stripped or stripped in (".", ".."):
        raise ValueError(f"安全拦截：禁止使用保留或空名称 {name!r} 写入目标目录")
    if any(ch in raw for ch in ("/", "\\", "\x00", "\r", "\n")):
        raise ValueError(f"安全拦截：名称 {name!r} 包含路径分隔符或控制字符，已拒绝写入")
    if os.path.isabs(raw) or _has_drive_prefix(stripped):
        raise ValueError(f"安全拦截：名称 {name!r} 包含绝对路径或盘符前缀，已拒绝写入")
    return raw


def _validate_safe_rel_dir(rel_dir: str) -> str:
    """校验本机/挂载目标的相对目录路径，逐段阻断 '..' / '.' / 反斜杠 / 空字节 / 盘符穿越。"""
    raw = str(rel_dir or "")
    if not raw:
        return ""
    if any(ch in raw for ch in ("\\", "\x00", "\r", "\n")):
        raise ValueError(f"安全拦截：相对路径 {rel_dir!r} 包含非法字符，已拒绝写入目标目录")
    parts: list[str] = []
    for seg in raw.split("/"):
        if not seg:
            continue
        stripped = seg.strip()
        if not stripped or stripped in (".", "..") or _has_drive_prefix(stripped):
            raise ValueError(f"安全拦截：相对路径 {rel_dir!r} 包含非法目录段 {seg!r}，禁止跨出目标根目录")
        parts.append(seg)
    return "/".join(parts)


def _assert_within_local_root(root_real: str, candidate_abs: str, *, allow_root: bool = True) -> str:
    """通过 os.path.realpath 硬校验目标绝对路径（含符号链接解析）必须位于目标根目录以内。"""
    root_r = os.path.realpath(root_real)
    real_t = os.path.realpath(candidate_abs)
    r_cmp = os.path.normcase(root_r).rstrip(os.sep)
    t_cmp = os.path.normcase(real_t).rstrip(os.sep)
    prefix = (r_cmp + os.sep) if r_cmp else os.sep
    if t_cmp == r_cmp:
        if not allow_root:
            raise ValueError("安全拦截：禁止直接写入或覆盖目标根目录本身")
        return real_t
    if not t_cmp.startswith(prefix):
        raise ValueError(f"安全拦截：目标路径已越出目标根目录 ({root_r})")
    return real_t

LogFn = Callable[[str], None]
_RAPID_SINGLETON_LOCK = "hub115-gd-rapid"
_HASH_CHUNK = 1024 * 1024  # 1 MiB 零拷贝块
_RISK_COOLDOWN_SEC = 2 * 3600
# 阈值沿用 RapidEngine 阶段二预对比：目录少或目标超大时按需局部列举，不整棵平铺
_FLAT_MIN_REL_DIRS = 3
_FLAT_MAX_FILES = 25000
_FLAT_MAX_DIRS = 15000
# 逐目录核对超过这么多已存在目录时改用原生导出：按 3 次/秒约 17 秒，导出一次通常以分钟计但只占几个请求
_EXPORT_MIN_DIRS = 50


class ListingBlockedError(RuntimeError):
    pass


def _is_risk_error(exc: BaseException) -> bool:
    return bool(getattr(exc, "is_rate_limited", False) or RISK_PAT.search(str(exc)))


def _plan_signature(job: Mapping[str, Any]) -> tuple[str, ...]:
    """决定「上次传到了哪」的计划配置；任一项变化后旧记录不再作数。"""
    src, dst = extract_job_endpoints(job)
    opts = job.get("options") or {}
    return (
        *(str(ep.get(k) or "") for ep in (src, dst) for k in ("kind", "id", "account_id", "mount_id", "drive_id")),
        *(str(opts.get(k) or "") for k in ("sync_mode", "conflict", "dir_mode")),
    )


def _unchanged_source(cur: Mapping[str, Any], old: Mapping[str, Any]) -> bool:
    """mime 列存源文件 mtime；源端扫描带 SHA-1 时一并核对。"""
    if (cur["size"], cur["mime"]) != (old["size"], old["mime"]):
        return False
    if cur["sha1"]:
        return cur["sha1"] == old["sha1"]
    return str(cur["mime"]).isdigit() and int(cur["mime"]) > 0


_UNSETTLED_SQL = "(state IN ('pending','uncertain','need_upload','uploading') OR (state='quota_deferred' AND defer_until<=?))"


def _loose_path(path: str) -> str:
    """115 落盘时会改掉末尾的点和空格，按此规整后比较。"""
    return "/".join(seg.strip().rstrip(". ").casefold() for seg in path.split("/"))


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
        self._selected_items: list[dict[str, Any]] = []
        self._move_delete_source: bool = False
        self._move_source_dirs: set[str] = set()
        self._filter: BackupFileFilter = BackupFileFilter()

        self._api115: Optional[P115ApiClient] = None
        self._gate115: Any = None
        self._api115_src: Optional[P115ApiClient] = None
        self._gate115_src: Any = None
        self._oss: Optional[OssMultipartClient] = None
        self._gd_src: Optional[GDriveClient] = None
        self._gd_dst: Optional[GDriveClient] = None
        self._gd_writer: Optional[GDriveWriter] = None
        self._storage_svc: Optional[StorageBrowseService] = None
        self._mount_src: Optional[StorageDriver] = None
        self._mount_dst: Optional[StorageDriver] = None

        self._quota: Optional[QuotaLedger] = None
        self._budget: Optional[TransferBudget] = None
        self._rate_lim: Optional[ByteRateLimiter] = None
        self._telemetry: Optional[TransferTelemetry] = None
        self._uid: str = "default"
        self._target_mappings: list[str] = []

        # 目标目录索引缓存：rel_dir(casefold) -> dir_id / abs_path
        self._dst_dir_cache: dict[str, str] = {}
        self._dst_unlisted: dict[str, dict[str, str]] = {}  # 知道有、内容还没列过：小写相对目录 -> {cid: 相对目录}
        self._dst_dir_locks: dict[str, threading.Lock] = {}
        self._dst_local_root_abs: str = ""
        self._dst_local_root_real: str = ""
        self._dst_files_index: dict[str, dict[str, dict[str, Any]]] = {}  # rel_dir_cf -> {name_cf: meta}
        # 目标端现有写法（目录含尚未重名者）：小写相对路径 -> {实际写法: id/meta}；目录 id 为 None 表示不可穿过的链接
        self._dst_dir_spellings: dict[str, dict[str, Optional[str]]] = {}
        self._dst_file_spellings: dict[str, dict[str, dict[str, Any]]] = {}
        self._dst_dup_dirs: set[str] = set()  # 同目录下存在同名文件的目录及其祖先（禁止整目录删除/复用）
        self._dst_extra_files: list[tuple[str, str, dict[str, Any]]] = []  # 被同名覆盖的额外目标文件（纳入计数与保留判定）
        self._dst_dirs_existing: dict[str, str] = {}  # rel_dir_cf -> id/path（供 sync 清理空目录）
        self._dst_dirs_orig: dict[str, str] = {}  # rel_dir_cf -> 原始大小写相对目录名
        self._src_expected_keys: set[tuple[str, str]] = set()  # (rel_dir_cf, name_cf)
        self._src_expected_dirs: set[str] = set()
        self._keep_root_scope: str = ""
        self._scan_incomplete: str = ""
        self._halt_reason: str = ""
        self._halt_risk = False
        self._tls = threading.local()
        self._sync_stats: dict[str, Any] = {
            "moved": 0,
            "renamed": 0,
            "pruned_files": 0,
            "pruned_dirs": 0,
            "prune_held": "",
        }
        self._fs_ops_buf: list[dict[str, Any]] = []
        self._fs_ops_last_flush = time.monotonic()
        self._fs_emby_deferred = False

    def _log(self, msg: str) -> None:
        if self._logger:
            self._logger(msg)

    def _read_control(self) -> str:
        if self._conn is None:
            return "pause"
        ctrl = ""
        try:
            with self._db_lock:
                row = self._conn.execute("SELECT control FROM rapid_jobs WHERE id = ?", (self._job_id,)).fetchone()
            ctrl = str(row["control"] or "") if row is not None else ""
        except Exception:
            pass
        # SIGTERM 兜底晚于面板终止指令到达时仍按终止收尾；命中风控视同内部暂停
        return "pause" if (self._stop_event.is_set() or self._risk_hit()) and ctrl != "cancel" else ctrl

    def _stop_requested(self) -> bool:
        return self._read_control() in ("pause", "cancel")

    def _check_stop(self) -> None:
        if self._stop_requested():
            raise CallAbortedError("已按暂停/终止指令停下")

    def _pauses_115(self) -> list[Any]:
        return [p for p in (getattr(g, "pause", None) for g in (self._gate115, self._gate115_src)) if p is not None]

    def _risk_hit(self) -> bool:
        return any(getattr(p, "hits", 0) for p in self._pauses_115())

    def _abort_115(self) -> bool:
        return not getattr(self._tls, "replacing", False) and self._stop_requested()

    def _arm_abort(self) -> None:
        for pause in self._pauses_115():
            pause.should_abort = self._abort_115

    def _halt(self, exc: BaseException) -> None:
        self._halt_risk = self._risk_hit()
        if self._halt_risk:
            prefix = f"115 风控/限流，已停止请求，{_RISK_COOLDOWN_SEC // 3600} 小时后自动续传（暂停后点「继续」可提前重试）"
            detail = next((p.reason for p in self._pauses_115() if getattr(p, "reason", "")), str(exc))
            self._halt_reason = f"{prefix}；待传条目已保留: {detail}"[:400]
        elif not isinstance(exc, CallAbortedError):
            self._halt_reason = f"已停下避免重复上传，排除问题后点「继续」；待传条目已保留: {exc}"[:400]
        self._stop_event.set()

    def _settle_stop(self, conn: sqlite3.Connection, ctrl: str) -> str:
        now = int(time.time())
        if ctrl == "cancel":
            conn.execute("UPDATE rapid_jobs SET state='cancelled', control='', pid=NULL, finished_at=? WHERE id=?", (now, self._job_id))
            return "cancelled"
        if self._halt_risk:
            conn.execute(
                "UPDATE rapid_jobs SET state='queued', wait_reason='risk', cooldown_until=?, control='', pid=NULL, error=? WHERE id=?",
                (now + _RISK_COOLDOWN_SEC, self._halt_reason, self._job_id),
            )
            return "queued"
        conn.execute(
            "UPDATE rapid_jobs SET state='paused', control='', pid=NULL, error=CASE WHEN ?<>'' THEN ? ELSE error END WHERE id=?",
            (self._halt_reason, self._halt_reason, self._job_id),
        )
        return "paused"

    @staticmethod
    def _mount_move_snapshot(ent: StorageEntry) -> str:
        if ent.is_dir or ent.is_link:
            return ""
        return json.dumps({"version": ent.version})

    def _check_mount_move_path(self, path: str) -> None:
        if not path or normalize_rel_path(path) != path:
            raise StorageError("源路径无法精确定位")
        if self._src_ep["kind"] in ("local", "sftp"):
            root = self._mount_src.real_path("").rstrip("/")
            expected = f"{root}/{path}"
            if self._src_ep["kind"] == "local":
                expected = os.path.normcase(expected).replace(os.sep, "/")
            if self._mount_src.real_path(path) != expected:
                raise StorageError("源路径经过符号链接")

    def _unlink_moved_file(self, row: sqlite3.Row, snapshot: dict[str, Any]) -> bool:
        src_id = str(row["gd_id"])
        size = int(row["size"])
        mtime = int(row["mime"])
        if self._src_ep["kind"] == "115":
            api = self._api115_src or self._api115
            fid = str(snapshot["fid"])
            sha1 = snapshot["sha1"]
            if not fid.isdigit() or fid == "0" or not sha1 or mtime <= 0:
                return False
            if api is self._api115 and self._dst_ep["kind"] == "115" and fid == row["fid"]:
                return False
            info = api.get_item_info(fid)
            if (
                info["is_dir"] or str(info["id"]) != fid or info["size"] != size
                or info["mtime"] != mtime or info["sha1"] != sha1
                or str(info.get("pickcode") or fid) != src_id
            ):
                return False
            self._check_stop()
            if fid not in api.batch_delete([fid])["deleted_fids"]:
                raise RuntimeError("115 未确认删除该文件")
            return True

        mount = self._mount_src
        if mount is None or mount.read_only:
            return False
        if mount is self._mount_dst and src_id == row["fid"]:
            return False
        self._check_mount_move_path(src_id)
        current = mount.stat(src_id)
        version = tuple(snapshot["version"])
        if (
            current.rel_path != src_id or current.is_dir or current.is_link or current.size != size
            or current.mtime != mtime or current.version != version
        ):
            return False
        if not version:
            if self._src_ep["kind"] == "local" or mtime <= 0 or not row["sha1"]:
                return False
            sha1, _, read_size = self._hash_mount_file(src_id, size)
            if read_size != size or sha1 != row["sha1"] or mount.stat(src_id) != current:
                return False
        self._check_stop()
        mount.unlink(src_id)
        return True

    def _cleanup_move_dirs(self, stats: dict[str, Any]) -> None:
        roots = {
            str(item.get("id") or "").strip("/")
            for item in self._selected_items if item.get("is_dir")
        }
        mount = self._mount_src
        if mount is None or mount.read_only:
            stats["dirs_retained"] = len(roots)
            return
        dirs = sorted(self._move_source_dirs - roots, key=lambda path: (-path.count("/"), path))
        for path in chain(dirs, sorted(roots)):
            if self._stop_requested():
                return
            try:
                self._check_mount_move_path(path)
                skipped = mount.skipped_entries
                if mount.list_dir(path) or mount.skipped_entries != skipped:
                    stats["dirs_retained"] += 1
                elif path not in roots:
                    mount.rmdir(path)
                    stats["dirs_deleted"] += 1
            except Exception as exc:
                if isinstance(exc, FileNotFoundError) or getattr(exc, "status", None) == 404:
                    continue
                if getattr(exc, "errno", None) in (errno.ENOTEMPTY, errno.EEXIST):
                    stats["dirs_retained"] += 1
                else:
                    stats["dirs_failed"] += 1
                    self._log(f"[hub115-backup] 移动后清理源目录失败 (/{path}): {exc}")

    def _cleanup_moved_sources(self, conn: sqlite3.Connection) -> str:
        self._set_current("核对并清理移动源文件…")
        stats = dict(files_deleted=0, files_retained=0, files_missing=0, files_failed=0,
                     dirs_deleted=0, dirs_retained=0, dirs_failed=0)
        self._sync_stats["move_cleanup"] = stats
        with self._db_lock:
            rows = conn.execute(
                "SELECT gd_id, rel_dir, name, size, mime, sha1, state, fid, move_source_snapshot "
                "FROM rapid_job_items WHERE job_id=? ORDER BY id", (self._job_id,)
            ).fetchall()
        targets = Counter(_loose_path(f"{r['rel_dir']}/{r['name']}") for r in rows)
        target_ids = Counter(r["fid"] for r in rows if r["fid"])
        if self._scan_incomplete:
            stats["files_retained"] = len(rows)
        else:
            for i, row in enumerate(rows):
                if self._stop_requested():
                    stats["files_retained"] += len(rows) - i
                    break
                src_id = row["gd_id"]
                snapshot = row["move_source_snapshot"]
                if (
                    row["state"] != "ok" or not snapshot or target_ids[row["fid"]] != 1
                    or targets[_loose_path(f"{row['rel_dir']}/{row['name']}")] != 1
                ):
                    stats["files_retained"] += 1
                    self._log(f"[hub115-backup] 移动保留源文件 ({src_id})：缺少独立目标副本或源版本证明")
                    continue
                try:
                    if self._unlink_moved_file(row, json.loads(snapshot)):
                        stats["files_deleted"] += 1
                    else:
                        stats["files_retained"] += 1
                        self._log(f"[hub115-backup] 移动保留源文件 ({src_id})：无法确认源文件未变")
                except (InterruptedError, CallAbortedError):
                    stats["files_retained"] += len(rows) - i
                    break
                except Exception as exc:
                    if isinstance(exc, FileNotFoundError) or getattr(exc, "status", None) == 404:
                        stats["files_missing"] += 1
                        self._log(f"[hub115-backup] 移动清理时源文件已不存在 ({src_id}): {exc}")
                    else:
                        stats["files_failed"] += 1
                        self._log(f"[hub115-backup] 移动后清理源文件失败 ({src_id}): {exc}")
            self._cleanup_move_dirs(stats)
        msg = (
            f"移动源清理：删除 {stats['files_deleted']} 个文件、{stats['dirs_deleted']} 个空子目录；"
            f"保留明细中的 {stats['files_retained']} 个文件，保留 {stats['dirs_retained']} 个目录；"
            f"源端已找不到 {stats['files_missing']} 个文件；"
            f"文件清理失败 {stats['files_failed']}，目录清理失败 {stats['dirs_failed']}"
        )
        self._log(f"[hub115-backup] 任务 #{self._job_id} {msg}")
        if any(stats[k] for k in ("files_retained", "dirs_retained", "files_missing", "files_failed", "dirs_failed")):
            return msg
        return ""

    def _end_during_listing(self, conn: sqlite3.Connection, exc: Exception) -> int:
        if not (isinstance(exc, (CallAbortedError, ListingBlockedError)) or self._risk_hit()):
            raise exc
        self._halt(exc)
        ctrl = self._read_control()
        with self._db_lock, transaction(conn):
            rapid_job_recount(conn, self._job_id, in_tx=True)
            conn.execute("UPDATE rapid_jobs SET current_name='' WHERE id=?", (self._job_id,))
            final_st = self._settle_stop(conn, ctrl)
        self._record_rule_result(conn)
        self._log(f"[hub115-backup] 任务 #{self._job_id} 结束: state={final_st} {self._halt_reason}")
        return 0

    def _record_rule_result(self, conn: sqlite3.Connection) -> None:
        if self._rule_id is None:
            return
        try:
            from .rules import backup_rule_record_result

            with self._db_lock:
                j_cur = rapid_job_get(conn, self._job_id)
                if j_cur is not None:
                    backup_rule_record_result(conn, self._rule_id, j_cur)
        except Exception:
            pass

    def _wait_out_risk_cooldown(self, conn: sqlite3.Connection) -> bool:
        """别的任务刚命中风控时，本任务跟着排队，不去碰 115。"""
        if "115" not in (self._src_ep["kind"], self._dst_ep["kind"]):
            return False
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
        self._log(f"[hub115-backup] 任务 #{self._job_id} 风控冷却中，延后执行")
        return True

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

    def _flush_fs_ops(
        self,
        *,
        force: bool = False,
        defer_emby: bool = True,
        flush_all_emby: bool = False,
        bump_seq: bool = False,
    ) -> bool:
        if not self._target_mappings or self._conn is None or int(self._dst_ep.get("account_id") or 0) != 0:
            return False
        with self._meta_lock:
            if not self._fs_ops_buf:
                return False
            if not force and len(self._fs_ops_buf) < 500:
                return False
            batch = list(self._fs_ops_buf)
            self._fs_ops_buf.clear()
            self._fs_ops_last_flush = time.monotonic()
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
                        self._conn.execute("UPDATE rapid_jobs SET fs_ops_seq = fs_ops_seq + 1 WHERE id = ?", (self._job_id,))
            if defer_emby:
                self._fs_emby_deferred = True
            return True
        except Exception as exc:
            with self._meta_lock:
                self._fs_ops_buf = batch + self._fs_ops_buf
            self._log(f"[hub115-backup] 写入 Emby 联动批次失败（已回退待重试）: {exc}")
            return False

    def _finalize_fs_ops(self) -> None:
        """任务状态收敛后统一落盘剩余变更并触发一次合并 Emby 刷新。"""
        if not self._target_mappings or self._conn is None or int(self._dst_ep.get("account_id") or 0) != 0:
            return
        flushed = self._flush_fs_ops(force=True, defer_emby=False, flush_all_emby=True, bump_seq=True)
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
                    self._conn.execute("UPDATE rapid_jobs SET fs_ops_seq = fs_ops_seq + 1 WHERE id = ?", (self._job_id,))
            self._fs_emby_deferred = False
        except Exception as exc:
            self._log(f"[hub115-backup] 写入任务结束 Emby 统一刷新信号失败: {exc}")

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
        move_delete_source = getattr(self, "_move_delete_source", False)
        with self._db_lock:
            already = bool(
                self._conn.execute(
                    "SELECT 1 FROM rapid_job_items WHERE job_id = ? LIMIT 1", (self._job_id,)
                ).fetchone()
            )
        if already:
            # 续跑：直接还原预期集合（供 sync 清理用）
            with self._db_lock:
                flag = self._conn.execute("SELECT json_extract(options_json, '$._scan_incomplete') FROM rapid_jobs WHERE id = ?", (self._job_id,)).fetchone()
                missing = "源端扫描不完整：任务缺少扫描完整性记录（升级前创建）" if self._sync_mode == "sync" else ""
                self._scan_incomplete = self._sync_stats["scan_incomplete"] = missing if flag[0] is None else str(flag[0])
                if move_delete_source:
                    dirs = self._conn.execute(
                        "SELECT json_extract(options_json, '$._move_source_dirs') FROM rapid_jobs WHERE id=?",
                        (self._job_id,),
                    ).fetchone()[0]
                    self._move_source_dirs = set(json.loads(dirs)) if dirs else set()
                rows = self._conn.execute(
                    "SELECT rel_dir, name, state FROM rapid_job_items WHERE job_id = ?", (self._job_id,)
                ).fetchall()
            for r in rows:
                rd = str(r["rel_dir"] or "").strip("/")
                nm = str(r["name"] or "")
                self._src_expected_keys.add((rd.casefold(), nm.casefold()))
                if str(r["state"]) not in ("filtered", "skipped"):
                    self._add_expected_dir_chain(rd)
            return "done"

        sk = self._src_ep["kind"]
        files: list[dict[str, Any]] = []
        if self._selected_items:
            st, files = self._scan_selected_source()
        elif _is_mount_ep(self._src_ep):
            st, files = self._scan_mount_source()
        elif sk == "local":
            st, files = self._scan_local_source()
        elif sk == "115":
            src_api = self._api115_src or self._api115
            assert src_api is not None
            root_nm = os.path.basename(str(self._src_ep.get("path") or "").rstrip("/"))
            st, files = self._scan_115_source_fast(src_api, str(self._src_ep["id"] or "0"), root_nm)
        elif sk == "gdrive":
            st, files = self._scan_gdrive_source()
        else:
            raise ValueError(f"不支持的源类型: {sk!r}")

        if st != "done":
            return st

        self._sync_stats["scan_incomplete"] = self._scan_incomplete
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
            move_snapshot = ""
            if move_delete_source:
                if sk == "115":
                    move_snapshot = json.dumps({"fid": f.get("fid") or "", "sha1": f.get("sha1") or ""})
                else:
                    move_snapshot = f.get("move_source_snapshot") or ""
            self._src_expected_keys.add((rdir.casefold(), nm.casefold()))
            if st_i not in ("filtered", "skipped"):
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
                    move_snapshot,
                )
            )

        with self._db_lock, transaction(self._conn):
            for i in range(0, len(rows_ins), 2000):
                self._conn.executemany(
                    "INSERT OR IGNORE INTO rapid_job_items("
                    "job_id, gd_id, rel_dir, name, size, sha1, mime, state, reason, updated_at, move_source_snapshot"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    rows_ins[i : i + 2000],
                )
            self._conn.execute("UPDATE rapid_jobs SET current_name = '', heartbeat_at = ? WHERE id = ?", (now, self._job_id))
            self._conn.execute("UPDATE rapid_jobs SET options_json = json_set(options_json, '$._scan_incomplete', ?) WHERE id = ?", (self._scan_incomplete, self._job_id))
            if move_delete_source and self._move_source_dirs:
                self._conn.execute(
                    "UPDATE rapid_jobs SET options_json=json_set(options_json, '$._move_source_dirs', json(?)) WHERE id=?",
                    (json.dumps(sorted(self._move_source_dirs)), self._job_id),
                )
            rapid_job_recount(self._conn, self._job_id, in_tx=True)

        self._log(f"[hub115-backup] 任务 #{self._job_id} 源端扫描完成 ({sk}): 共 {len(rows_ins)} 个文件")
        return "done"

    def _try_load_115_disk_snapshot(self, account_id: int, root_cid: str) -> Optional[tuple[list[dict[str, Any]], list[dict[str, Any]], str]]:
        """优先从 data/dir_cache/*.json.gz 加载干净、未过期的永久/长效磁盘树快照（0 API 秒级复用）。"""
        rcid = str(root_cid or "0").strip() or "0"
        if rcid == "0":
            return None
        provider = "115" if int(account_id or 0) == 0 else f"p115:{int(account_id)}"
        try:
            ps = DirCachePolicyStore(lambda: self._cfg)
            rec = ps.find_disk_root(provider, rcid)
            if rec is None:
                return None
            snap_root = str(rec.get("root_cid") or "")
            if not snap_root:
                return None
            root_pol = ps.resolve(provider, snap_root, rec.get("root_path") or [], default_ttl=900)
            snap_res = ps.load_disk_snapshot(provider, snap_root, effective_ttl=int(root_pol["effective_ttl"]))
            if snap_res is None:
                return None
            pl, age_sec = snap_res
            if pl.get("needs_full_rebuild") or (pl.get("dirty_cids") or []):
                self._log(f"[hub115-backup] 磁盘快照存在待对账变动 ({provider}:{snap_root})，改走实时平铺扫描")
                return None
            raw_dirs = pl.get("dirs")
            raw_files = pl.get("files")
            if not isinstance(raw_dirs, list) or not isinstance(raw_files, list):
                return None
            return raw_dirs, raw_files, f"{provider}:{snap_root} (age={int(age_sec)}s, ttl={'永久' if int(root_pol['effective_ttl']) == 0 else str(int(root_pol['effective_ttl'])) + 's'})"
        except Exception as exc:
            self._log(f"[hub115-backup] 读取永久缓存快照跳过 ({provider}:{rcid}): {exc}")
            return None

    def _save_115_disk_snapshot(
        self,
        account_id: int,
        root_cid: str,
        root_name: str,
        ancestors: Any,
        flat_dirs: list[dict[str, Any]],
        flat_files: list[dict[str, Any]],
    ) -> None:
        """平铺全量扫描完成后原子回写 data/dir_cache/*.json.gz + .idx.json，确保后续迭代 0-API 秒级复用。"""
        rcid = str(root_cid or "0").strip() or "0"
        if rcid == "0" or (not flat_dirs and not flat_files):
            return
        provider = "115" if int(account_id or 0) == 0 else f"p115:{int(account_id)}"
        try:
            root_path: list[dict[str, str]] = []
            for anc in (ancestors or []):
                if isinstance(anc, Mapping):
                    ac = str(anc.get("id") or anc.get("cid") or "").strip()
                    an = str(anc.get("name") or "").strip()
                elif isinstance(anc, (tuple, list)) and len(anc) >= 2:
                    ac = str(anc[0] or "").strip()
                    an = str(anc[1] or "").strip()
                else:
                    continue
                if ac and ac != "0":
                    root_path.append({"cid": ac, "name": an})
            if not root_path or root_path[-1].get("cid") != rcid:
                root_path.append({"cid": rcid, "name": str(root_name or rcid).strip() or rcid})

            dirs_out = [
                {
                    "id": str(d.get("id") or d.get("cid") or ""),
                    "parent_id": str(d.get("parent_id") or d.get("pid") or ""),
                    "name": str(d.get("name") or ""),
                    "ctime": int(d.get("ctime") or 0),
                    "mtime": int(d.get("mtime") or 0),
                    "pickcode": str(d.get("pickcode") or d.get("pc") or ""),
                }
                for d in flat_dirs
                if str(d.get("id") or d.get("cid") or "") and str(d.get("name") or "")
            ]
            files_out = [
                {
                    "id": str(f.get("id") or f.get("fid") or ""),
                    "parent_id": str(f.get("parent_id") or f.get("pid") or f.get("cid") or ""),
                    "name": str(f.get("name") or ""),
                    "size": max(0, int(f.get("size") or 0)),
                    "ctime": int(f.get("ctime") or 0),
                    "mtime": int(f.get("mtime") or 0),
                    "pickcode": str(f.get("pickcode") or f.get("pc") or ""),
                    "sha1": str(f.get("sha1") or "").strip().upper(),
                }
                for f in flat_files
                if str(f.get("id") or f.get("fid") or "") and str(f.get("name") or "")
            ]
            payload = {
                "root_cid": rcid,
                "root_path": root_path,
                "root_info": {"name": str(root_name or rcid), "ctime": 0, "mtime": 0},
                "dirs": dirs_out,
                "files": files_out,
                "rev": 0,
                "dirty_cids": [],
                "needs_full_rebuild": False,
                "modified_at": time.time(),
            }
            ps = DirCachePolicyStore(lambda: self._cfg)
            ps.save_disk_snapshot(provider, rcid, payload)
            self._log(
                f"[hub115-backup] [缓存落盘] 已保存 115 树快照 {provider}:{rcid} "
                f"({len(dirs_out)} 目录 / {len(files_out)} 文件)"
            )
        except Exception as exc:
            self._log(f"[hub115-backup] 回写 115 树快照跳过 ({provider}:{rcid}): {exc}")

    def _scan_115_source_fast(self, api: P115ApiClient, root_cid: str, root_nm: str) -> tuple[str, list[dict[str, Any]]]:
        """优先 0-API 复用永久/长效磁盘树快照，未命中时用平铺接口 2 次 API 拉出 115 源端完整目录树，失败回退 BFS。"""
        rcid = str(root_cid or "0").strip() or "0"
        base_rel = root_nm.strip("/") if (self._dir_mode == "keep_root" and root_nm and rcid != "0") else ""
        if base_rel:
            self._keep_root_scope = base_rel.casefold()
        src_aid = int(self._src_ep.get("account_id") or 0)
        try:
            src_anc: Any = []
            cached = self._try_load_115_disk_snapshot(src_aid, rcid)
            if cached is not None:
                flat_dirs, flat_files, snap_lbl = cached
                reported_cnt: Optional[int] = len(flat_files)
                self._set_current("复用 115 源端永久缓存快照…")
                self._log(f"[hub115-backup] [缓存命中] 115 源端 0-API 加载树快照: {snap_lbl} ({len(flat_dirs)} 目录 / {len(flat_files)} 文件)")
            else:
                self._set_current("平铺拉取 115 源目录树…")
                flat_dirs = api.list_dirs_flat(rcid)
                flat_files, src_anc, reported_cnt = api.list_files_flat(rcid)
            id_to_rel: dict[str, str] = {rcid: base_rel}
            pending_dirs: list[tuple[str, str, str]] = []
            for d in flat_dirs:
                cid_d = str(d.get("id") or d.get("cid") or "")
                pid_d = str(d.get("parent_id") or d.get("pid") or "")
                nm_d = str(d.get("name") or "")
                if cid_d and nm_d:
                    pending_dirs.append((cid_d, pid_d, nm_d))
            while pending_dirs:
                progressed = False
                nxt: list[tuple[str, str, str]] = []
                for cid_d, pid_d, nm_d in pending_dirs:
                    prel = id_to_rel.get(pid_d)
                    if prel is None:
                        nxt.append((cid_d, pid_d, nm_d))
                        continue
                    rel = (f"{prel}/{nm_d}" if prel else nm_d) if self._dir_mode != "flatten" else base_rel
                    id_to_rel[cid_d] = rel
                    progressed = True
                if not progressed:
                    break
                pending_dirs = nxt
            if pending_dirs and cached is None:
                raise RuntimeError(f"平铺目录存在 {len(pending_dirs)} 个孤立子目录无法解析父链")
            if reported_cnt is not None and int(reported_cnt) > len(flat_files):
                raise RuntimeError(f"平铺文件不完整（实得 {len(flat_files)} / 报告 {reported_cnt}）")
            files_out: list[dict[str, Any]] = []
            orphan_files = 0
            for f in flat_files:
                pid_f = str(f.get("parent_id") or f.get("pid") or f.get("cid") or "")
                nm_f = str(f.get("name") or "").strip()
                prel = id_to_rel.get(pid_f)
                if prel is None:
                    if cached is None:
                        orphan_files += 1
                    continue
                if not nm_f:
                    continue
                if self._dir_mode != "flatten" and prel:
                    parts_p = [seg for seg in prel.split("/") if seg]
                    if any(self._filter.should_skip_dir(seg, "/".join(parts_p[: i + 1]))[0] for i, seg in enumerate(parts_p)):
                        continue
                sz = max(0, int(f.get("size") or 0))
                mt = max(0, int(f.get("mtime") or 0))
                pc = str(f.get("pickcode") or "").strip()
                fid = str(f.get("id") or f.get("fid") or "").strip()
                sha1 = str(f.get("sha1") or "").strip().upper()
                keep, why = self._filter.evaluate_file(nm_f, rel_dir=prel, size=sz, mtime=mt)
                files_out.append(
                    {
                        "src_id": pc or fid,
                        "fid": fid,
                        "pickcode": pc,
                        "rel_dir": prel,
                        "name": nm_f,
                        "size": sz,
                        "sha1": sha1,
                        "mtime": mt,
                        "state": "pending" if keep else "filtered",
                        "reason": "" if keep else why,
                    }
                )
            if orphan_files > 0:
                raise RuntimeError(f"平铺文件存在 {orphan_files} 个文件无法匹配父目录")
            if cached is None and not pending_dirs and orphan_files == 0:
                self._save_115_disk_snapshot(src_aid, rcid, root_nm, src_anc, flat_dirs, flat_files)
            return "done", files_out
        except CallAbortedError:
            raise
        except Exception as exc:
            if _is_risk_error(exc):
                raise ListingBlockedError(f"115 源目录列举被限制: {exc}") from exc
            self._log(f"[hub115-backup] 115 源平铺扫描回退 BFS: {exc}")
            st, fl, _dirs = scan_115_tree(
                api,
                rcid,
                dir_mode=self._dir_mode,
                root_name=root_nm,
                file_filter=self._filter,
                check_control=self._read_control,
                on_progress=self._set_current,
                on_short=lambda msg: setattr(self, "_scan_incomplete", f"源端扫描不完整：{msg}"),
            )
            return st, fl

    def _add_expected_dir_chain(self, rel_dir: str) -> None:
        rd = str(rel_dir or "").strip("/")
        if not rd:
            return
        parts = rd.split("/")
        for i in range(1, len(parts) + 1):
            self._src_expected_dirs.add("/".join(parts[:i]).casefold())

    def _scan_selected_source(self) -> tuple[str, list[dict[str, Any]]]:
        """按云盘多选条目（文件与文件夹混合）精准扫描源文件，单文件零额外列举。"""
        sk = self._src_ep["kind"]
        move_delete_source = getattr(self, "_move_delete_source", False)
        files: list[dict[str, Any]] = []
        file_sel_owners: list[int] = []
        orig_dir_mode = self._dir_mode
        self._dir_mode = "keep_root"
        try:
            for sel_idx, sel in enumerate(self._selected_items):
                before_n = len(files)
                ctrl = self._read_control()
                if ctrl in ("pause", "cancel"):
                    return ("cancelled" if ctrl == "cancel" else "paused"), files
                is_dir = bool(sel.get("is_dir"))
                nm = str(sel.get("name") or "").strip()
                if sk == "115":
                    src_api = self._api115_src or self._api115
                    assert src_api is not None
                    fid = str(sel.get("fid") or sel.get("id") or "").strip()
                    if not fid:
                        continue
                    if is_dir:
                        st_d, fl_d = self._scan_115_source_fast(src_api, fid, nm)
                        if st_d != "done":
                            return st_d, files
                        files.extend(fl_d)
                    else:
                        pc = str(sel.get("pickcode") or "").strip()
                        sz = max(0, int(sel.get("size") or 0))
                        sha1 = str(sel.get("sha1") or "").strip().upper()
                        mt = max(0, int(sel.get("mtime") or 0))
                        if move_delete_source or not pc or not nm:
                            try:
                                info = src_api.get_item_info(fid)
                                if move_delete_source:
                                    pc, nm, sz, sha1, mt = "", "", 0, "", 0
                                pc = pc or str(info.get("pickcode") or "")
                                nm = nm or str(info.get("name") or fid)
                                if sz <= 0:
                                    sz = max(0, int(info.get("size") or 0))
                                sha1 = sha1 or str(info.get("sha1") or "").strip().upper()
                                if mt <= 0:
                                    mt = max(0, int(info.get("mtime") or 0))
                            except Exception as exc:
                                if _is_risk_error(exc):
                                    raise ListingBlockedError(f"115 源文件查询被限制: {exc}") from exc
                                self._log(f"[hub115-backup] 补充 115 文件信息失败 (fid={fid}): {exc}")
                        if not nm:
                            continue
                        keep, why = self._filter.evaluate_file(nm, rel_dir="", size=sz, mtime=mt)
                        st_i = "pending" if keep else "filtered"
                        rs_i = "" if keep else why
                        if keep and sz <= 0 and self._dst_ep["kind"] == "115":
                            st_i, rs_i = "no_sha1", "空文件 (0 B，115 不支持空文件秒传)"
                        files.append(
                            {
                                "src_id": pc or fid,
                                "fid": fid,
                                "pickcode": pc,
                                "rel_dir": "",
                                "name": nm,
                                "size": sz,
                                "sha1": sha1,
                                "mtime": mt,
                                "state": st_i,
                                "reason": rs_i,
                            }
                        )
                elif _is_mount_ep(self._src_ep):
                    assert self._mount_src is not None
                    rel_p = str(sel.get("id") or "").strip("/")
                    if not rel_p:
                        continue
                    if is_dir:
                        st_d, fl_d = self._scan_mount_source(override_root_rel=rel_p)
                        if st_d != "done":
                            return st_d, files
                        files.extend(fl_d)
                    else:
                        sz = max(0, int(sel.get("size") or 0))
                        mt = max(0, int(sel.get("mtime") or 0))
                        move_snapshot = ""
                        try:
                            ent = self._mount_src.stat(rel_p)
                            nm = ent.name or nm
                            sz = max(0, int(ent.size or 0))
                            mt = max(0, int(ent.mtime or 0))
                            if move_delete_source:
                                move_snapshot = self._mount_move_snapshot(ent)
                        except Exception as exc:
                            self._log(f"[hub115-backup] 读取挂载文件元信息失败 ({rel_p}): {exc}")
                        if not nm:
                            nm = rel_p.rsplit("/", 1)[-1]
                        keep, why = self._filter.evaluate_file(nm, rel_dir="", size=sz, mtime=mt)
                        st_i = "pending" if keep else "filtered"
                        rs_i = "" if keep else why
                        if keep and sz <= 0 and self._dst_ep["kind"] == "115":
                            st_i, rs_i = "no_sha1", "空文件 (0 B，115 不支持空文件秒传)"
                        files.append(
                            {
                                "src_id": rel_p,
                                "move_source_snapshot": move_snapshot,
                                "rel_dir": "",
                                "name": nm,
                                "size": sz,
                                "sha1": "",
                                "mtime": mt,
                                "state": st_i,
                                "reason": rs_i,
                            }
                        )
                elif sk == "gdrive":
                    assert self._gd_src is not None
                    gid = str(sel.get("id") or "").strip()
                    if not gid:
                        continue
                    if is_dir:
                        st_d, fl_d = self._scan_gdrive_source(override_root_id=gid, override_root_name=nm)
                        if st_d != "done":
                            return st_d, files
                        files.extend(fl_d)
                    else:
                        sz = max(0, int(sel.get("size") or 0))
                        sha1 = str(sel.get("sha1") or "").strip().upper()
                        mt = max(0, int(sel.get("mtime") or 0))
                        if not nm or (sz <= 0 and not sha1):
                            try:
                                meta = self._gd_src.get_file(gid)
                                nm = nm or str(meta.get("name") or gid)
                                sz = max(0, int(meta.get("size") or sz))
                                sha1 = sha1 or str(meta.get("sha1") or meta.get("sha1Checksum") or "").strip().upper()
                            except Exception as exc:
                                self._log(f"[hub115-backup] 补充 GD 文件元信息失败 (id={gid}): {exc}")
                        if not nm:
                            continue
                        keep, why = self._filter.evaluate_file(nm, rel_dir="", size=sz, mtime=mt)
                        files.append(
                            {
                                "src_id": gid,
                                "rel_dir": "",
                                "name": nm,
                                "size": sz,
                                "sha1": sha1,
                                "mtime": mt,
                                "state": "pending" if keep else "filtered",
                                "reason": "" if keep else why,
                            }
                        )
                else:
                    raise ValueError(f"暂不支持该源类型的多选跨存储传输: {sk!r}")
                if len(files) > before_n:
                    file_sel_owners.extend([sel_idx] * (len(files) - before_n))
        finally:
            self._dir_mode = orig_dir_mode
        # W6 纵深兜底（M12 精准范围）：仅拦截来自「不同顶层选择项」落入同一目标 (rel_dir, name) 的重名冲突，
        # 不误杀单个 GD/115 目录内部合法共存的同名或仅大小写不同的文件
        seen_dst_keys: dict[tuple[str, str], int] = {}
        dup_dst_names: list[str] = []
        for idx_f, f in enumerate(files):
            if f.get("state") == "filtered":
                continue
            dk = (str(f.get("rel_dir") or "").strip("/").casefold(), str(f.get("name") or "").casefold())
            if not dk[1]:
                continue
            owner = file_sel_owners[idx_f] if idx_f < len(file_sel_owners) else idx_f
            prev_owner = seen_dst_keys.get(dk)
            if prev_owner is not None and prev_owner != owner:
                disp = f"{f.get('rel_dir')}/{f.get('name')}" if f.get("rel_dir") else str(f.get("name"))
                if disp not in dup_dst_names:
                    dup_dst_names.append(disp)
            elif prev_owner is None:
                seen_dst_keys[dk] = owner
        if dup_dst_names:
            sample = "、".join(dup_dst_names[:5])
            raise RuntimeError(f"跨目录多选存在重名目标文件（{sample}），已中止以防覆盖或误删源文件")
        return "done", files

    def _scan_mount_source(self, *, override_root_rel: Optional[str] = None) -> tuple[str, list[dict[str, Any]]]:
        assert self._mount_src is not None
        move_delete_source = getattr(self, "_move_delete_source", False)
        root_rel = str(override_root_rel if override_root_rel is not None else (self._src_ep.get("id") or "")).strip("/")
        root_name = root_rel.rsplit("/", 1)[-1] if root_rel else str(self._src_ep.get("mount_name") or "")
        base_rel = root_name if (self._dir_mode == "keep_root" and root_name) else ""
        if base_rel:
            self._keep_root_scope = base_rel.strip("/").casefold()
        files: list[dict[str, Any]] = []
        q: deque[tuple[str, str, int]] = deque([(root_rel, base_rel, 0)])
        seen: set[str] = {root_rel}
        scanned_d = 0

        while q:
            ctrl = self._read_control()
            if ctrl in ("pause", "cancel"):
                return ("cancelled" if ctrl == "cancel" else "paused"), files
            m_rel, cur_rel, depth = q.popleft()
            scanned_d += 1
            if scanned_d == 1 or scanned_d % 15 == 0:
                self._set_current(f"扫描 {self._src_ep['kind'].upper()} 目录 ({scanned_d} 目录 / {len(files)} 文件)…")
            try:
                n_skip = self._mount_src.skipped_entries
                entries = self._mount_src.list_dir(m_rel)
                if self._mount_src.skipped_entries != n_skip:
                    self._scan_incomplete = f"源端扫描不完整：挂载目录 /{m_rel} 有条目读取失败"
            except Exception as exc:
                self._scan_incomplete = f"源端扫描不完整：挂载目录 /{m_rel} 读取失败 ({exc})"
                self._log(f"[hub115-backup] 跳过无法读取的挂载目录 /{m_rel}: {exc}")
                continue
            for ent in entries:
                if ent.name.endswith(".hub115.part"):
                    continue
                if ent.is_dir:
                    if move_delete_source and ent.is_link:
                        continue
                    if ent.rel_path in seen:
                        continue
                    next_rel = (f"{cur_rel}/{ent.name}" if cur_rel else ent.name) if self._dir_mode != "flatten" else ""
                    skip_d, _ = self._filter.should_skip_dir(ent.name, next_rel)
                    if skip_d:
                        continue
                    if depth >= 40:
                        self._scan_incomplete = f"源端扫描不完整：/{ent.rel_path} 超过目录层级上限"
                        continue
                    seen.add(ent.rel_path)
                    if move_delete_source:
                        self._move_source_dirs.add(ent.rel_path)
                    q.append((ent.rel_path, next_rel, depth + 1))
                else:
                    sz = max(0, int(ent.size or 0))
                    mt = max(0, int(ent.mtime or 0))
                    keep, why = self._filter.evaluate_file(ent.name, rel_dir=cur_rel, size=sz, mtime=mt)
                    state = "pending" if keep else "filtered"
                    reason = "" if keep else why
                    if keep and sz <= 0 and self._dst_ep["kind"] == "115":
                        state, reason = "no_sha1", "空文件 (0 B，115 不支持空文件秒传)"
                    files.append(
                        {
                            "src_id": ent.rel_path,
                            "move_source_snapshot": self._mount_move_snapshot(ent) if move_delete_source else "",
                            "rel_dir": cur_rel,
                            "name": ent.name,
                            "size": sz,
                            "sha1": "",
                            "mtime": mt,
                            "state": state,
                            "reason": reason,
                        }
                    )
        return "done", files

    def _hash_mount_file(self, rel_path: str, size: int) -> tuple[str, str, int]:
        assert self._mount_src is not None
        rh = self._mount_src.open_read(rel_path, size)
        try:
            sha_full = hashlib.sha1()
            sha_pre = hashlib.sha1()
            pre_rem = 128 * 1024
            buf = bytearray(_HASH_CHUNK)
            mv = memoryview(buf)
            off = 0
            while off < size or size <= 0:
                if self._stop_event.is_set() or self._read_control() in ("pause", "cancel"):
                    raise InterruptedError(self._read_control() or "pause")
                want = _HASH_CHUNK if size <= 0 else min(_HASH_CHUNK, size - off)
                n = int(rh.readinto_at(off, want, buf) or 0)
                if n <= 0:
                    break
                sl = mv[:n]
                sha_full.update(sl)
                if pre_rem > 0:
                    take = min(pre_rem, n)
                    sha_pre.update(sl[:take])
                    pre_rem -= take
                off += n
            return sha_full.hexdigest().upper(), sha_pre.hexdigest().upper(), off
        finally:
            rh.close()

    def _read_mount_range(self, rel_path: str, size: int, range_spec: str) -> bytes:
        assert self._mount_src is not None
        s_i, e_i = map(int, str(range_spec).split("-", 1))
        length = max(0, e_i - s_i + 1)
        rh = self._mount_src.open_read(rel_path, size)
        try:
            out = bytearray()
            while len(out) < length:
                chunk = rh.read_at(s_i + len(out), length - len(out))
                if not chunk:
                    break
                out.extend(chunk)
            return bytes(out)
        finally:
            rh.close()

    def _scan_local_source(self) -> tuple[str, list[dict[str, Any]]]:
        lbs = LocalBrowseService(lambda: self._cfg)
        root_abs = lbs.assert_allowed_path(str(self._src_ep["path"]), must_exist=True, role="src")
        root_name = os.path.basename(root_abs.rstrip(os.sep))
        base_rel = root_name if self._dir_mode == "keep_root" else ""
        if base_rel:
            self._keep_root_scope = base_rel.strip("/").casefold()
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
                self._scan_incomplete = f"源端扫描不完整：本机目录读取失败 ({exc})"
                self._log(f"[hub115-backup] 跳过无权访问的本机目录 {cur_abs}: {exc}")
                continue
            for entry in entries:
                try:
                    is_d = entry.is_dir(follow_symlinks=True)
                except OSError as exc:
                    self._scan_incomplete = f"源端扫描不完整：本机条目读取失败 ({exc})"
                    continue
                ep = os.path.normpath(entry.path)
                if is_d:
                    blk, _ = lbs.is_blocked(ep)
                    if blk:
                        continue
                    next_rel = (f"{cur_rel}/{entry.name}" if cur_rel else entry.name) if self._dir_mode != "flatten" else ""
                    skip_d, _ = self._filter.should_skip_dir(entry.name, next_rel)
                    if skip_d:
                        continue
                    if depth >= 40:
                        self._scan_incomplete = f"源端扫描不完整：{ep} 超过目录层级上限"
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
                    except OSError as exc:
                        self._scan_incomplete = f"源端扫描不完整：本机条目读取失败 ({exc})"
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

    def _scan_gdrive_source(
        self,
        *,
        override_root_id: Optional[str] = None,
        override_root_name: Optional[str] = None,
    ) -> tuple[str, list[dict[str, Any]]]:
        assert self._gd_src is not None
        root_id = str(override_root_id if override_root_id is not None else (self._src_ep["id"] or "root"))
        root_name = (
            str(override_root_name).strip()
            if override_root_name is not None
            else os.path.basename(str(self._src_ep.get("path") or "").rstrip("/"))
        )
        start_rel = root_name if (self._dir_mode == "keep_root" and root_name and root_id != "root") else ""
        if start_rel:
            self._keep_root_scope = start_rel.strip("/").casefold()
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
                        if sub_id in visited:
                            continue
                        next_rel = (f"{cur_rel}/{nm}" if cur_rel else nm) if self._dir_mode != "flatten" else ""
                        skip_d, _ = self._filter.should_skip_dir(nm, next_rel)
                        if skip_d:
                            continue
                        if depth >= 40:
                            self._scan_incomplete = f"源端扫描不完整：GD 目录 {next_rel or nm} 超过目录层级上限"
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

    def _skip_backed_up(self, job: Mapping[str, Any]) -> None:
        """定时运行时，同一计划以前已传到 115、且源文件没变的条目直接记为已存在；手动运行照常向 115 核对。"""
        if not (job.get("options") or {}).get("scheduled"):
            return
        dst_root = str(self._dst_ep.get("id") or "0")
        # 根目录 ID 各账号相同，无法确认记录属于当前账号
        if self._rule_id is None or self._sync_mode == "sync" or self._dst_ep["kind"] != "115" or dst_root == "0":
            return
        assert self._conn is not None
        cols = "id, gd_id, rel_dir, name, size, sha1, mime, state, fid, pickcode, dst_cid"
        hits: list[tuple[str, str, str, str, int, int]] = []
        signature = _plan_signature(job)
        with self._db_lock:
            todo = {
                (r["gd_id"], r["rel_dir"], r["name"]): r
                for r in self._conn.execute(f"SELECT {cols} FROM rapid_job_items WHERE job_id=? AND state='pending'", (self._job_id,))
            }
            # 删除后新建的计划会沿用 ID，早于本计划的任务不算数
            prior = self._conn.execute(
                "SELECT j.* FROM rapid_jobs j JOIN backup_rules r ON r.id=j.rule_id "
                "WHERE j.rule_id=? AND j.id<? AND j.created_at>r.created_at ORDER BY j.id DESC",
                (self._rule_id, self._job_id),
            ).fetchall()
            for row in prior:
                if not todo or _plan_signature(parse_job_row(row)) != signature:
                    break
                for old in self._conn.execute(
                    f"SELECT {cols} FROM rapid_job_items WHERE job_id=? AND state NOT IN ('pending','filtered','skipped')",
                    (row["id"],),
                ):
                    cur = todo.pop((old["gd_id"], old["rel_dir"], old["name"]), None)
                    if cur is not None and old["state"] in ("ok", "exists") and _unchanged_source(cur, old):
                        hits.append((old["fid"], old["pickcode"], old["dst_cid"], old["sha1"], int(time.time()), cur["id"]))
        if not hits:
            return
        with self._db_lock, transaction(self._conn):
            self._conn.executemany(
                "UPDATE rapid_job_items SET state='exists', reason='以前已备份且源文件未变（未向 115 核对）', "
                "fid=?, pickcode=?, dst_cid=?, sha1=?, updated_at=? WHERE id=?",
                hits,
            )
            rapid_job_recount(self._conn, self._job_id, in_tx=True)
        self._log(f"[hub115-backup] 沿用以前的备份记录跳过 {len(hits)} 个未变文件")

    def _pending_rel_dirs(self) -> set[str]:
        assert self._conn is not None
        with self._db_lock:
            rows = self._conn.execute(
                f"SELECT DISTINCT rel_dir FROM rapid_job_items WHERE job_id=? AND {_UNSETTLED_SQL}",
                (self._job_id, int(time.time())),
            ).fetchall()
        return {str(r["rel_dir"] or "").strip("/").casefold() for r in rows}

    def _prefers_flat_listing(self, rcid: str, n_rel_dirs: int) -> bool:
        assert self._api115 is not None
        if n_rel_dirs < _FLAT_MIN_REL_DIRS or rcid == "0":
            return False
        try:
            info = self._api115.get_item_info(rcid)
            n_files, n_dirs = int(info.get("file_count") or 0), int(info.get("folder_count") or 0)
        except CallAbortedError:
            raise
        except Exception as exc:
            if _is_risk_error(exc):
                raise ListingBlockedError(f"115 目标目录信息读取被限制: {exc}") from exc
            return False
        # 0/0 也可能是接口没给统计，不能据此当作空目标
        return (n_files > 0 or n_dirs > 0) and n_files <= _FLAT_MAX_FILES and n_dirs <= _FLAT_MAX_DIRS

    def _list_dst_115_dir(self, cid: str, rel: str) -> list[tuple[str, str]]:
        """列完一个目标目录并写入索引，返回子目录 [(cid, rel)]。"""
        assert self._api115 is not None
        limit = 200 if self._sync_mode == "sync" else DEFAULT_FILES_PAGE_SIZE
        offset = want = 0
        ids: set[str] = set()
        subdirs: list[tuple[str, str]] = []
        while True:
            self._check_stop()
            page = self._api115.list_dir_page(cid, offset=offset, limit=limit, page_cap=limit, strict_count=True)
            items = page.get("items") or []
            with self._meta_lock:
                for it in items:
                    nm = str(it.get("name") or "").strip()
                    iid = str(it.get("id") or it.get("fid") or "")
                    if not nm or not iid:
                        continue
                    ids.add(iid)
                    if it.get("is_dir"):
                        sub = f"{rel}/{nm}" if rel else nm
                        self._index_dst_dir(sub, iid)
                        self._dst_unlisted.setdefault(sub.casefold(), {})[iid] = sub
                        subdirs.append((iid, sub))
                        continue
                    ent = {
                        "id": iid,
                        "pickcode": str(it.get("pickcode") or it.get("pc") or ""),
                        "name": nm,
                        "size": int(it.get("size") or 0),
                        "sha1": str(it.get("sha1") or "").upper(),
                        "mtime": int(it.get("mtime") or 0),
                    }
                    d_cf, n_cf = rel.casefold(), nm.casefold()
                    dmap = self._dst_files_index.setdefault(d_cf, {})
                    prev = dmap.get(n_cf)
                    if prev is not None and str(prev.get("id") or "") != iid:
                        self._dst_extra_files.append((d_cf, n_cf, prev))
                        self._mark_dup_dir_chain(d_cf)
                    dmap[n_cf] = ent
                    self._index_dst_file(rel, ent)
            offset += len(items)
            total = int(page.get("count") or 0)
            want = max(want, total)
            if not items or offset >= total:
                break
        with self._meta_lock:
            if len(ids) < want:
                self._scan_incomplete = f"115 目标目录列表不完整（{len(ids)}/{want}）"
                self._block_dst_dir(rel)
            left = self._dst_unlisted.get(rel.casefold(), {})
            left.pop(cid, None)
            if not left:
                self._dst_unlisted.pop(rel.casefold(), None)
        return subdirs

    def _list_before_writing(self, rel_dir: str) -> None:
        with self._meta_lock:
            todo = list(self._dst_unlisted.get(rel_dir.casefold(), {}).items())
        if not todo:
            return
        for cid, rel in todo:
            try:
                self._list_dst_115_dir(cid, rel)
            except CallAbortedError:
                raise
            except Exception as exc:
                raise ListingBlockedError(f"115 目标目录列举失败: {exc}") from exc
        with self._meta_lock:
            self._match_dst_dir(rel_dir)  # 没列全的目录在这里拒绝写入

    def _check_by_export(self, rcid: str) -> list[tuple[int, str, str]]:
        """用原生导出批量标记已存在的条目（只认「有」，不认「没有」）。

        返回只有规整后才对上的 [(条目 ID, 115 上的目录, 115 上的文件名)]，须列目录复核。
        """
        assert self._api115 is not None and self._conn is not None
        with self._db_lock:
            rows = self._conn.execute(
                f"SELECT id, rel_dir, name FROM rapid_job_items WHERE job_id=? AND {_UNSETTLED_SQL}",
                (self._job_id, int(time.time())),
            ).fetchall()
        exact: dict[str, list[int]] = {}
        for r in rows:
            exact.setdefault("/".join(filter(None, (r["rel_dir"], r["name"]))), []).append(int(r["id"]))
        loose: dict[str, list[str]] = {}
        for path in exact:
            loose.setdefault(_loose_path(path), []).append(path)
        found: set[str] = set()
        near: dict[str, str] = {}
        total = 0
        tops: list[str] = []  # 第 0 层是目标的父目录，第 1 层是目标自己，之后才是内容
        self._set_current("导出 115 目录树批量核对…")
        try:
            info = self._api115.get_item_info(rcid)
            n_files, n_dirs = int(info.get("file_count") or 0), int(info.get("folder_count") or 0)
            stack: list[str] = []
            prev: tuple[int, str] = (0, "")
            with closing(self._api115.export_tree(rcid)) as lines:
                for depth, name in chain(iter_export_tree(lines), [(0, "")]):
                    level, path = prev
                    if level and depth <= level:  # 没有下级的节点按文件看待
                        if path not in exact:
                            for local in loose.get(_loose_path(path), ()):
                                if local.rpartition("/")[0] == path.rpartition("/")[0]:  # 目录写法不同的交给列目录判断
                                    near[local] = path
                        elif os.path.splitext(path)[1]:  # 无扩展名的叶子可能是空目录，留给列目录确认
                            found.add(path)
                    if depth == 1:
                        tops.append(name)
                    if depth > 1:
                        total += 1
                        del stack[depth - 2 :]
                        stack.append(name)
                        prev = (depth, "/".join(stack))
                    else:
                        prev = (0, "")
        except CallAbortedError:
            raise
        except Exception as exc:
            if _is_risk_error(exc):
                raise ListingBlockedError(f"115 目录树导出被限制: {exc}") from exc
            self._log(f"[hub115-backup] 目录树导出不可用，改为逐目录列举: {exc}")
            return []
        if tops != [str(info.get("name") or "")]:
            self._log("[hub115-backup] 目录树导出结构与目标目录对不上，改为逐目录列举")
            return []
        if total != n_files + n_dirs:  # 实测大目录会少一两个文件；少得多了可能漏过目录行
            self._log(f"[hub115-backup] 目录树导出 {total} 项，目录属性为 {n_files + n_dirs} 项")
        if not n_files or total < (n_files + n_dirs) * 0.999:
            self._log("[hub115-backup] 目录树导出缺得太多或无法核对，改为逐目录列举")
            return []
        hits = [(int(time.time()), i) for path in found for i in exact[path]]
        with self._db_lock, transaction(self._conn):
            self._conn.executemany(
                "UPDATE rapid_job_items SET state='exists', reason='115 目录树导出核对：同名已存在', updated_at=? WHERE id=?",
                hits,
            )
            rapid_job_recount(self._conn, self._job_id, in_tx=True)
        self._log(f"[hub115-backup] 目录树导出核对：{len(hits)} 个已存在")
        return [(i, *path.rpartition("/")[::2]) for local, path in near.items() if local not in found for i in exact[local]]

    def _skip_near_names(self, near: list[tuple[int, str, str]]) -> None:
        assert self._conn is not None
        hits = []
        for item_id, rel_dir, name in near:
            listed = (self._dst_files_index.get(rel_dir.casefold()) or {}).values()
            ent = next((e for e in listed if _loose_path(e["name"]) == _loose_path(name)), None)
            if ent is not None:
                why = f"115 上有「{ent['name']}」，与本机名只差大小写或末尾点/空格，按同名跳过"
                hits.append((why[:300], ent["id"], ent["pickcode"], int(time.time()), item_id))
        with self._db_lock, transaction(self._conn):
            self._conn.executemany(
                "UPDATE rapid_job_items SET state='exists', reason=?, fid=?, pickcode=?, updated_at=? WHERE id=?", hits
            )
            rapid_job_recount(self._conn, self._job_id, in_tx=True)

    def _wanted_dirs(self, rel_dirs: set[str]) -> set[str]:
        return {"/".join(p[:i]) for p in (d.split("/") for d in rel_dirs) for i in range(1, len(p) + 1)}

    def _list_needed_dirs(self, rcid: str, rel_dirs: set[str]) -> None:
        """逐目录核对；已存在的目录太多且只按名字跳过时，先用原生导出筛一遍。"""
        listed: dict[str, list[tuple[str, str]]] = {}
        may_export = self._conflict == "skip" and rcid != "0" and not int(self._dst_ep.get("account_id") or 0)
        if self._walk_dst_115(rcid, self._wanted_dirs(rel_dirs), listed, _EXPORT_MIN_DIRS if may_export else 0):
            return
        near = self._check_by_export(rcid)
        rest = self._pending_rel_dirs()
        if rest:
            self._walk_dst_115(rcid, self._wanted_dirs(rest | {d.casefold() for _, d, _ in near}), listed)
        self._skip_near_names(near)

    def _walk_dst_115(
        self,
        rcid: str,
        wanted: Optional[set[str]],
        listed: Optional[dict[str, list[tuple[str, str]]]] = None,
        max_dirs: int = 0,
    ) -> bool:
        """逐目录列举目标端；给出 wanted（要写入的目录链，小写相对路径）时不进无关目录。"""
        try:
            q: deque[tuple[str, str, int]] = deque([(rcid, "", 0)])
            seen: set[str] = {rcid}
            while q:
                cid, rel, depth = q.popleft()
                if wanted is None and depth > 30:
                    self._scan_incomplete = "115 目标目录深度超过 30 层，暂缓镜像清理"
                    self._block_dst_dir(rel)
                    continue
                subdirs = listed.get(cid) if listed is not None else None
                if subdirs is None:
                    subdirs = self._list_dst_115_dir(cid, rel)
                    if listed is not None:
                        listed[cid] = subdirs
                for sub_cid, sub_rel in subdirs:
                    if sub_cid not in seen and (wanted is None or sub_rel.casefold() in wanted):
                        seen.add(sub_cid)
                        q.append((sub_cid, sub_rel, depth + 1))
                if max_dirs and len(seen) > max_dirs:  # 根不计
                    return False
            return True
        except CallAbortedError:
            raise
        except Exception as exc:
            raise ListingBlockedError(f"115 目标 BFS 快照失败: {exc}") from exc

    def _index_dst_dir(self, rel: str, did: str) -> None:
        key = rel.casefold()
        if self._dst_dirs_existing.get(key, did) != did and key in (self._collect_prune_scopes() or ()):
            self._scan_incomplete = f"目标端有多个同名或只差大小写的「{rel}」，分不清哪个是外层目录"
        self._dst_dir_cache[key] = self._dst_dirs_existing[key] = did
        self._dst_dirs_orig[key] = rel
        self._dst_dir_spellings.setdefault(key, {})[rel] = did

    def _index_dst_file(self, rel_dir: str, ent: dict[str, Any]) -> None:
        if "/" in ent["name"]:  # GD 名称可含 "/"，拼成路径会冒充子目录里的文件
            return
        rel = f"{rel_dir}/{ent['name']}" if rel_dir else str(ent["name"])
        self._dst_file_spellings.setdefault(rel.casefold(), {})[rel] = ent

    def _block_dst_dir(self, rel: str) -> None:
        """没列全的目录看不到里面已有什么，其下一律不写，避免传出同名副本。"""
        self._dst_dir_spellings.setdefault(rel.casefold(), {})[rel] = None

    def _pick_spelling(self, spellings: Mapping[str, Any], want: str) -> str:
        """在同一父目录下只差大小写的现有写法里定位 want：同名优先；唯一候选沿用；没有返回 ""。"""
        if want in spellings:
            return want
        parent = want.rpartition("/")[0]
        found = sorted(p for p in spellings if p.rpartition("/")[0] == parent)
        if len(found) > 1:
            names = "、".join(p.rpartition("/")[2] for p in found)
            raise ValueError(f"目标端有多个只差大小写的同名项（{names}），分不清「{want}」应写哪个，已跳过")
        return found[0] if found else ""

    def _match_dst_dir(self, rel_dir: str) -> tuple[str, bool]:
        """按目标端现有写法逐级定位目录，返回 (实际相对路径, 途中是否有大小写重名)。"""
        real, collided = "", False
        if self._dst_dir_spellings.get("", {}).get("", "") is None:
            raise ValueError("安全拦截：目标根目录读取失败，看不到其中的链接与重名，已跳过")
        for seg in filter(None, rel_dir.split("/")):
            if _is_mount_ep(self._dst_ep):
                seg = seg.strip()  # 挂载驱动按去掉首尾空格的名称读写
            want = f"{real}/{seg}" if real else seg
            spellings = self._dst_dir_spellings.get(want.casefold()) or {}
            collided = collided or len(spellings) > 1
            real = self._pick_spelling(spellings, want) or want
            if real in spellings and spellings[real] is None:
                raise ValueError(f"安全拦截：目标目录「{real}」不能写入（链接指向范围外或无法确认，或目录读取失败），已跳过")
        return real, collided

    def _dst_needs_resolve(self, rel_dir: str, name: str) -> bool:
        """路径上有大小写重名或不可穿过的链接：合并后的小写索引不可靠，须逐项定位。"""
        try:
            real, collided = self._match_dst_dir(rel_dir)
        except ValueError:
            return True
        want = f"{real}/{name}" if real else name
        return collided or ("/" not in name and len(self._dst_file_spellings.get(want.casefold()) or ()) > 1)

    def _mount_link_in_scope(self, parent_rel: str, ent: Any, rel: str) -> bool:
        """目录链接的真实指向须仍在目标目录内（keep_root 下外层目录里的链接须留在外层目录内）。无法确认按范围外。"""
        base = str(self._dst_ep.get("id") or "").strip("/")
        top, deeper, _ = rel.partition("/")
        if top.casefold() in (self._collect_prune_scopes() or ()):
            if not deeper:  # keep_root 的外层目录自身是链接：另一头不是本任务的目录
                return False
            base = f"{base}/{top}".lstrip("/")
        real_path = getattr(self._mount_dst, "real_path", None)
        if real_path is None:
            return False
        try:
            target, scope, parent = real_path(ent.rel_path), real_path(base), real_path(parent_rel)
        except Exception:
            return False
        if target == f"{parent.rstrip('/')}/{ent.name}":  # 链接没有被解析出指向
            return False
        return target == scope or target.startswith(scope.rstrip("/") + "/")

    def _preload_dest_snapshot(self) -> None:
        dk = self._dst_ep["kind"]
        if _is_mount_ep(self._dst_ep):
            assert self._mount_dst is not None
            root_rel = str(self._dst_ep.get("id") or "").strip("/")
            if root_rel:
                try:
                    self._mount_dst.mkdir(root_rel)
                except Exception:
                    pass
            self._dst_dir_cache[""] = root_rel
            q_m: deque[tuple[str, str]] = deque([(root_rel, "")])
            seen_m: set[str] = {root_rel}
            while q_m:
                self._check_stop()
                m_rel, cur_rel = q_m.popleft()
                try:
                    entries = self._mount_dst.list_dir(m_rel)
                except Exception:  # 里面可能有链接或重名，看不到就不写
                    self._dst_dir_spellings.setdefault(cur_rel.casefold(), {})[cur_rel] = None
                    continue
                for ent in entries:
                    if ent.name.endswith(".hub115.part"):
                        continue
                    nrel = f"{cur_rel}/{ent.name}" if cur_rel else ent.name
                    if ent.is_link and not (ent.is_dir and self._mount_link_in_scope(m_rel, ent, nrel)):
                        # 不穿过去写，也不列举进去（镜像清理因此碰不到链接另一头）
                        self._dst_dir_spellings.setdefault(nrel.casefold(), {})[nrel] = None
                        if nrel.casefold() in (self._collect_prune_scopes() or ()):
                            self._scan_incomplete = f"目标端外层目录「{nrel}」是链接，分不清清理范围"
                        if ent.is_dir:
                            continue
                    if ent.is_dir:
                        if ent.rel_path in seen_m:
                            continue
                        seen_m.add(ent.rel_path)
                        self._index_dst_dir(nrel, ent.rel_path)
                        if not (self._sync_mode == "copy" and self._selected_items and nrel.casefold() not in self._src_expected_dirs):
                            q_m.append((ent.rel_path, nrel))
                    else:
                        self._dst_files_index.setdefault(cur_rel.casefold(), {})[ent.name.casefold()] = {
                            "id": ent.rel_path,
                            "name": ent.name,
                            "size": int(ent.size or 0),
                            "mtime": int(ent.mtime or 0),
                            "sha1": "",
                            # SMB 删除会跟随链接递归进去，链接条目本身不删
                            "keep": ent.is_link and getattr(self._mount_dst, "real_path", None) is None,
                        }
                        self._index_dst_file(cur_rel, self._dst_files_index[cur_rel.casefold()][ent.name.casefold()])
        elif dk == "local":
            lbs = LocalBrowseService(lambda: self._cfg)
            root_abs = lbs.assert_allowed_path(str(self._dst_ep["path"]), must_exist=False, role="dst")
            os.makedirs(root_abs, exist_ok=True)
            self._dst_local_root_abs = root_abs
            self._dst_local_root_real = os.path.realpath(root_abs)
            self._dst_dir_cache[""] = root_abs
            q: deque[tuple[str, str]] = deque([(root_abs, "")])
            while q:
                self._check_stop()
                cur_abs, cur_rel = q.popleft()
                try:
                    with os.scandir(cur_abs) as it:
                        for entry in it:
                            if entry.name.endswith(".hub115.part"):
                                continue
                            ep = os.path.normpath(entry.path)
                            if entry.is_dir(follow_symlinks=False):
                                nrel = f"{cur_rel}/{entry.name}" if cur_rel else entry.name
                                self._index_dst_dir(nrel, ep)
                                q.append((ep, nrel))
                            else:
                                try:
                                    st = entry.stat(follow_symlinks=False)
                                    sz, mt = int(st.st_size), int(st.st_mtime)
                                    stat_failed = False
                                except OSError:
                                    sz, mt = -1, 0
                                    stat_failed = True
                                self._dst_files_index.setdefault(cur_rel.casefold(), {})[entry.name.casefold()] = {
                                    "id": ep,
                                    "name": entry.name,
                                    "size": sz,
                                    "mtime": mt,
                                    "sha1": "",
                                    "stat_failed": stat_failed,
                                }
                                self._index_dst_file(cur_rel, self._dst_files_index[cur_rel.casefold()][entry.name.casefold()])
                except OSError:
                    continue
        elif dk == "115":
            assert self._api115 is not None
            rcid = str(self._dst_ep["id"] or "0")
            self._dst_dir_cache[""] = rcid
            dst_aid = int(self._dst_ep.get("account_id") or 0)
            wanted: Optional[set[str]] = None  # None = 整棵目标树（镜像清理需要）
            if self._sync_mode != "sync":
                self._dst_unlisted = {"": {rcid: ""}}
                rel_dirs = self._pending_rel_dirs()
                if not rel_dirs:
                    return
                wanted = self._wanted_dirs(rel_dirs)
                if not self._prefers_flat_listing(rcid, len(rel_dirs)):
                    self._list_needed_dirs(rcid, rel_dirs)
                    return
            # 若目标目录在 115 下可平铺拉取，一次性载入避免逐目录 list
            try:
                dst_anc: Any = []
                self._set_current("加载 115 目标目录快照…")
                flat_dirs = self._api115.list_dirs_flat(rcid)
                flat_files, dst_anc, reported_cnt = self._api115.list_files_flat(rcid)
                id_to_rel: dict[str, str] = {rcid: ""}
                pending_dirs: list[tuple[str, str, str]] = []
                for d in flat_dirs:
                    cid_d = str(d.get("id") or d.get("cid") or "")
                    pid_d = str(d.get("parent_id") or d.get("pid") or "")
                    nm_d = str(d.get("name") or "")
                    if cid_d and nm_d:
                        pending_dirs.append((cid_d, pid_d, nm_d))
                # 迭代解析父子关系，兼容 download_folders_app 返回顺序不保证父先于子的情况
                while pending_dirs:
                    progressed = False
                    nxt: list[tuple[str, str, str]] = []
                    for cid_d, pid_d, nm_d in pending_dirs:
                        prel = id_to_rel.get(pid_d)
                        if prel is None:
                            nxt.append((cid_d, pid_d, nm_d))
                            continue
                        rel = f"{prel}/{nm_d}" if prel else nm_d
                        id_to_rel[cid_d] = rel
                        self._index_dst_dir(rel, cid_d)
                        progressed = True
                    if not progressed:
                        break
                    pending_dirs = nxt
                if pending_dirs:
                    raise RuntimeError(f"目标平铺目录存在 {len(pending_dirs)} 个孤立子目录无法解析父链")
                if reported_cnt is not None and int(reported_cnt) > len(flat_files):
                    raise RuntimeError(f"目标平铺文件不完整（实得 {len(flat_files)} / 报告 {reported_cnt}）")
                orphan_dst_files = 0
                for f in flat_files:
                    pid_f = str(f.get("parent_id") or f.get("pid") or f.get("cid") or "")
                    nm_f = str(f.get("name") or "")
                    prel = id_to_rel.get(pid_f)
                    if prel is None:
                        orphan_dst_files += 1
                        continue
                    if not nm_f:
                        continue
                    ent_f = {
                        "id": str(f.get("id") or f.get("fid") or ""),
                        "pickcode": str(f.get("pickcode") or f.get("pc") or ""),
                        "name": nm_f,
                        "size": int(f.get("size") or 0),
                        "sha1": str(f.get("sha1") or "").upper(),
                        "mtime": int(f.get("mtime") or 0),
                    }
                    d_cf = prel.casefold()
                    n_cf = nm_f.casefold()
                    dmap_f = self._dst_files_index.setdefault(d_cf, {})
                    prev_f = dmap_f.get(n_cf)
                    if prev_f is not None and str(prev_f.get("id") or "") != ent_f["id"]:
                        self._dst_extra_files.append((d_cf, n_cf, prev_f))
                        self._mark_dup_dir_chain(d_cf)
                    dmap_f[n_cf] = ent_f
                    self._index_dst_file(prel, ent_f)
                if orphan_dst_files > 0:
                    raise RuntimeError(f"目标平铺文件存在 {orphan_dst_files} 个文件无法匹配父目录")
                if not pending_dirs and orphan_dst_files == 0:
                    self._dst_unlisted.clear()
                    dst_nm_root = str(self._dst_ep.get("path") or "").strip("/").rsplit("/", 1)[-1] or rcid
                    self._save_115_disk_snapshot(dst_aid, rcid, dst_nm_root, dst_anc, flat_dirs, flat_files)
            except CallAbortedError:
                raise
            except Exception as exc:
                if _is_risk_error(exc):
                    raise ListingBlockedError(f"115 目标目录列举被限制: {exc}") from exc
                self._log(f"[hub115-backup] 115 目标平铺快照失败（回退 BFS 逐目录列举）: {exc}")
                self._dst_files_index.clear()
                self._dst_dup_dirs.clear()
                self._dst_extra_files.clear()
                self._dst_dirs_existing.clear()
                self._dst_dirs_orig.clear()
                self._dst_dir_spellings.clear()
                self._dst_file_spellings.clear()
                self._dst_dir_cache = {"": rcid}
                self._walk_dst_115(rcid, wanted)
        elif dk == "gdrive":
            assert self._gd_dst is not None
            root_id = str(self._dst_ep["id"] or "root")
            did = str(self._dst_ep.get("shared_drive_id") or "")
            self._dst_dir_cache[""] = root_id
            q_gd: deque[tuple[str, str, int, bool]] = deque([(root_id, "", 0, False)])  # 末项：在名称带 "/" 的目录内
            seen: set[str] = {root_id}
            here: dict[tuple[str, str], str] = {}  # (相对目录, 文件名) -> ID，不记带 "/" 目录里的
            while q_gd:
                fid, cur_rel, depth, slashed = q_gd.popleft()
                if depth > 25:  # 没列举到里面有什么：本目录及祖先不得整删（带 "/" 的目录内本来就不删）
                    self._mark_dup_dir_chain("" if slashed else cur_rel.casefold())
                    continue
                tok = ""
                while True:
                    self._check_stop()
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
                                inside = slashed or "/" in nm  # 拼出的路径会冒充别处的目录（可越出 keep_root）
                                if not inside:
                                    self._index_dst_dir(nrel, sid)  # 只有这里面的目录会被整删
                                elif not slashed:
                                    self._mark_dup_dir_chain(cur_rel.casefold())  # 装着它的正常目录链也不得整删
                                if not (self._sync_mode == "copy" and self._selected_items and nrel.casefold() not in self._src_expected_dirs):
                                    q_gd.append((sid, nrel, depth + 1, inside))
                        else:
                            d_cf, n_cf = cur_rel.casefold(), nm.casefold()
                            dmap = self._dst_files_index.setdefault(d_cf, {})
                            if not slashed and here.setdefault((d_cf, n_cf), str(it["id"])) != str(it["id"]):  # 同目录同名：看不见的那个不能随目录删掉
                                self._mark_dup_dir_chain(d_cf)
                            dmap[n_cf] = {
                                "id": str(it["id"]),
                                "name": nm,
                                "size": int(it.get("size") or 0),
                                "sha1": str(it.get("sha1") or "").upper(),
                                "keep": slashed,
                            }
                            if not slashed:
                                self._index_dst_file(cur_rel, dmap[n_cf])
                    tok = str(page.get("next_page_token") or "")
                    if not tok:
                        break

    def _get_local_dst_root_real(self) -> str:
        if self._dst_local_root_real:
            return self._dst_local_root_real
        raw_root = self._dst_local_root_abs or self._dst_dir_cache.get("") or str(self._dst_ep.get("path") or "")
        if not raw_root:
            raise ValueError("安全拦截：本机目标根目录未初始化")
        lbs = LocalBrowseService(lambda: self._cfg)
        root_abs = lbs.assert_allowed_path(raw_root, must_exist=False, role="dst")
        self._dst_local_root_abs = root_abs
        self._dst_local_root_real = os.path.realpath(root_abs)
        return self._dst_local_root_real

    def _ensure_dest_dir(self, rel_dir: str) -> str:
        dk = self._dst_ep["kind"]
        if dk == "local" or _is_mount_ep(self._dst_ep):
            rd = _validate_safe_rel_dir(rel_dir)
        else:
            rd = str(rel_dir or "").strip("/")
        key = rd.casefold()
        real, collided = "", False

        def known() -> Optional[str]:
            nonlocal real, collided
            with self._meta_lock:
                real, collided = self._match_dst_dir(rd)
                return self._dst_dir_spellings.get(key, {}).get(real) if collided else self._dst_dir_cache.get(key)

        hit = known()
        if hit is not None and key not in self._dst_unlisted:
            return hit
        with self._meta_lock:
            lk = self._dst_dir_locks.setdefault(key, threading.Lock())

        with lk:
            hit = known()
            if hit is not None:
                self._list_before_writing(rd)
                return hit
            if dk == "115":
                self._check_stop()  # 排队等锁期间可能已命中风控或被终止
            parent_rel, leaf = rd.rsplit("/", 1) if "/" in rd else ("", rd)
            parent_id = self._ensure_dest_dir(parent_rel)
            hit = known()  # 父目录刚补列时可能已看到本目录
            if hit is not None:
                self._list_before_writing(rd)
                return hit
            if _is_mount_ep(self._dst_ep):
                assert self._mount_dst is not None
                _validate_safe_filename(leaf)
                target_rel = join_rel_path(parent_id, leaf)
                self._mount_dst.mkdir(target_rel)
                new_id = target_rel
            elif dk == "local":
                _validate_safe_filename(leaf)
                root_real = self._get_local_dst_root_real()
                _assert_within_local_root(root_real, parent_id, allow_root=True)
                target = os.path.normpath(os.path.join(parent_id, leaf))
                if os.path.islink(target):
                    raise ValueError(f"安全拦截：目标目录 {leaf!r} 为符号链接，已拒绝写入")
                real_t = _assert_within_local_root(root_real, target, allow_root=False)
                blk, why = LocalBrowseService(lambda: self._cfg).is_blocked(real_t)
                if blk:
                    raise ValueError(why)
                os.makedirs(target, exist_ok=True)
                _assert_within_local_root(root_real, target, allow_root=False)
                new_id = target
            elif dk == "115":
                assert self._api115 is not None
                if self._sync_mode == "sync":
                    new_id = str(self._api115.ensure_dir(leaf, pid=parent_id))
                else:
                    new_id, created = self._api115.create_dir(leaf, pid=parent_id)
                    if not created:  # 本来就在：列完才知道里面有什么
                        with self._meta_lock:
                            self._dst_unlisted.setdefault(key, {})[new_id] = real
            elif dk == "gdrive":
                assert self._gd_writer is not None
                res = self._gd_writer.create_folder(parent_id, leaf)
                new_id = str(res["id"])
            else:
                raise ValueError(f"不支持的目标类型: {dk!r}")
            with self._meta_lock:
                if collided:  # 小写缓存分不开重名目录
                    self._dst_dir_spellings.setdefault(key, {})[real] = new_id
                else:
                    self._dst_dir_cache[key] = new_id
            self._list_before_writing(rd)
            return new_id

    # ============================================================ 3. 源流适配器

    def _open_src_reader(self, src_id: str, size: int) -> tuple[Callable[[int, int, bytearray], int], Callable[[], None]]:
        """返回 (read_exact_at(offset, want, buf)->got, close_fn)。"""
        sk = self._src_ep["kind"]
        if _is_mount_ep(self._src_ep):
            assert self._mount_src is not None
            rh = self._mount_src.open_read(src_id, size)

            def _read_mount(offset: int, want: int, buf: bytearray) -> int:
                # 挂载驱动单次读可能短读（SMB 原始 IO 受协议块大小限制），此处循环读满保证与其他源一致的 read_exact 语义
                want_n = min(max(0, int(want)), len(buf))
                mv = memoryview(buf)
                got = 0
                while got < want_n:
                    ctrl = self._read_control()
                    if ctrl in ("pause", "cancel"):
                        raise InterruptedError(ctrl)
                    step = min(_HASH_CHUNK * 8, want_n - got)
                    tmp = bytearray(step)
                    n = int(rh.readinto_at(offset + got, step, tmp) or 0)
                    if n <= 0:
                        break
                    mv[got : got + n] = tmp[:n]
                    got += n
                return got

            return _read_mount, rh.close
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
            src_api = self._api115_src or self._api115
            assert src_api is not None
            reader = P115StreamReader(src_api, src_id, expected_size=size, timeout=60.0)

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

    def _resolve_conflict(self, rel_dir: str, name: str, size: int, sha1: str, *, src_mtime: int = 0) -> tuple[str, str, Optional[dict[str, Any]]]:
        """返回 (action: 'skip'|'proceed', final_name, existing_entry_or_None)。"""
        with self._meta_lock:
            dmap = self._dst_files_index.get(rel_dir.casefold()) or {}
            ex = dmap.get(name.casefold())
            real, collided = self._match_dst_dir(rel_dir)
            want = f"{real}/{name}" if real else name
            spellings = {} if "/" in name else self._dst_file_spellings.get(want.casefold()) or {}
            if collided or len(spellings) > 1:
                if self._conflict == "replace":
                    pick = self._pick_spelling(spellings, want)
                else:  # 跳过/改名不覆盖任何现有文件，不必区分是哪一个
                    pick = want if want in spellings else next((p for p in spellings if p.rpartition("/")[0] == real), "")
                ex = spellings.get(pick)
        if ex is None:
            return "proceed", name, None

        ex_sz = int(ex.get("size") or -1)
        ex_sha = str(ex.get("sha1") or "").upper()
        dst_mount = _is_mount_ep(self._dst_ep)
        # 同名同 SHA-1 直接跳过（若目标为宿主机本机目录则按需核对本机 SHA-1）
        if ex_sz == size and size >= 0:
            if sha1 and ex_sha and sha1 == ex_sha:
                return "skip", name, ex
            if dst_mount:
                # 挂载存储（本地/SMB/SFTP）快照不含 SHA-1：同名同大小视为已存在，避免定时增量备份每次全量重传覆盖
                return "skip", name, ex
            if self._dst_ep["kind"] == "local" and sha1 and ex.get("id") and os.path.isabs(str(ex["id"])) and os.path.isfile(str(ex["id"])):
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
            elif not sha1 and self._dst_ep["kind"] == "115" and ex_sz == size:
                # 源端尚未计算 SHA-1（本地/挂载快速路径）时：若为 replace 且源 mtime 晚于目标，则放行算哈希核对
                ex_mt = int(ex.get("mtime") or 0)
                if not (self._conflict == "replace" and src_mtime > 0 and ex_mt > 0 and src_mtime > ex_mt):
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

            # 本机/挂载源仅在确实需要传输（非跳过）时，才在工作线程并发算 SHA-1（用于 115 秒传与完整性校验）
            if not sha1:
                fast_act, _fast_nm, fast_ex = self._resolve_conflict(rel_dir, name, size, "", src_mtime=mtime)
                if fast_act == "skip":
                    why = "目标已存在同名同大小文件（秒跳）" if (fast_ex and int(fast_ex.get("size") or -1) == size) else "冲突策略=跳过"
                    self._save_item_state(
                        item_id,
                        state="exists",
                        reason=why,
                        fid=str((fast_ex or {}).get("id") or ""),
                        pickcode=str((fast_ex or {}).get("pickcode") or ""),
                    )
                    return

            preid = ""
            if _is_mount_ep(self._src_ep) and self._dst_ep["kind"] == "115" and not sha1:
                sha1, preid, real_sz = self._hash_mount_file(src_id, size)
                size = real_sz
            elif self._src_ep["kind"] == "local" and not _is_mount_ep(self._src_ep) and not sha1:
                if not os.path.isfile(src_id):
                    self._save_item_state(item_id, state="failed", reason=f"本机源文件不存在: {src_id}")
                    return
                sha1, preid, real_sz = _hash_local_file(src_id, stop_event=self._stop_event, check_ctrl=self._read_control)
                size = real_sz

            dk = self._dst_ep["kind"]
            # 115 增量备份先确保目录：本来就在的目录会在此补列，之后才能判断同名
            dst_parent = self._ensure_dest_dir(rel_dir) if dk == "115" and self._sync_mode != "sync" else None
            act, final_name, existing = self._resolve_conflict(rel_dir, name, size, sha1, src_mtime=mtime)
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

            if dst_parent is None:
                dst_parent = self._ensure_dest_dir(rel_dir)
            if dk == "115":
                self._check_stop()
                self._transfer_to_115(item_id, src_id, rel_dir, final_name, dst_parent, size, sha1, preid, existing)
            elif dk == "gdrive":
                self._transfer_to_gdrive(item_id, src_id, rel_dir, final_name, dst_parent, size, sha1, existing)
            elif _is_mount_ep(self._dst_ep):
                self._transfer_to_mount(item_id, src_id, rel_dir, final_name, dst_parent, size, sha1, mtime, existing)
            elif dk == "local":
                self._transfer_to_local(item_id, src_id, rel_dir, final_name, dst_parent, size, sha1, mtime, existing)
        except (InterruptedError, CallAbortedError) as exc:
            if self._risk_hit():
                self._halt(exc)
            self._save_item_state(item_id, state="need_upload", reason=self._halt_reason or "任务暂停/取消，保留待续传")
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
            acc_lbl = "115 主账号" if int(self._dst_ep.get("account_id") or 0) == 0 else f"115 账号「{self._dst_ep.get('account_name') or self._dst_ep.get('account_id')}」"
            self._save_item_state(item_id, state="failed", reason=f"{acc_lbl}{'暂不可用' if isinstance(exc, CookieUnconfirmedError) else '失效'}: {exc}")
            self._stop_event.set()
        except Exception as exc:
            if isinstance(exc, ListingBlockedError) or self._risk_hit():
                self._halt(exc)
                self._save_item_state(item_id, state="need_upload", reason=self._halt_reason)
            elif self._stop_requested():  # 停机指令被客户端包成了普通异常
                self._save_item_state(item_id, state="need_upload", reason="任务暂停/取消，保留待续传")
            else:
                self._save_item_state(item_id, state="failed", reason=f"传输异常: {type(exc).__name__}: {exc}"[:260])
        finally:
            if self._telemetry is not None:
                self._telemetry.finish_item(item_id)
            self._budget.release_file_base()

    # ---------- 目标 1：上传到 115（local/mount/GD/115 → 115：秒传优先 + 先传后删原子替换 + OSS 兜底） ----------
    def _read_gd_range(self, file_id: str, size: int, byte_range: str) -> bytes:
        assert self._gd_src is not None
        spec = str(byte_range or "").strip()
        if spec.lower().startswith("bytes="):
            spec = spec[6:].strip()
        if "-" not in spec:
            raise ValueError(f"非法 byte_range: {byte_range!r}")
        s_raw, e_raw = spec.split("-", 1)
        start = int(s_raw) if s_raw.strip().isdigit() else 0
        end = int(e_raw) if e_raw.strip().isdigit() else max(0, size - 1)
        if size > 0:
            end = min(end, size - 1)
        want = max(0, end - start + 1)
        if want <= 0:
            return b""
        if want > 16 * 1024 * 1024:
            raise ValueError(f"sign_check 区间过大 ({want} bytes)")
        stream = self._gd_src.open_stream(file_id, offset=start, expected_size=size, timeout=30.0)
        try:
            out = bytearray()
            while len(out) < want:
                chunk = stream.read(min(262144, want - len(out)))
                if not chunk:
                    break
                out.extend(chunk)
            return bytes(out)
        finally:
            try:
                stream.abort()
            except Exception:
                try:
                    stream.close()
                except Exception:
                    pass

    def _finalize_replace_115(self, old_id: str, new_fid: str, upload_name: str, final_name: str) -> tuple[bool, str]:
        """新文件已传上去：改名删旧要做完，期间不响应暂停/终止与风控停机。"""
        self._tls.replacing = True
        try:
            return self._swap_replaced_115(old_id, new_fid, upload_name, final_name)
        finally:
            self._tls.replacing = False

    def _swap_replaced_115(self, old_id: str, new_fid: str, upload_name: str, final_name: str) -> tuple[bool, str]:
        assert self._api115 is not None
        nf = str(new_fid or "").strip()
        oid = str(old_id or "").strip()
        if not nf:
            return False, f"覆盖替换未返回新文件 file_id，已保留原文件 ({oid})；临时文件 {upload_name} 请核对"
        need_rename = (upload_name != final_name)
        renamed_ok = not need_rename
        deleted_old = False
        if need_rename:
            try:
                # 优先直接改名成功后再删旧，最大化原子性；若 115 拒绝同名改名再兜底删旧后重试
                self._api115.batch_rename([(nf, final_name)], allow_ext_change=True)
                renamed_ok = True
            except Exception as exc_r1:
                if _is_risk_error(exc_r1) or self._risk_hit():  # 删了旧的很可能改不成新的
                    return False, f"115 风控中未改名，旧文件保留，新文件暂名 {upload_name}: {exc_r1}"
                if oid and oid != nf:
                    try:
                        self._api115.batch_delete([oid])
                        deleted_old = True
                    except Exception as exc_del:
                        self._log(f"[hub115-backup] 覆盖替换删除旧文件失败 (old={oid}): {exc_del}")
                        return False, f"覆盖替换改名冲突且删除旧文件失败: {exc_r1} / {exc_del}"
                    try:
                        self._api115.batch_rename([(nf, final_name)], allow_ext_change=True)
                        renamed_ok = True
                    except Exception as exc_r2:
                        self._log(f"[hub115-backup] 覆盖替换重命名新文件失败 (new={nf}, tmp={upload_name}): {exc_r2}")
                        return False, f"旧文件已移除但临时文件改名失败 ({upload_name} -> {final_name}): {exc_r2}"
                else:
                    return False, f"覆盖替换重命名失败 ({upload_name} -> {final_name}): {exc_r1}"
        if oid and oid != nf and not deleted_old and renamed_ok:
            try:
                self._api115.batch_delete([oid])
            except Exception as exc_del:
                self._log(f"[hub115-backup] 覆盖替换删除旧文件告警 (old={oid}，新文件已就位): {exc_del}")
        return True, ""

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

        # 若同名覆盖，先用临时名上传，成功后再删旧文件并改回正式名，杜绝失败丢旧版本（P1-4）
        replacing_old_id = ""
        upload_name = final_name
        if existing is not None and self._conflict == "replace" and existing.get("id"):
            replacing_old_id = str(existing["id"])
            upload_name = f"{final_name}.hub115tmp_{item_id}"

        # 1) 115 4.0 秒传优先（0 配额消耗！）
        rr_fn = None
        if _is_mount_ep(self._src_ep):
            rr_fn = lambda sc: self._read_mount_range(src_id, size, sc)
        elif self._src_ep["kind"] == "115" and (self._api115_src or self._api115) is not None:
            _sa = self._api115_src or self._api115
            assert _sa is not None
            rr_fn = lambda sc, _pc=src_id, _a=_sa: _a.download_range(_pc, sc)
        elif self._src_ep["kind"] == "gdrive" and self._gd_src is not None:
            rr_fn = lambda sc, _fid=src_id, _sz=size: self._read_gd_range(_fid, _sz, sc)
        elif self._src_ep["kind"] == "local":
            rr_fn = lambda sc: _read_local_range(src_id, sc)
        try:
            ir = self._api115.upload_init_full(
                filename=upload_name,
                sha1=sha1,
                filesize=size,
                pid=dst_cid,
                preid=preid,
                read_range_fn=rr_fn,
            )
        except ValueError as exc_rr:
            if self._transfer_mode == "rapid_only":
                self._save_item_state(item_id, state="miss", reason=f"纯秒传校验降级跳过: {str(exc_rr)[:160]}", dst_cid=dst_cid, sha1=sha1)
                return
            self._log(f"[hub115-backup] 秒传初始化回退重试 (无 read_range_fn): {exc_rr}")
            ir = self._api115.upload_init_full(
                filename=upload_name,
                sha1=sha1,
                filesize=size,
                pid=dst_cid,
                preid=preid,
                read_range_fn=None,
            )
        st_i = int(ir.get("status") or 0)
        if st_i == 2:
            fid = str(ir.get("file_id") or "")
            pc = str(ir.get("pickcode") or "")
            if replacing_old_id:
                ok_rep, err_rep = self._finalize_replace_115(replacing_old_id, fid, upload_name, final_name)
                if not ok_rep:
                    self._save_item_state(item_id, state="uncertain", reason=err_rep, fid=fid, pickcode=pc, dst_cid=dst_cid, sha1=sha1)
                    return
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
        committing = False
        try:
            if size < SIMPLE_PUT_THRESHOLD:
                buf = bytearray(size)
                n = read_fn(0, size, buf)
                if telem is not None:
                    telem.on_dl_bytes(item_id, n)
                if self._rate_lim is not None:
                    self._rate_lim.wait(n, self._stop_event)
                md5_b64 = base64.b64encode(hashlib.md5(memoryview(buf)[:n]).digest()).decode("ascii")
                committing = True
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
                    stop_check=lambda: self._stop_event.is_set() or self._read_control() in ("pause", "cancel"),
                )
                if telem is not None:
                    telem.on_part_committed(item_id, 1, n)
                fid = str(cb_res.get("file_id") or "")
                pc = str(cb_res.get("pickcode") or "")
                if replacing_old_id:
                    ok_rep, err_rep = self._finalize_replace_115(replacing_old_id, fid, upload_name, final_name)
                    if not ok_rep:
                        self._save_item_state(item_id, state="uncertain", reason=err_rep, fid=fid, pickcode=pc, dst_cid=dst_cid, bytes_sent=bytes_sent_tot, sha1=sha1)
                        return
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
                    lim_bps = float(getattr(self._rate_lim, "bps", 0.0) or 0.0) if self._rate_lim is not None else 0.0
                    low_rate = 0.0 < lim_bps < 2 * 1024 * 1024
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
                        stop_check=lambda: self._stop_event.is_set() or pipe_stop.is_set() or self._read_control() in ("pause", "cancel"),
                        min_speed_bps=0.0 if low_rate else 128 * 1024.0,
                        max_elapsed=0.0 if low_rate else 240.0,
                        recycle_slow_bps=0.0 if low_rate else 512 * 1024.0,
                    )
                    parts_done.append((pno, etag))
                    if telem is not None:
                        telem.on_part_committed(item_id, pno, got)
            except Exception:
                pipe_stop.set()
                try:  # 取空队列，读取线程才放得下结束标记
                    while part_q.get(timeout=5.0) is not None:
                        pass
                except queue.Empty:
                    pass
                raise
            finally:
                pt.join(timeout=5.0)

            if prod_err:
                raise prod_err[0]
            if self._stop_event.is_set() or self._read_control() in ("pause", "cancel"):
                if upload_id and not self._risk_hit():
                    self._oss.abort(bucket, obj_key, upload_id)
                raise InterruptedError(self._read_control() or "pause")

            if telem is not None:
                telem.set_phase(item_id, "completing")
            committing = True
            cb_res = self._oss.complete(bucket, obj_key, upload_id, parts_done, callback=cb_str, callback_var=cbv_str)
            fid = str(cb_res.get("file_id") or "")
            pc = str(cb_res.get("pickcode") or "")
            if replacing_old_id:
                ok_rep, err_rep = self._finalize_replace_115(replacing_old_id, fid, upload_name, final_name)
                if not ok_rep:
                    self._save_item_state(item_id, state="uncertain", reason=err_rep, fid=fid, pickcode=pc, dst_cid=dst_cid, bytes_sent=bytes_sent_tot, sha1=sha1)
                    return
            self._save_item_state(item_id, state="ok", via="upload", reason=f"实体分片上传完成 ({len(parts_done)} 片)", fid=fid, pickcode=pc, dst_cid=dst_cid, bytes_sent=bytes_sent_tot, sha1=sha1)
            self._record_115_fs_op(dst_cid, fid, pc, final_name, sha1, size)
        except OssCancelledError:
            if upload_id and not self._risk_hit():
                self._oss.abort(bucket, obj_key, upload_id)
            raise InterruptedError(self._read_control() or "pause")
        except OssError as exc:  # OssError 是 RuntimeError 的子类，须排在前面
            if self._risk_hit():
                raise
            if exc.status_code != 203 and upload_id:
                self._oss.abort(bucket, obj_key, upload_id)
            if exc.status_code == 203:
                why = "OSS 已合并但 115 回调异常 (203)"
            elif committing and (exc.retryable or exc.oss_code == "NoSuchUpload"):
                why = "OSS 提交结果未知，重跑时先核对目标目录"
            else:
                raise
            self._save_item_state(item_id, state="uncertain", reason=f"{why}: {str(exc)[:180]}", dst_cid=dst_cid, bytes_sent=bytes_sent_tot, sha1=sha1)
        except RuntimeError as exc:
            if str(exc) == "__QUOTA_STOP__":
                if upload_id:
                    self._oss.abort(bucket, obj_key, upload_id)
                self._save_item_state(item_id, state="quota_deferred", reason="触发 24h 配额硬熔断，等待额度释放自动续传", defer_until=quota_hit[0], dst_cid=dst_cid, bytes_sent=bytes_sent_tot, sha1=sha1)
                return
            raise
        finally:
            close_src()
            with self._db_lock:
                self._quota.release_reservation(self._conn, res_id)

    def _record_115_fs_op(self, dst_cid: str, fid: str, pc: str, name: str, sha1: str, size: int) -> None:
        if not self._target_mappings or not fid or int(self._dst_ep.get("account_id") or 0) != 0:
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

    # ---------- 目标 3：下载/同步到挂载存储（local/smb/sftp 原子写入） ----------
    def _transfer_to_mount(
        self,
        item_id: int,
        src_id: str,
        rel_dir: str,
        final_name: str,
        dst_parent_rel: str,
        size: int,
        sha1: str,
        mtime: int,
        existing: Optional[dict[str, Any]],
    ) -> None:
        assert self._mount_dst is not None
        telem = self._telemetry
        _validate_safe_rel_dir(rel_dir)
        _validate_safe_filename(final_name)
        dst_rel = join_rel_path(dst_parent_rel, final_name)
        part_sz = 16 * 1024 * 1024
        dk = self._dst_ep["kind"]
        use_p115_fast = (
            self._src_ep["kind"] == "115"
            and dk == "local"
            and hasattr(self._mount_dst, "resolve_abs")
            and size >= 8 * 1024 * 1024
        )
        self._save_item_state(item_id, state="uploading", reason=f"流式写入 {dk.upper()} 挂载存储中", dst_cid=dst_parent_rel, sha1=sha1)
        if telem is not None:
            telem.start_item(
                item_id=item_id,
                name=final_name,
                rel_dir=rel_dir,
                drive_name=str(self._src_ep.get("drive_name") or self._src_ep["kind"]),
                dst_path=str(self._dst_ep.get("path") or "/"),
                src_kind=self._src_ep["kind"],
                dst_kind=dk,
                size=size,
                part_size=part_sz,
                lanes=2 if use_p115_fast else 1,
            )
            telem.set_phase(item_id, "transferring")

        if use_p115_fast:
            # 115 -> 本机挂载高速路径：IDM 同款双长连接直写落盘（整文件仅 2 次 HTTP GET）
            self._mount_dst._assert_writable()  # type: ignore[attr-defined]
            dst_abs = self._mount_dst.resolve_abs(dst_rel, allow_root=False)  # type: ignore[attr-defined]
            tmp_abs = dst_abs + ".hub115.part"
            if os.path.islink(dst_abs) or os.path.islink(tmp_abs):
                raise ValueError(f"安全拦截：目标文件 {final_name!r} 为符号链接，已拒绝覆盖")
            os.makedirs(os.path.dirname(dst_abs), exist_ok=True)
            src_api = self._api115_src or self._api115
            assert src_api is not None
            reader = P115StreamReader(src_api, src_id, expected_size=size, timeout=60.0)
            t_lock = threading.Lock()
            ctrl_ts = [0.0]
            ctrl_val = [""]
            acc_bytes = [0]

            def _fast_ctrl() -> str:
                if self._stop_event.is_set():
                    return "pause"
                now_c = time.monotonic()
                if (now_c - ctrl_ts[0]) >= 0.35:
                    with t_lock:
                        if (now_c - ctrl_ts[0]) >= 0.35:
                            ctrl_val[0] = self._read_control()
                            ctrl_ts[0] = now_c
                return ctrl_val[0]

            def _on_fast_bytes(lane_idx: int, nb: int) -> None:
                if telem is None:
                    return
                with t_lock:
                    telem.on_dl_bytes(item_id, nb)
                    telem.on_up_bytes(item_id, lane_idx, nb)
                    acc_bytes[0] += nb
                    if acc_bytes[0] >= part_sz:
                        telem.on_part_committed(item_id, lane_idx, acc_bytes[0])
                        acc_bytes[0] = 0

            try:
                calc_sha = reader.download_to_file(
                    tmp_abs,
                    lanes=2,
                    on_bytes=_on_fast_bytes,
                    check_stop=_fast_ctrl,
                    rate_wait=(lambda nb: self._rate_lim.wait(nb, self._stop_event)) if self._rate_lim is not None else None,
                )
                if sha1 and len(sha1) == 40 and calc_sha != sha1:
                    raise RuntimeError(f"写入 SHA-1 校验不一致 (期望 {sha1[:10]} 实得 {calc_sha[:10]})")
                os.replace(tmp_abs, dst_abs)
                if mtime > 0:
                    try:
                        os.utime(dst_abs, (mtime, mtime))
                    except OSError:
                        pass
                self._save_item_state(
                    item_id,
                    state="ok",
                    via="upload",
                    reason=f"双连接直写 {dk.upper()} 挂载存储完成",
                    fid=dst_rel,
                    dst_cid=dst_parent_rel,
                    bytes_sent=size,
                    sha1=calc_sha,
                )
                return
            except Exception:
                try:
                    if os.path.exists(tmp_abs):
                        os.remove(tmp_abs)
                except OSError:
                    pass
                raise
            finally:
                reader.close()

        read_fn, close_src = self._open_src_reader(src_id, size)
        try:
            sha_h = hashlib.sha1()
            buf = bytearray(_HASH_CHUNK)
            off = [0]
            pno = [1]
            p_acc = [0]
            ctrl_ts = [0.0]
            ctrl_val = [""]

            def _stream_ctrl() -> str:
                if self._stop_event.is_set():
                    return "pause"
                now_c = time.monotonic()
                if (now_c - ctrl_ts[0]) >= 0.35:
                    ctrl_val[0] = self._read_control()
                    ctrl_ts[0] = now_c
                return ctrl_val[0]

            def _read_chunk(want: int) -> bytes:
                if size > 0 and off[0] >= size:
                    return b""
                st_c = _stream_ctrl()
                if st_c in ("pause", "cancel"):
                    raise InterruptedError(st_c)
                step = min(len(buf), int(want or len(buf)))
                if size > 0:
                    step = min(step, size - off[0])
                if step <= 0:
                    return b""
                got = read_fn(off[0], step, buf)
                if got <= 0:
                    return b""
                data = bytes(memoryview(buf)[:got])
                if telem is not None:
                    telem.on_dl_bytes(item_id, got)
                if self._rate_lim is not None:
                    self._rate_lim.wait(got, self._stop_event)
                sha_h.update(data)
                if telem is not None:
                    telem.on_up_bytes(item_id, pno[0], got)
                off[0] += got
                p_acc[0] += got
                if p_acc[0] >= part_sz:
                    if telem is not None:
                        telem.on_part_committed(item_id, pno[0], p_acc[0])
                    pno[0] += 1
                    p_acc[0] = 0
                return data

            self._mount_dst.write_stream(
                dst_rel,
                _read_chunk,
                expected_size=size,
                mtime=mtime,
                atomic=True,
                check_stop=_stream_ctrl,
            )
            if off[0] != size and size > 0:
                raise RuntimeError(f"写入长度不完整 ({off[0]}/{size})")
            calc_sha = sha_h.hexdigest().upper()
            if sha1 and len(sha1) == 40 and calc_sha != sha1:
                try:
                    self._mount_dst.delete(dst_rel)
                except Exception:
                    pass
                raise RuntimeError(f"写入 SHA-1 校验不一致 (期望 {sha1[:10]} 实得 {calc_sha[:10]})")
            self._save_item_state(
                item_id,
                state="ok",
                via="upload",
                reason=f"已写入 {dk.upper()} 挂载存储",
                fid=dst_rel,
                dst_cid=dst_parent_rel,
                bytes_sent=off[0],
                sha1=calc_sha,
            )
        finally:
            close_src()

    # ---------- 目标 4：下载/同步到本机目录（115/GD/本机 → 本机原子校验落盘） ----------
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
        _validate_safe_rel_dir(rel_dir)
        _validate_safe_filename(final_name)
        root_real = self._get_local_dst_root_real()
        _assert_within_local_root(root_real, dst_dir_abs, allow_root=True)
        dst_final = os.path.normpath(os.path.join(dst_dir_abs, final_name))
        dst_part = dst_final + ".hub115.part"
        if os.path.islink(dst_final) or os.path.islink(dst_part):
            raise ValueError(f"安全拦截：目标文件 {final_name!r} 为符号链接，已拒绝覆盖")
        real_final = _assert_within_local_root(root_real, dst_final, allow_root=False)
        _assert_within_local_root(root_real, dst_part, allow_root=False)
        blk, why = LocalBrowseService(lambda: self._cfg).is_blocked(real_final)
        if blk:
            raise ValueError(why)
        part_sz = 16 * 1024 * 1024
        use_p115_fast = self._src_ep["kind"] == "115" and size >= 8 * 1024 * 1024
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
                lanes=2 if use_p115_fast else 1,
            )
            telem.set_phase(item_id, "transferring")

        if use_p115_fast:
            src_api = self._api115_src or self._api115
            assert src_api is not None
            reader = P115StreamReader(src_api, src_id, expected_size=size, timeout=60.0)
            t_lock = threading.Lock()
            ctrl_ts = [0.0]
            ctrl_val = [""]
            acc_bytes = [0]

            def _fast_ctrl_l() -> str:
                if self._stop_event.is_set():
                    return "pause"
                now_c = time.monotonic()
                if (now_c - ctrl_ts[0]) >= 0.35:
                    with t_lock:
                        if (now_c - ctrl_ts[0]) >= 0.35:
                            ctrl_val[0] = self._read_control()
                            ctrl_ts[0] = now_c
                return ctrl_val[0]

            def _on_fast_bytes_l(lane_idx: int, nb: int) -> None:
                if telem is None:
                    return
                with t_lock:
                    telem.on_dl_bytes(item_id, nb)
                    telem.on_up_bytes(item_id, lane_idx, nb)
                    acc_bytes[0] += nb
                    if acc_bytes[0] >= part_sz:
                        telem.on_part_committed(item_id, lane_idx, acc_bytes[0])
                        acc_bytes[0] = 0

            try:
                calc_sha = reader.download_to_file(
                    dst_part,
                    lanes=2,
                    on_bytes=_on_fast_bytes_l,
                    check_stop=_fast_ctrl_l,
                    rate_wait=(lambda nb: self._rate_lim.wait(nb, self._stop_event)) if self._rate_lim is not None else None,
                )
                if sha1 and len(sha1) == 40 and calc_sha != sha1:
                    raise RuntimeError(f"写入 SHA-1 校验不一致 (期望 {sha1[:10]} 实得 {calc_sha[:10]})")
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
                    reason="双连接直写本机完成",
                    fid=dst_final,
                    dst_cid=dst_dir_abs,
                    bytes_sent=size,
                    sha1=calc_sha,
                )
                return
            except Exception:
                try:
                    if os.path.exists(dst_part):
                        os.remove(dst_part)
                except OSError:
                    pass
                raise
            finally:
                reader.close()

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

    # ============================================================ 5. 同 SHA-1 批量搬迁/改名复用与顶层空子树清理

    def _fs_count_115(self, cid: str) -> Optional[int]:
        if self._api115 is None:
            return None
        ck = getattr(self._api115, "cookie_client", None)
        if ck is None:
            return None
        for attempt in range(4):
            try:
                res = ck.fs_files({"cid": int(cid), "limit": 1, "offset": 0, "show_dir": 1})
                if isinstance(res, dict) and res.get("state", True):
                    return int(res.get("count") or 0)
            except Exception:
                pass
            time.sleep(1.0 + attempt * 0.5)
        return None

    def _fs_move_chunk_verified_115(
        self,
        cids: list[str],
        dst_parent_cid: str,
        dst_label: str,
        before_cnt: Optional[int],
    ) -> tuple[list[str], Optional[int]]:
        """使用实测最稳的 Cookie fs_move(chunk=50) 执行整批目录/文件移动，并轮询校验目标计数；遇 990009 自动退避重试，冲突二分隔离。"""
        if not cids or self._api115 is None:
            return [], before_cnt
        ck = getattr(self._api115, "cookie_client", None)
        if ck is None:
            try:
                bm_res = self._api115.batch_move(cids, dst_parent_cid, check_conflict=True)
                return [str(x) for x in (bm_res.get("moved_fids") or [])], before_cnt
            except Exception as exc:
                self._log(f"[hub115-backup] batch_move 回退失败 ({dst_label}): {exc}")
                return [], before_cnt

        cur_before = self._fs_count_115(dst_parent_cid) if before_cnt is None else before_cnt
        resp: Any = None
        for attempt in range(10):
            if self._stop_event.is_set() or self._read_control() in ("pause", "cancel"):
                return [], cur_before
            try:
                with self._api115.gate.lock:
                    resp = ck.fs_move([int(x) for x in cids], pid=int(dst_parent_cid))
            except Exception as exc:
                self._log(f"[hub115-backup] fs_move 异常 len={len(cids)} -> {dst_label} (try={attempt+1}): {exc}")
                time.sleep(min(15.0, 2.5 * (attempt + 1)))
                continue
            if isinstance(resp, dict) and resp.get("state"):
                break
            errno = resp.get("errno") or resp.get("code") if isinstance(resp, dict) else None
            msg = str((resp or {}).get("error") or (resp or {}).get("msg") or resp) if isinstance(resp, dict) else str(resp)
            if errno in (990009, 990019, 590031):
                time.sleep(min(15.0, 2.5 + attempt * 1.5))
                continue
            if len(cids) == 1:
                self._log(f"[hub115-backup] 单项移动跳过 ({cids[0]} -> {dst_label}, errno={errno}): {msg}")
                return [], cur_before
            mid = len(cids) // 2
            m1, cur_before = self._fs_move_chunk_verified_115(cids[:mid], dst_parent_cid, dst_label, cur_before)
            m2, cur_before = self._fs_move_chunk_verified_115(cids[mid:], dst_parent_cid, dst_label, cur_before)
            return m1 + m2, cur_before
        else:
            self._log(f"[hub115-backup] fs_move 重试耗尽 len={len(cids)} -> {dst_label}: {resp}")
            return [], cur_before

        if cur_before is None:
            return list(cids), None

        expected = cur_before + len(cids)
        cur = self._fs_count_115(dst_parent_cid)
        if cur is not None and cur >= expected:
            return list(cids), cur

        last_seen = cur if cur is not None else cur_before
        stale_ticks = 0
        for _ in range(40):
            if self._stop_event.is_set() or self._read_control() in ("pause", "cancel"):
                break
            time.sleep(0.5)
            cur = self._fs_count_115(dst_parent_cid)
            if cur is None:
                continue
            if cur >= expected:
                return list(cids), cur
            if cur > last_seen:
                last_seen = cur
                stale_ticks = 0
            else:
                stale_ticks += 1
                if stale_ticks >= 10:
                    break

        delta = (cur - cur_before) if cur is not None else 0
        if delta >= len(cids):
            return list(cids), cur
        if delta == 0:
            if len(cids) == 1:
                return [], cur
            mid = len(cids) // 2
            m1, cur = self._fs_move_chunk_verified_115(cids[:mid], dst_parent_cid, dst_label, cur)
            m2, cur = self._fs_move_chunk_verified_115(cids[mid:], dst_parent_cid, dst_label, cur)
            return m1 + m2, cur
        # 罕见部分到账：保守不盲目重搬，仅记未确认以防误删
        self._log(f"[hub115-backup] fs_move 部分到账 ({dst_label}): +{delta}/{len(cids)}")
        return [], cur

    def _safe_batch_rename_115(self, pairs: list[tuple[str, str]], old_names_map: dict[str, str]) -> set[str]:
        if not pairs or self._api115 is None:
            return set()
        renamed_set: set[str] = set()
        for i in range(0, len(pairs), 1000):
            if self._stop_event.is_set() or self._read_control() in ("pause", "cancel"):
                break
            chunk = pairs[i : i + 1000]
            try:
                br_res = self._api115.batch_rename(chunk, old_names=old_names_map, allow_ext_change=True)
                renamed_set.update(str(x) for x in (br_res.get("renamed_fids") or []))
            except Exception as exc:
                pr = getattr(exc, "partial_result", None)
                if isinstance(pr, Mapping):
                    renamed_set.update(str(x) for x in (pr.get("renamed_fids") or []))
                self._log(f"[hub115-backup] 批量改名复用异常: {exc}")
        return renamed_set

    def _plan_and_reuse_115_mirror(self, conn: sqlite3.Connection, cand_rows: list[dict[str, Any]], exact_ids: set[int]) -> int:
        """
        镜像同步阶段 2.5（三层高效复用，适配海量影片/剧集文件夹整理场景）：
          1a) 同父桶整目录批量改名（batch_rename 1,000/批，0 移动秒级完成）；
          1b) 跨父桶整目录分组批量移动（按目标父桶合并，Cookie fs_move chunk=50 同步校验 + 必要时整目录改名，零预建空影片目录）；
          2)  同目录纯文件改名（含 Pass 1 带出的目录内文件名差异，batch_rename 1,000/批）；
          3)  仅对已存在目标目录或 >=2 文件的同目标目录做文件级 batch_move，避免为单文件散落目录串行建目录退化。
        """
        if (
            self._sync_mode != "sync"
            or self._dst_ep["kind"] != "115"
            or self._api115 is None
            or self._scan_incomplete
            or not cand_rows
        ):
            return 0

        rem_pending = [
            cr for cr in cand_rows
            if int(cr["id"]) not in exact_ids and len(str(cr.get("sha1") or "").strip()) == 40
        ]
        if not rem_pending:
            return 0

        self._set_current("分析 115 整目录改名与搬移复用计划…")
        emit_master_fs = bool(self._target_mappings and int(self._dst_ep.get("account_id") or 0) == 0)
        fs_move_items: list[dict[str, Any]] = []
        fs_rename_items: list[dict[str, Any]] = []
        reused_total = 0

        def _commit_reused_rows(rows_batch: list[tuple[dict[str, Any], dict[str, Any], str, str]]) -> None:
            nonlocal reused_total
            if not rows_batch:
                return
            now_r = int(time.time())
            upd = [
                (rs, str(sf.get("id") or ""), str(sf.get("pickcode") or ""), dcid, str(sf.get("sha1") or ""), now_r, int(it["id"]))
                for it, sf, dcid, rs in rows_batch
            ]
            with self._db_lock, transaction(conn):
                conn.executemany(
                    "UPDATE rapid_job_items SET state='exists', reason=?, fid=?, pickcode=?, dst_cid=?, sha1=?, updated_at=? WHERE id=?",
                    upd,
                )
                rapid_job_recount(conn, self._job_id, in_tx=True)
            reused_total += len(rows_batch)

        # 建立目标端目录/文件辅助索引（纯内存毫秒级）
        with self._meta_lock:
            dst_has_subdir: set[str] = set()
            dst_children_cf: dict[str, set[str]] = {}
            for r_cf in self._dst_dirs_existing:
                par_cf, leaf_cf = r_cf.rsplit("/", 1) if "/" in r_cf else ("", r_cf)
                dst_children_cf.setdefault(par_cf, set()).add(leaf_cf)
                if par_cf:
                    dst_has_subdir.add(par_cf)
            dst_exact_dirs: set[str] = set()
            for r_cf, fmap in self._dst_files_index.items():
                for nm_cf in fmap:
                    if (r_cf, nm_cf) in self._src_expected_keys:
                        dst_exact_dirs.add(r_cf)
                        break

        pending_by_tdir: dict[str, list[dict[str, Any]]] = {}
        tdir_orig: dict[str, str] = {}
        sha1_to_tdirs: dict[str, set[str]] = {}
        for it in rem_pending:
            t_rel = str(it.get("rel_dir") or "").strip("/")
            t_cf = t_rel.casefold()
            sh_u = str(it.get("sha1") or "").strip().upper()
            pending_by_tdir.setdefault(t_cf, []).append(it)
            tdir_orig.setdefault(t_cf, t_rel)
            sha1_to_tdirs.setdefault(sh_u, set()).add(t_cf)

        claimed_pending_ids: set[int] = set()
        claimed_surplus_fids: set[str] = set()
        planned_dst_dirs: set[str] = set()
        planned_children_cf: dict[str, set[str]] = {}
        same_parent_dir_renames: list[dict[str, Any]] = []
        dir_move_groups: dict[str, list[dict[str, Any]]] = {}

        # ---------------- Pass 1：纯叶子目录整目录复用（同父桶改名 + 跨父桶批量移动） ----------------
        prune_scopes = self._collect_prune_scopes()
        for old_rel_cf in sorted(self._dst_files_index.keys()):
            if not old_rel_cf:
                continue
            if not self._in_prune_scope(old_rel_cf, prune_scopes):
                continue
            if old_rel_cf in self._dst_dup_dirs:
                continue
            with self._meta_lock:
                old_cid = self._dst_dirs_existing.get(old_rel_cf)
                if not old_cid:
                    continue
                if old_rel_cf in self._src_expected_dirs or old_rel_cf in dst_has_subdir or old_rel_cf in dst_exact_dirs:
                    continue
                fmap = self._dst_files_index.get(old_rel_cf) or {}
                if not fmap:
                    continue
                old_files = list(fmap.values())
                old_rel_orig = self._dst_dirs_orig.get(old_rel_cf, old_rel_cf)
            if not all(len(str(sf.get("sha1") or "").strip()) == 40 and sf.get("id") for sf in old_files):
                continue
            if any(self._filter.excludes(old_rel_cf, str(sf.get("name") or ""), sf.get("size"), sf.get("mtime")) for sf in old_files):
                continue

            first_sha = str(old_files[0].get("sha1") or "").strip().upper()
            cand_tdirs = sha1_to_tdirs.get(first_sha)
            if not cand_tdirs:
                continue

            old_par_cf, old_leaf_cf = old_rel_cf.rsplit("/", 1) if "/" in old_rel_cf else ("", old_rel_cf)
            old_leaf_orig = old_rel_orig.rsplit("/", 1)[-1] if "/" in old_rel_orig else old_rel_orig

            def _tdir_rank(t_cf: str) -> tuple[int, int, str]:
                t_par_cf, t_lf_cf = t_cf.rsplit("/", 1) if "/" in t_cf else ("", t_cf)
                return (0 if t_par_cf == old_par_cf else 1, 0 if t_lf_cf == old_leaf_cf else 1, t_cf)

            chosen_plan: Optional[dict[str, Any]] = None
            for t_cf in sorted(cand_tdirs, key=_tdir_rank):
                if not t_cf or t_cf == old_rel_cf:
                    continue
                if t_cf in planned_dst_dirs:
                    continue
                empty_t_cid: Optional[str] = None
                with self._meta_lock:
                    ex_t_cid = self._dst_dirs_existing.get(t_cf)
                    if ex_t_cid:
                        if t_cf in dst_has_subdir or bool(self._dst_files_index.get(t_cf)):
                            continue
                        empty_t_cid = str(ex_t_cid)
                t_items = [x for x in (pending_by_tdir.get(t_cf) or []) if int(x["id"]) not in claimed_pending_ids]
                if not t_items:
                    continue
                # 尝试将 old_files 全部 1-to-1 按 SHA-1 匹配到 t_items（优先同名）
                used_t_ids: set[int] = set()
                pairs_m: list[tuple[dict[str, Any], dict[str, Any]]] = []
                by_sha_t: dict[str, list[dict[str, Any]]] = {}
                for ti in t_items:
                    by_sha_t.setdefault(str(ti.get("sha1") or "").strip().upper(), []).append(ti)
                ok_all = True
                for sf in old_files:
                    s_sh = str(sf.get("sha1") or "").strip().upper()
                    s_nm = str(sf.get("name") or "")
                    cands_ti = [ti for ti in (by_sha_t.get(s_sh) or []) if int(ti["id"]) not in used_t_ids]
                    if not cands_ti:
                        ok_all = False
                        break
                    cands_ti.sort(key=lambda ti: 0 if str(ti.get("name") or "") == s_nm else 1)
                    pick = cands_ti[0]
                    used_t_ids.add(int(pick["id"]))
                    pairs_m.append((pick, sf))
                if not ok_all or not pairs_m:
                    continue

                t_rel_full = tdir_orig.get(t_cf, t_cf)
                t_par_rel, t_leaf = t_rel_full.rsplit("/", 1) if "/" in t_rel_full else ("", t_rel_full)
                t_par_cf = t_par_rel.casefold()
                t_leaf_cf = t_leaf.casefold()
                existing_ch = dst_children_cf.get(t_par_cf, set())
                if empty_t_cid and t_leaf_cf in existing_ch:
                    existing_ch = existing_ch - {t_leaf_cf}
                planned_ch = planned_children_cf.setdefault(t_par_cf, set())

                if old_par_cf == t_par_cf:
                    if t_leaf_cf in existing_ch or t_leaf_cf in planned_ch:
                        continue
                    planned_ch.add(t_leaf_cf)
                    chosen_plan = {
                        "kind": "rename",
                        "old_cid": old_cid,
                        "old_rel_cf": old_rel_cf,
                        "old_par_cf": old_par_cf,
                        "old_leaf": old_leaf_orig,
                        "old_leaf_cf": old_leaf_cf,
                        "t_rel": t_rel_full,
                        "t_rel_cf": t_cf,
                        "t_par_rel": t_par_rel,
                        "t_par_cf": t_par_cf,
                        "t_leaf": t_leaf,
                        "t_leaf_cf": t_leaf_cf,
                        "empty_t_cid": empty_t_cid or "",
                        "pairs": pairs_m,
                    }
                    break
                else:
                    if old_leaf_cf in existing_ch or old_leaf_cf in planned_ch:
                        continue
                    if old_leaf_cf != t_leaf_cf and (t_leaf_cf in existing_ch or t_leaf_cf in planned_ch):
                        continue
                    planned_ch.add(old_leaf_cf)
                    planned_ch.add(t_leaf_cf)
                    chosen_plan = {
                        "kind": "move",
                        "old_cid": old_cid,
                        "old_rel_cf": old_rel_cf,
                        "old_par_cf": old_par_cf,
                        "old_leaf": old_leaf_orig,
                        "old_leaf_cf": old_leaf_cf,
                        "t_rel": t_rel_full,
                        "t_rel_cf": t_cf,
                        "t_par_rel": t_par_rel,
                        "t_par_cf": t_par_cf,
                        "t_leaf": t_leaf,
                        "t_leaf_cf": t_leaf_cf,
                        "empty_t_cid": empty_t_cid or "",
                        "pairs": pairs_m,
                    }
                    break

            if chosen_plan is not None:
                planned_dst_dirs.add(chosen_plan["t_rel_cf"])
                for ti, sf in chosen_plan["pairs"]:
                    claimed_pending_ids.add(int(ti["id"]))
                    claimed_surplus_fids.add(str(sf["id"]))
                if chosen_plan["kind"] == "rename":
                    same_parent_dir_renames.append(chosen_plan)
                else:
                    dir_move_groups.setdefault(chosen_plan["t_par_rel"], []).append(chosen_plan)

        post_file_renames: list[tuple[dict[str, Any], str, dict[str, Any], str, str]] = []

        def _apply_dir_relocated(plan: dict[str, Any], new_rel: str, new_rel_cf: str, reason_lbl: str) -> None:
            old_rel_cf = plan["old_rel_cf"]
            old_cid = plan["old_cid"]
            with self._meta_lock:
                self._dst_dirs_existing.pop(old_rel_cf, None)
                self._dst_dirs_orig.pop(old_rel_cf, None)
                self._dst_dir_cache.pop(old_rel_cf, None)
                old_fmap = self._dst_files_index.pop(old_rel_cf, {})
                self._dst_dirs_existing[new_rel_cf] = old_cid
                self._dst_dirs_orig[new_rel_cf] = new_rel
                self._dst_dir_cache[new_rel_cf] = old_cid
                dst_children_cf.setdefault(plan["old_par_cf"], set()).discard(plan["old_leaf_cf"])
                n_par_cf, n_lf_cf = new_rel_cf.rsplit("/", 1) if "/" in new_rel_cf else ("", new_rel_cf)
                dst_children_cf.setdefault(n_par_cf, set()).add(n_lf_cf)
                if old_fmap:
                    self._dst_files_index.setdefault(new_rel_cf, {}).update(old_fmap)
            if new_rel_cf == plan["t_rel_cf"]:
                done_rows: list[tuple[dict[str, Any], dict[str, Any], str, str]] = []
                for ti, sf in plan["pairs"]:
                    if str(sf.get("name") or "") == str(ti.get("name") or ""):
                        done_rows.append((ti, sf, old_cid, reason_lbl))
                    else:
                        post_file_renames.append((ti, new_rel_cf, sf, new_rel_cf, old_cid))
                if done_rows:
                    _commit_reused_rows(done_rows)

        # 0) 批量清理挡路的空目标影片目录（0 文件 0 子目录），释放目标位置让 Pass 1a/1b 整目录直接搬移/改名
        empty_blockers: dict[str, tuple[str, str, str]] = {}
        for p in same_parent_dir_renames:
            ec = str(p.get("empty_t_cid") or "")
            if ec:
                empty_blockers[p["t_rel_cf"]] = (ec, p["t_par_cf"], p["t_leaf_cf"])
        for _par, plist in dir_move_groups.items():
            for p in plist:
                ec = str(p.get("empty_t_cid") or "")
                if ec:
                    empty_blockers[p["t_rel_cf"]] = (ec, p["t_par_cf"], p["t_leaf_cf"])

        if empty_blockers and not self._stop_event.is_set() and self._read_control() not in ("pause", "cancel"):
            self._set_current(f"批量清理 {len(empty_blockers)} 个占位空目录…")
            del_ids = [v[0] for v in empty_blockers.values()]
            deleted_cids: set[str] = set()
            for i_e in range(0, len(del_ids), 200):
                if self._stop_event.is_set() or self._read_control() in ("pause", "cancel"):
                    break
                ch_e = del_ids[i_e : i_e + 200]
                try:
                    dr = self._api115.batch_delete(ch_e, chunk_size=200)
                    deleted_cids.update(str(x) for x in (dr.get("deleted_fids") or ch_e))
                except Exception as exc_e:
                    pr_e = getattr(exc_e, "partial_result", None)
                    if isinstance(pr_e, Mapping):
                        deleted_cids.update(str(x) for x in (pr_e.get("deleted_fids") or []))
                    self._log(f"[hub115-backup] 批量清理占位空目录部分失败: {exc_e}")
            with self._meta_lock:
                for tcf_e, (ec_e, tpcf_e, tlcf_e) in empty_blockers.items():
                    if ec_e in deleted_cids:
                        self._dst_dirs_existing.pop(tcf_e, None)
                        self._dst_dirs_orig.pop(tcf_e, None)
                        self._dst_dir_cache.pop(tcf_e, None)
                        dst_children_cf.setdefault(tpcf_e, set()).discard(tlcf_e)
            if len(deleted_cids) < len(empty_blockers):
                kept_ren = []
                for p in same_parent_dir_renames:
                    ec = str(p.get("empty_t_cid") or "")
                    if ec and ec not in deleted_cids:
                        for ti, sf in p["pairs"]:
                            claimed_pending_ids.discard(int(ti["id"]))
                            claimed_surplus_fids.discard(str(sf["id"]))
                    else:
                        kept_ren.append(p)
                same_parent_dir_renames = kept_ren
                new_mg: dict[str, list[dict[str, Any]]] = {}
                for par_k, plist in dir_move_groups.items():
                    kept_p = []
                    for p in plist:
                        ec = str(p.get("empty_t_cid") or "")
                        if ec and ec not in deleted_cids:
                            for ti, sf in p["pairs"]:
                                claimed_pending_ids.discard(int(ti["id"]))
                                claimed_surplus_fids.discard(str(sf["id"]))
                        else:
                            kept_p.append(p)
                    if kept_p:
                        new_mg[par_k] = kept_p
                dir_move_groups = new_mg
            self._log(f"[hub115-backup] 已批量清理 {len(deleted_cids)}/{len(empty_blockers)} 个占位空目录，转入整目录复用")

        total_dir_ren = len(same_parent_dir_renames)
        total_dir_mov = sum(len(v) for v in dir_move_groups.values())
        self._log(
            f"[hub115-backup] 复用计划：同桶整目录改名 {total_dir_ren} 个 | "
            f"跨桶整目录移动 {total_dir_mov} 个（仅 {len(dir_move_groups)} 个目标父桶）"
        )

        # 1a) 同父桶整目录批量改名（1,000/批，秒级完成）
        if same_parent_dir_renames and not self._stop_event.is_set() and self._read_control() not in ("pause", "cancel"):
            self._set_current(f"批量改名影片目录 (0/{total_dir_ren})…")
            ren_pairs = [(p["old_cid"], p["t_leaf"]) for p in same_parent_dir_renames]
            old_map = {p["old_cid"]: p["old_leaf"] for p in same_parent_dir_renames}
            ren_ok = self._safe_batch_rename_115(ren_pairs, old_map)
            for p in same_parent_dir_renames:
                if p["old_cid"] in ren_ok:
                    self._sync_stats["renamed"] += 1
                    _apply_dir_relocated(p, p["t_rel"], p["t_rel_cf"], "镜像同步：115 整目录改名复用（0 秒传）")
                    if emit_master_fs:
                        with self._meta_lock:
                            ppid = str(self._dst_dir_cache.get(p["t_par_cf"]) or "")
                        fs_rename_items.append({"is_dir": True, "fid": p["old_cid"], "pid": ppid, "name": p["old_leaf"], "new_name": p["t_leaf"]})
                else:
                    # 改名未成功则释放占位，让后续阶段兜底
                    for ti, sf in p["pairs"]:
                        claimed_pending_ids.discard(int(ti["id"]))
                        claimed_surplus_fids.discard(str(sf["id"]))

        # 1b) 跨父桶整目录分组移动（按目标父桶合并，Cookie fs_move chunk=50 逐批校验 + 实时上报进度）
        done_mov_dirs = 0
        for t_par_rel, plans in sorted(dir_move_groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            if self._stop_event.is_set() or self._read_control() in ("pause", "cancel"):
                break
            try:
                dst_par_cid = self._ensure_dest_dir(t_par_rel)
            except Exception as exc:
                self._log(f"[hub115-backup] 创建目标父桶跳过 ({t_par_rel}): {exc}")
                for p in plans:
                    for ti, sf in p["pairs"]:
                        claimed_pending_ids.discard(int(ti["id"]))
                        claimed_surplus_fids.discard(str(sf["id"]))
                continue

            cur_cnt: Optional[int] = None
            for idx_m in range(0, len(plans), 50):
                if self._stop_event.is_set() or self._read_control() in ("pause", "cancel"):
                    break
                batch = plans[idx_m : idx_m + 50]
                self._set_current(f"批量搬移目录复用 ({done_mov_dirs}/{total_dir_mov}) → {t_par_rel}…")
                cids_b = [p["old_cid"] for p in batch]
                moved_ids, cur_cnt = self._fs_move_chunk_verified_115(cids_b, dst_par_cid, t_par_rel, cur_cnt)
                moved_set = set(moved_ids)

                # 若移入后目录名仍需调整，紧接着一次批量改名完成
                need_ren = [p for p in batch if p["old_cid"] in moved_set and p["old_leaf"] != p["t_leaf"]]
                ren_after_ok: set[str] = set()
                if need_ren:
                    ren_after_ok = self._safe_batch_rename_115(
                        [(p["old_cid"], p["t_leaf"]) for p in need_ren],
                        {p["old_cid"]: p["old_leaf"] for p in need_ren},
                    )
                for p in batch:
                    if p["old_cid"] in moved_set:
                        self._sync_stats["moved"] += 1
                        done_mov_dirs += 1
                        if emit_master_fs:
                            with self._meta_lock:
                                old_ppid = str(self._dst_dir_cache.get(p["old_par_cf"]) or "")
                            fs_move_items.append({"is_dir": True, "fid": p["old_cid"], "pid": old_ppid, "new_pid": dst_par_cid, "name": p["old_leaf"]})
                        if p["old_leaf"] == p["t_leaf"] or p["old_cid"] in ren_after_ok:
                            if p["old_cid"] in ren_after_ok:
                                self._sync_stats["renamed"] += 1
                                if emit_master_fs:
                                    fs_rename_items.append({"is_dir": True, "fid": p["old_cid"], "pid": dst_par_cid, "name": p["old_leaf"], "new_name": p["t_leaf"]})
                            _apply_dir_relocated(p, p["t_rel"], p["t_rel_cf"], "镜像同步：115 整目录批量移动复用（0 秒传）")
                        else:
                            # 移动已生效但改名失败：如实更新当前路径，释放 pending 供兜底
                            moved_rel = f"{t_par_rel}/{p['old_leaf']}" if t_par_rel else p["old_leaf"]
                            _apply_dir_relocated(p, moved_rel, moved_rel.casefold(), "镜像同步：115 整目录批量移动复用（0 秒传）")
                            for ti, sf in p["pairs"]:
                                claimed_pending_ids.discard(int(ti["id"]))
                                claimed_surplus_fids.discard(str(sf["id"]))
                    else:
                        for ti, sf in p["pairs"]:
                            claimed_pending_ids.discard(int(ti["id"]))
                            claimed_surplus_fids.discard(str(sf["id"]))
                self._set_current(f"批量搬移目录复用 ({done_mov_dirs}/{total_dir_mov}) → {t_par_rel}…")

        # ---------------- Pass 2：同目录纯文件批量改名（含 Pass 1 带出的目录内文件名差异） ----------------
        surplus_by_sha1: dict[str, deque[tuple[str, dict[str, Any]]]] = {}
        with self._meta_lock:
            for rdir_cf, fmap in self._dst_files_index.items():
                if not self._in_prune_scope(rdir_cf, prune_scopes):
                    continue
                for nm_cf, ent in fmap.items():
                    if (rdir_cf, nm_cf) in self._src_expected_keys or self._filter.excludes(rdir_cf, str(ent.get("name") or nm_cf), ent.get("size"), ent.get("mtime")):
                        continue
                    fid_e = str(ent.get("id") or "")
                    if not fid_e or fid_e in claimed_surplus_fids:
                        continue
                    sh = str(ent.get("sha1") or "").strip().upper()
                    if len(sh) == 40:
                        surplus_by_sha1.setdefault(sh, deque()).append((rdir_cf, ent))

        planned_names: dict[str, set[str]] = {}
        # 优先收集同目录纯改名
        for it in rem_pending:
            iid = int(it["id"])
            if iid in claimed_pending_ids:
                continue
            sha_u = str(it.get("sha1") or "").strip().upper()
            dq = surplus_by_sha1.get(sha_u)
            if not dq:
                continue
            t_rel_cf = str(it.get("rel_dir") or "").strip("/").casefold()
            t_nm_cf = str(it.get("name") or "").casefold()
            with self._meta_lock:
                dst_idx_map = self._dst_files_index.get(t_rel_cf) or {}
                dst_cid_ex = self._dst_dir_cache.get(t_rel_cf)
            if not dst_cid_ex or t_nm_cf in dst_idx_map:
                continue
            same_hit: Optional[tuple[str, dict[str, Any]]] = None
            for cand in dq:
                if cand[0] == t_rel_cf:
                    same_hit = cand
                    break
            if same_hit is None:
                continue
            dst_pl = planned_names.setdefault(dst_cid_ex, set())
            if t_nm_cf in dst_pl:
                continue
            dq.remove(same_hit)
            dst_pl.add(t_nm_cf)
            claimed_pending_ids.add(iid)
            claimed_surplus_fids.add(str(same_hit[1]["id"]))
            post_file_renames.append((it, t_rel_cf, same_hit[1], t_rel_cf, dst_cid_ex))

        if post_file_renames and not self._stop_event.is_set() and self._read_control() not in ("pause", "cancel"):
            self._set_current(f"批量改名文件复用 (0/{len(post_file_renames)})…")
            ren_ok_f = self._safe_batch_rename_115(
                [(str(e[2]["id"]), str(e[0]["name"])) for e in post_file_renames],
                {str(e[2]["id"]): str(e[2]["name"]) for e in post_file_renames},
            )
            ren_rows_done: list[tuple[dict[str, Any], dict[str, Any], str, str]] = []
            for it, cur_rel_cf, src_f, t_rel_cf, dst_cid in post_file_renames:
                sfid = str(src_f["id"])
                if sfid not in ren_ok_f:
                    continue
                self._sync_stats["renamed"] += 1
                old_nm = str(src_f.get("name") or "")
                t_nm = str(it.get("name") or "")
                new_ent = {**src_f, "name": t_nm}
                with self._meta_lock:
                    cur_map = self._dst_files_index.get(cur_rel_cf)
                    if cur_map:
                        cur_map.pop(old_nm.casefold(), None)
                    self._dst_files_index.setdefault(t_rel_cf, {})[t_nm.casefold()] = new_ent
                if emit_master_fs:
                    fs_rename_items.append(
                        {
                            "is_dir": False,
                            "fid": sfid,
                            "pid": dst_cid,
                            "name": old_nm,
                            "new_name": t_nm,
                            "sha1": str(src_f.get("sha1") or ""),
                            "size": int(src_f.get("size") or 0),
                            "pickcode": str(src_f.get("pickcode") or ""),
                        }
                    )
                ren_rows_done.append((it, new_ent, dst_cid, "镜像同步：115 批量改名复用（0 秒传）"))
            _commit_reused_rows(ren_rows_done)

        # ---------------- Pass 3：仅对“目标目录已存在”或“同目标目录 >=2 项”的散文件做文件级批量移动 ----------------
        file_move_plan: dict[str, list[tuple[dict[str, Any], str, dict[str, Any], str]]] = {}
        for it in rem_pending:
            iid = int(it["id"])
            if iid in claimed_pending_ids:
                continue
            sha_u = str(it.get("sha1") or "").strip().upper()
            dq = surplus_by_sha1.get(sha_u)
            if not dq:
                continue
            t_rel = str(it.get("rel_dir") or "").strip("/")
            t_rel_cf = t_rel.casefold()
            t_nm_cf = str(it.get("name") or "").casefold()
            with self._meta_lock:
                dst_idx_map = self._dst_files_index.get(t_rel_cf) or {}
            if t_nm_cf in dst_idx_map:
                continue
            old_rel_cf, src_f = dq[0]
            if old_rel_cf == t_rel_cf:
                continue
            old_nm_cf = str(src_f.get("name") or "").casefold()
            if old_nm_cf in dst_idx_map or t_nm_cf in dst_idx_map:
                continue
            dq.popleft()
            file_move_plan.setdefault(t_rel, []).append((it, old_rel_cf, src_f, t_rel_cf))

        is_p115_to_p115 = (self._src_ep.get("kind") == "115" and self._dst_ep.get("kind") == "115")
        eligible_file_moves: list[tuple[str, list[tuple[dict[str, Any], str, dict[str, Any], str]]]] = []
        skipped_single_missing = 0
        for t_rel, entries in file_move_plan.items():
            with self._meta_lock:
                exists_dir = t_rel.casefold() in self._dst_dir_cache
            if is_p115_to_p115 and len(entries) < 20 and self._transfer_mode in ("rapid_only", "rapid_then_upload"):
                skipped_single_missing += len(entries)
            elif exists_dir or len(entries) >= 2:
                eligible_file_moves.append((t_rel, entries))
            else:
                skipped_single_missing += len(entries)

        if skipped_single_missing:
            self._log(
                f"[hub115-backup] 已跳过 {skipped_single_missing} 个低效单/小目录散文件跨目录搬移，"
                "交由阶段 3 走 4.0 秒传（并发更高效）+ 阶段 4 批量清理旧目录"
            )

        if eligible_file_moves and not self._stop_event.is_set() and self._read_control() not in ("pause", "cancel"):
            fm_ren_queue: list[tuple[dict[str, Any], str, dict[str, Any], str, str]] = []
            for idx_g, (t_rel, entries) in enumerate(eligible_file_moves, 1):
                if self._stop_event.is_set() or self._read_control() in ("pause", "cancel"):
                    break
                if idx_g == 1 or idx_g % 10 == 0 or idx_g == len(eligible_file_moves):
                    self._set_current(f"散文件批量搬移复用 ({idx_g}/{len(eligible_file_moves)})…")
                try:
                    dst_cid_g = self._ensure_dest_dir(t_rel)
                except Exception:
                    continue
                fids_g = [str(e[2]["id"]) for e in entries]
                moved_ids_g, _ = self._fs_move_chunk_verified_115(fids_g, dst_cid_g, t_rel, None)
                moved_set_g = set(moved_ids_g)
                done_g: list[tuple[dict[str, Any], dict[str, Any], str, str]] = []
                for it, old_rel_cf, src_f, t_rel_cf in entries:
                    sfid = str(src_f["id"])
                    if sfid not in moved_set_g:
                        continue
                    self._sync_stats["moved"] += 1
                    old_nm = str(src_f.get("name") or "")
                    old_nm_cf = old_nm.casefold()
                    t_nm = str(it.get("name") or "")
                    with self._meta_lock:
                        old_pid = str(self._dst_dir_cache.get(old_rel_cf) or "")
                        old_map = self._dst_files_index.get(old_rel_cf)
                        if old_map:
                            old_map.pop(old_nm_cf, None)
                        self._dst_files_index.setdefault(t_rel_cf, {})[old_nm_cf] = src_f
                    if emit_master_fs:
                        fs_move_items.append(
                            {
                                "is_dir": False,
                                "fid": sfid,
                                "pid": old_pid,
                                "new_pid": dst_cid_g,
                                "name": old_nm,
                                "sha1": str(src_f.get("sha1") or ""),
                                "size": int(src_f.get("size") or 0),
                                "pickcode": str(src_f.get("pickcode") or ""),
                            }
                        )
                    if old_nm != t_nm:
                        fm_ren_queue.append((it, t_rel_cf, src_f, t_rel_cf, dst_cid_g))
                    else:
                        done_g.append((it, src_f, dst_cid_g, "镜像同步：115 批量移动复用（0 秒传）"))
                _commit_reused_rows(done_g)
            if fm_ren_queue and not self._stop_event.is_set() and self._read_control() not in ("pause", "cancel"):
                ren_ok_fm = self._safe_batch_rename_115(
                    [(str(e[2]["id"]), str(e[0]["name"])) for e in fm_ren_queue],
                    {str(e[2]["id"]): str(e[2]["name"]) for e in fm_ren_queue},
                )
                done_fr: list[tuple[dict[str, Any], dict[str, Any], str, str]] = []
                for it, cur_rel_cf, src_f, t_rel_cf, dst_cid in fm_ren_queue:
                    sfid = str(src_f["id"])
                    if sfid not in ren_ok_fm:
                        continue
                    self._sync_stats["renamed"] += 1
                    old_nm = str(src_f.get("name") or "")
                    t_nm = str(it.get("name") or "")
                    new_ent = {**src_f, "name": t_nm}
                    with self._meta_lock:
                        cur_map = self._dst_files_index.get(cur_rel_cf)
                        if cur_map:
                            cur_map.pop(old_nm.casefold(), None)
                        self._dst_files_index.setdefault(t_rel_cf, {})[t_nm.casefold()] = new_ent
                    if emit_master_fs:
                        fs_rename_items.append(
                            {
                                "is_dir": False,
                                "fid": sfid,
                                "pid": dst_cid,
                                "name": old_nm,
                                "new_name": t_nm,
                                "sha1": str(src_f.get("sha1") or ""),
                                "size": int(src_f.get("size") or 0),
                                "pickcode": str(src_f.get("pickcode") or ""),
                            }
                        )
                    done_fr.append((it, new_ent, dst_cid, "镜像同步：115 批量移动/改名复用（0 秒传）"))
                _commit_reused_rows(done_fr)

        if emit_master_fs and (fs_move_items or fs_rename_items):
            with self._db_lock:
                if fs_move_items:
                    fs_ops_add(
                        conn,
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
                if fs_rename_items:
                    fs_ops_add(
                        conn,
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

        if reused_total:
            self._log(
                f"[hub115-backup] 批量复用完成：原位移动 {self._sync_stats['moved']} 项 / 改名 {self._sync_stats['renamed']} 项（共复用 {reused_total} 项，0 秒传）"
            )
        return reused_total

    def _mark_dup_dir_chain(self, rel_dir_cf: str) -> None:
        cur = str(rel_dir_cf or "").strip("/")
        while cur:
            self._dst_dup_dirs.add(cur)
            cur = cur.rsplit("/", 1)[0] if "/" in cur else ""

    def _collect_prune_scopes(self) -> Optional[set[str]]:
        """计算镜像清理与复用的相对目录边界：contents/flatten 返回 None（全目标根）；keep_root 严格限于外层目录内。"""
        if self._dir_mode != "keep_root":
            return None
        if self._keep_root_scope:
            return {self._keep_root_scope}
        scopes: set[str] = set()
        sk = str(self._src_ep.get("kind") or "")
        if sk == "local":
            nm = os.path.basename(str(self._src_ep.get("path") or "").rstrip("/\\"))
            if nm:
                scopes.add(nm.casefold())
        elif _is_mount_ep(self._src_ep):
            rr = str(self._src_ep.get("id") or "").strip("/")
            nm = rr.rsplit("/", 1)[-1] if rr else str(self._src_ep.get("mount_name") or "")
            if nm:
                scopes.add(nm.casefold())
        elif sk in ("115", "gdrive"):
            rid = str(self._src_ep.get("id") or "")
            if rid not in ("", "0", "root"):
                nm = str(self._src_ep.get("path") or "").strip("/").rsplit("/", 1)[-1]
                if nm:
                    scopes.add(nm.casefold())
        if not scopes:
            for d_cf in self._src_expected_dirs:
                top = d_cf.split("/", 1)[0]
                if top:
                    scopes.add(top)
        return scopes

    @staticmethod
    def _in_prune_scope(rel_cf: str, scopes: Optional[set[str]]) -> bool:
        if scopes is None:
            return True
        if not scopes or not rel_cf:
            return False
        return any(rel_cf == sc or rel_cf.startswith(sc + "/") for sc in scopes)

    def _prune_mirror_extras(self) -> None:
        if self._sync_mode != "sync" or self._conn is None:
            return
        if self._scan_incomplete:
            self._sync_stats["prune_held"] = f"安全保护：{self._scan_incomplete}，已暂缓镜像清理防误删"
            self._log(f"[hub115-backup] {self._sync_stats['prune_held']}")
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
        # keep_root 模式下严格将清理边界限定在外层目录内，绝不触碰目标根下其他无关目录/文件（Issue #15）
        scopes = self._collect_prune_scopes()
        if scopes is not None and not scopes:
            return
        # 比例熔断：目标端文件 >= 10 且待删文件比例 > 50% 时暂缓清理（防止源扫描异常清空目标）
        # 过滤器排除、stat 读取失败或范围外的目标文件不归本规则管辖；凡保留文件及存在同名冲突的目录均不得整删（Issue #16）
        excluded: set[tuple[str, str]] = set()
        kept_dirs: set[str] = set(self._src_expected_dirs) | set(self._dst_dup_dirs)
        in_scope_total = 0
        in_scope_excluded_cnt = 0
        cand_del_cnt = 0

        for rdir_cf, fmap in self._dst_files_index.items():
            in_sc = self._in_prune_scope(rdir_cf, scopes)
            for nm_cf, ent in fmap.items():
                if not in_sc:
                    parts = rdir_cf.split("/") if rdir_cf else []
                    kept_dirs.update("/".join(parts[: i + 1]) for i in range(len(parts)))
                    continue
                in_scope_total += 1
                is_prot = bool(ent.get("stat_failed")) or self._filter.excludes(
                    rdir_cf, str(ent.get("name") or nm_cf), ent.get("size"), ent.get("mtime")
                )
                if is_prot:
                    excluded.add((rdir_cf, nm_cf))
                    in_scope_excluded_cnt += 1
                elif (rdir_cf, nm_cf) not in self._src_expected_keys:
                    cand_del_cnt += 1
                    continue
                parts = rdir_cf.split("/") if rdir_cf else []
                kept_dirs.update("/".join(parts[: i + 1]) for i in range(len(parts)))

        # 115 同目录同名文件被主索引覆盖的额外条目：纳入真实文件总数与熔断统计，防少算触发绕过（Issue #16a）
        for rdir_cf, nm_cf, ent in self._dst_extra_files:
            if not self._in_prune_scope(rdir_cf, scopes):
                continue
            in_scope_total += 1
            if bool(ent.get("stat_failed")) or self._filter.excludes(
                rdir_cf, str(ent.get("name") or nm_cf), ent.get("size"), ent.get("mtime")
            ):
                in_scope_excluded_cnt += 1
                parts = rdir_cf.split("/") if rdir_cf else []
                kept_dirs.update("/".join(parts[: i + 1]) for i in range(len(parts)))
            elif (rdir_cf, nm_cf) not in self._src_expected_keys:
                cand_del_cnt += 1

        retained = self._src_expected_keys | excluded
        retained |= {(d, n) for d, fm in self._dst_files_index.items() for n, e in fm.items() if e.get("keep")}  # 仍计入熔断
        managed = max(0, in_scope_total - in_scope_excluded_cnt)  # 比例按本规则管辖的文件算，范围外文件不得稀释熔断
        if in_scope_total >= 10 and cand_del_cnt * 2 > managed:
            self._sync_stats["prune_held"] = f"安全熔断：待清理目标文件 {cand_del_cnt}/{managed} 超过 50%，已暂缓清理（请人工核对源目录）"
            self._log(f"[hub115-backup] {self._sync_stats['prune_held']}")
            return

        dk = self._dst_ep["kind"]
        pruned_f = 0
        pruned_d = 0
        # 1) 删除多余文件
        del_entries_115: list[tuple[str, str]] = []
        failed_del_dirs: set[str] = set()
        for rdir_cf, fmap in self._dst_files_index.items():
            if not self._in_prune_scope(rdir_cf, scopes):
                continue
            for nm_cf, ent in fmap.items():
                if (rdir_cf, nm_cf) in retained:
                    continue
                if _is_mount_ep(self._dst_ep) and self._mount_dst is not None:
                    try:
                        self._mount_dst.delete(str(ent["id"]))
                        pruned_f += 1
                    except Exception:
                        failed_del_dirs.add(rdir_cf)
                elif dk == "local":
                    try:
                        _assert_within_local_root(self._get_local_dst_root_real(), str(ent["id"]), allow_root=False)
                        os.remove(str(ent["id"]))
                        pruned_f += 1
                    except (OSError, ValueError):
                        failed_del_dirs.add(rdir_cf)
                elif dk == "gdrive" and self._gd_writer is not None:
                    try:
                        self._gd_writer.trash_file(str(ent["id"]))
                        pruned_f += 1
                    except Exception:
                        failed_del_dirs.add(rdir_cf)
                elif dk == "115" and ent.get("id"):
                    del_entries_115.append((rdir_cf, str(ent["id"])))

        if del_entries_115 and self._api115 is not None:
            for i in range(0, len(del_entries_115), 200):
                chunk = del_entries_115[i : i + 200]
                ids_c = [x[1] for x in chunk]
                try:
                    self._api115.batch_delete(ids_c, chunk_size=200)
                    pruned_f += len(ids_c)
                except Exception as exc_df:
                    self._log(f"[hub115-backup] 批量删除多余文件失败（暂缓其父目录清理）: {exc_df}")
                    for r_f, _id_f in chunk:
                        failed_del_dirs.add(r_f)

        # 2) 清理多余空目录（严格限于 prune_scopes 内；115 仅收集最顶层多余空子树）
        if self._clean_empty:
            if dk == "115":
                extra_map = {
                    k: v for k, v in self._dst_dirs_existing.items()
                    if k not in kept_dirs and self._in_prune_scope(k, scopes)
                }
                top_keys = [
                    k for k in extra_map
                    if (k.rsplit("/", 1)[0] if "/" in k else "") not in extra_map
                    and not any(fd == k or fd.startswith(k + "/") for fd in failed_del_dirs)
                ]
                top_dir_ids = [str(extra_map[k]) for k in top_keys if extra_map[k]]
                if top_dir_ids and self._api115 is not None:
                    for i in range(0, len(top_dir_ids), 200):
                        chunk_d = top_dir_ids[i : i + 200]
                        try:
                            self._api115.batch_delete(chunk_d, chunk_size=200)
                            pruned_d += len(chunk_d)
                        except Exception as exc_dd:
                            self._log(f"[hub115-backup] 批量删除多余顶层空目录失败: {exc_dd}")
            else:
                extra_dirs = sorted(
                    [
                        (k, v) for k, v in self._dst_dirs_existing.items()
                        if k not in kept_dirs and self._in_prune_scope(k, scopes)
                    ],
                    key=lambda kv: (-kv[0].count("/"), kv[0]),
                )
                for _k, did in extra_dirs:
                    if _is_mount_ep(self._dst_ep) and self._mount_dst is not None:
                        try:
                            self._mount_dst.rmdir(str(did))  # delete() 为递归删除，会连带删掉列举不到的文件
                            pruned_d += 1
                        except Exception:
                            pass
                    elif dk == "local":
                        try:
                            _assert_within_local_root(self._get_local_dst_root_real(), str(did), allow_root=False)
                            os.rmdir(str(did))
                            pruned_d += 1
                        except (OSError, ValueError):
                            pass
                    elif dk == "gdrive" and self._gd_writer is not None:
                        try:
                            self._gd_writer.trash_file(str(did))
                            pruned_d += 1
                        except Exception:
                            pass

        self._sync_stats["pruned_files"] = pruned_f
        self._sync_stats["pruned_dirs"] = pruned_d
        if pruned_f or pruned_d:
            self._log(f"[hub115-backup] 镜像清理完成：已清理 {pruned_f} 文件 / {pruned_d} 空目录")

    # ============================================================ 6. 主入口生命周期

    def _make_115_client(self, account_id: int) -> tuple[P115ApiClient, Any, str]:
        aid = int(account_id or 0)
        if aid <= 0:
            uid = resolve_master_uid(self._cfg)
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
            return api, gate, uid
        reg = P115ExtraAccountRegistry(lambda: self._cfg)
        rt = reg.get_account_runtime(aid)
        if not rt.enabled:
            raise RuntimeError(f"115 账号「{rt.name}」已停用")
        api, gate = create_client(
            cookie_path=rt.cookie_path,
            auth_cookie_path=rt.auth_cookie_path,
            open_token_path=rt.open_token_path,
            cookie_only=False,
            rate=max(0.5, min(3.0, float(rt.rate or 2.0))),
            max_calls=0,
            retries=2,
            timeout=20.0,
            logger=self._logger,
        )
        return api, gate, (rt.uid or f"p115_{aid}")

    def _init_clients(self) -> None:
        sk = self._src_ep["kind"]
        dk = self._dst_ep["kind"]
        src_aid = int(self._src_ep.get("account_id") or 0) if sk == "115" else -1
        dst_aid = int(self._dst_ep.get("account_id") or 0) if dk == "115" else -1
        if sk == "115":
            api_s, gate_s, uid_s = self._make_115_client(src_aid)
            self._api115_src = api_s
            self._gate115_src = gate_s
            if dk != "115":
                self._api115 = api_s
                self._gate115 = gate_s
                self._uid = uid_s
        if dk == "115":
            if sk == "115" and dst_aid == src_aid and self._api115_src is not None:
                self._api115 = self._api115_src
                self._gate115 = self._gate115_src
                self._uid = uid_s
            else:
                api_d, gate_d, uid_d = self._make_115_client(dst_aid)
                self._api115 = api_d
                self._gate115 = gate_d
                self._uid = uid_d
            assert self._api115 is not None
            self._oss = OssMultipartClient(lambda force, _a=self._api115: _a.get_upload_token(force_refresh=force))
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

        if _is_mount_ep(self._src_ep) or _is_mount_ep(self._dst_ep):
            m_reg = StorageMountRegistry(lambda: self._cfg)
            m_lbs = LocalBrowseService(lambda: self._cfg)
            self._storage_svc = StorageBrowseService(
                m_reg,
                m_lbs,
                logger=self._logger,
                known_hosts_dir=str(self._cfg.db_path.parent / "ssh_known_hosts"),
            )
            if _is_mount_ep(self._src_ep):
                self._mount_src = self._storage_svc.get_driver(int(self._src_ep["mount_id"]))
            if _is_mount_ep(self._dst_ep):
                if _is_mount_ep(self._src_ep) and int(self._src_ep["mount_id"]) == int(self._dst_ep["mount_id"]):
                    self._mount_dst = self._mount_src
                else:
                    self._mount_dst = self._storage_svc.get_driver(int(self._dst_ep["mount_id"]))
                if self._mount_dst is not None and self._mount_dst.read_only:
                    raise RuntimeError("目标挂载存储已设为只读模式，禁止写入")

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
                    "UPDATE rapid_jobs SET state='scanning', pid=?, started_at=COALESCE(started_at, ?), heartbeat_at=?, error='', "
                    "wait_reason='', cooldown_until=0 "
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
            self._selected_items = [dict(x) for x in (opts.get("selected_items") or []) if isinstance(x, Mapping)]
            self._move_delete_source = bool(opts.get("move_delete_source", False))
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

            if self._wait_out_risk_cooldown(conn):
                return 0

            self._init_clients()
            if self._quota is not None:
                with self._db_lock:
                    self._quota.gc_stale(conn)

            # 阶段 1：源扫描
            self._arm_abort()
            try:
                scan_st = self._scan_source()
            except Exception as exc:
                return self._end_during_listing(conn, exc)
            if scan_st in ("paused", "cancelled"):
                with self._db_lock, transaction(conn):
                    conn.execute(
                        "UPDATE rapid_jobs SET state=?, control='', pid=NULL, finished_at=? WHERE id=?",
                        (scan_st, int(time.time()) if scan_st == "cancelled" else None, self._job_id),
                    )
                return 0

            # 阶段 2：目标预对比快照 + 内存级树 diff 批量秒跳（0 读盘 / 0 算哈希 / 0 逐条 API）
            t_snap0 = time.monotonic()
            try:
                self._skip_backed_up(job)
                self._preload_dest_snapshot()
                self._check_stop()
            except Exception as exc:
                return self._end_during_listing(conn, exc)
            with self._db_lock, transaction(conn):
                conn.execute(
                    "UPDATE rapid_jobs SET state='running', current_name='内存树比对中…', wait_reason='', cooldown_until=0, heartbeat_at=? WHERE id=?",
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
                cand_rows = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT id, rel_dir, name, size, sha1, mime FROM rapid_job_items "
                        "WHERE job_id=? AND state='pending'",
                        (self._job_id,),
                    ).fetchall()
                ]
                skip_updates: list[tuple[str, str, str, int, int]] = []
                exact_ids_set: set[int] = set()
                resolve_ids: set[int] = set()
                now_diff = int(time.time())
                for cr in cand_rows:
                    rdir_c = str(cr["rel_dir"] or "").strip("/")
                    nm_c = str(cr["name"] or "")
                    sz_c = max(0, int(cr["size"] or 0))
                    sha_c = str(cr["sha1"] or "").strip().upper()
                    try:
                        src_mt_c = int(str(cr.get("mime") or "0"))
                    except ValueError:
                        src_mt_c = 0
                    if self._dst_needs_resolve(rdir_c, nm_c):
                        resolve_ids.add(int(cr["id"]))
                        continue
                    dmap_c = self._dst_files_index.get(rdir_c.casefold())
                    if not dmap_c:
                        continue
                    ex_c = dmap_c.get(nm_c.casefold())
                    if ex_c is None:
                        continue
                    ex_sz_c = int(ex_c.get("size") or -1)
                    ex_sha_c = str(ex_c.get("sha1") or "").upper()
                    ex_mt_c = int(ex_c.get("mtime") or 0)
                    matched_same = False
                    if ex_sz_c == sz_c and sz_c >= 0:
                        if sha_c and ex_sha_c:
                            matched_same = (sha_c == ex_sha_c)
                        elif self._conflict != "replace":
                            # 非覆盖模式下，任一方无 SHA-1 时同名同大小直接跳过
                            matched_same = True
                        elif not sha_c and self._dst_ep["kind"] == "115":
                            # 本地/挂载源尚未计算 SHA-1 时：仅当源 mtime 不晚于目标才保持快速跳过
                            if not (src_mt_c > 0 and ex_mt_c > 0 and src_mt_c > ex_mt_c):
                                matched_same = True
                        elif not ex_sha_c and _is_mount_ep(self._dst_ep):
                            matched_same = True
                    elif self._conflict == "skip":
                        matched_same = True
                    if matched_same:
                        exact_ids_set.add(int(cr["id"]))
                        why_c = "目标已存在同名同内容文件（树比对跳过）" if ex_sz_c == sz_c else "冲突策略=跳过"
                        skip_updates.append(
                            (
                                why_c,
                                str(ex_c.get("id") or ""),
                                str(ex_c.get("pickcode") or ""),
                                now_diff,
                                int(cr["id"]),
                            )
                        )
                if skip_updates:
                    conn.executemany(
                        "UPDATE rapid_job_items SET state='exists', reason=?, fid=?, pickcode=?, updated_at=? WHERE id=?",
                        skip_updates,
                    )
                conn.execute("UPDATE rapid_jobs SET current_name='', heartbeat_at=? WHERE id=?", (now_diff, self._job_id))
                rapid_job_recount(conn, self._job_id, in_tx=True)

            n_reused = self._plan_and_reuse_115_mirror(
                conn, [c for c in cand_rows if int(c["id"]) not in resolve_ids], exact_ids_set
            )
            n_dst_dirs = len(self._dst_dirs_existing)
            n_dst_files = sum(len(m) for m in self._dst_files_index.values())
            n_left = max(0, len(cand_rows) - len(skip_updates) - n_reused)
            self._log(
                f"[hub115-backup] 树预对比完成 ({time.monotonic() - t_snap0:.2f}s): "
                f"目标 {n_dst_dirs} 目录 / {n_dst_files} 文件 | "
                f"瞬间跳过 {len(skip_updates)} | 批量搬迁/改名复用 {n_reused} | 剩余待处理 {n_left}"
            )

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
                        pending_f = set(futs)
                        oss_interrupted = False
                        stop_wait_t0: Optional[float] = None
                        while pending_f:
                            _done_f, pending_f = wait(pending_f, timeout=0.5)
                            if pending_f:
                                ctrl_w = self._read_control()
                                if self._stop_event.is_set() or ctrl_w in ("pause", "cancel"):
                                    self._stop_event.set()
                                    if stop_wait_t0 is None:
                                        stop_wait_t0 = time.monotonic()
                                    waited_f = time.monotonic() - stop_wait_t0
                                    if (
                                        not oss_interrupted
                                        and self._oss is not None
                                        and ((ctrl_w == "cancel" and waited_f >= 2.5) or waited_f >= 6.0)
                                    ):
                                        oss_interrupted = True
                                        self._oss.interrupt_all()

            if not self._stop_event.is_set() and self._read_control() not in ("pause", "cancel"):
                self._prune_mirror_extras()
            if self._risk_hit() and not self._halt_risk:
                self._halt(RuntimeError("115 返回风控/限流"))

            # 阶段 4：状态收敛（支持配额延后自动排队唤醒）
            with self._db_lock:
                def_row = conn.execute(
                    "SELECT COUNT(*) AS c, MIN(CASE WHEN defer_until>0 THEN defer_until ELSE ? END) AS nxt "
                    "FROM rapid_job_items WHERE job_id=? AND state='quota_deferred'",
                    (int(time.time()) + 1800, self._job_id),
                ).fetchone()
            n_qdef = int(def_row["c"])
            cleanup_warning = ""
            if self._move_delete_source and self._selected_items and n_qdef == 0 and not self._stop_requested():
                cleanup_warning = self._cleanup_moved_sources(conn)
                if self._risk_hit() and not self._halt_risk:
                    self._halt(RuntimeError("115 返回风控/限流"))

            ctrl_end = self._read_control()
            now_end = int(time.time())
            with self._db_lock, transaction(conn):
                rapid_job_recount(conn, self._job_id, in_tx=True)
                error = "；".join(filter(None, (self._sync_stats.get("scan_incomplete"), cleanup_warning)))
                conn.execute(
                    "UPDATE rapid_jobs SET options_json=json_set(options_json, '$._sync_stats', json(?)), error=? WHERE id=?",
                    (json.dumps(self._sync_stats, ensure_ascii=False), error[:400], self._job_id),
                )
                nxt_def = int(def_row["nxt"] or (now_end + 1800)) if def_row else (now_end + 1800)

                if ctrl_end in ("cancel", "pause") or self._stop_event.is_set():
                    final_st = self._settle_stop(conn, ctrl_end)
                elif n_qdef > 0:
                    final_st = "queued"
                    conn.execute(
                        "UPDATE rapid_jobs SET state='queued', wait_reason='quota', cooldown_until=?, control='', pid=NULL WHERE id=?",
                        (max(now_end + 60, nxt_def), self._job_id),
                    )
                else:
                    final_st = "done"
                    conn.execute("UPDATE rapid_jobs SET state='done', current_name='', control='', pid=NULL, finished_at=? WHERE id=?", (now_end, self._job_id))
            self._record_rule_result(conn)

            warn = f"（{self._sync_stats['scan_incomplete']}，结果不完整）" if self._sync_stats.get("scan_incomplete") else ""
            self._log(f"[hub115-backup] 任务 #{self._job_id} 结束: state={final_st}{warn}")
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
            try:
                self._finalize_fs_ops()
            except Exception:
                pass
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
            if self._storage_svc is not None:
                try:
                    self._storage_svc.close()
                except Exception:
                    pass
            if self._gate115 is not None:
                try:
                    self._gate115.close()
                except Exception:
                    pass
            if self._gate115_src is not None and self._gate115_src is not self._gate115:
                try:
                    self._gate115_src.close()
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
            try:
                proc_guard.__exit__(None, None, None)
            except Exception:
                pass


__all__ = ["UniversalTransferEngine"]
