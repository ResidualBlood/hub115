# -*- coding: utf-8 -*-
"""
单文件 GD 持续流 -> 115 阿里云 OSS 分片流式上传管道（transfer.py）：
  - 1 条 GD 持续流读取（40 GB 文件约仅 1 次 GD API 请求，60s 停滞检测 + 断线按分片边界 Range 续读）；
  - 边读边用 memoryview 零拷贝算整文件 SHA-1 与每片 MD5，通过固定 16 MiB BufferPool 背压送给 1~2 条 OSS 上传通道；
  - 每次实际发送 PUT（含网络/STS 重试与小文件 Simple PUT）前均经 QuotaLedger.consume_part_before_put 硬熔断，绝不少算；
  - 断点续传强校验：核对会话 sha1/size 并用 GD 前缀逐片 MD5 比对 OSS ListParts ETag，防止等待配额期间源变更导致损坏拼接；
  - 完整保留 completing 会话与 ListParts 瞬态错误，取消/校验失败自动 AbortMultipartUpload，HTTP 203/回调异常统一交由对账。
"""

from __future__ import annotations

import base64
import hashlib
import json
import queue
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Optional

from api115 import (
    SIMPLE_PUT_THRESHOLD,
    OssCancelledError,
    OssError,
    OssMultipartClient,
    P115ApiClient,
    compute_part_size,
)

from ..clouds.gdrive.api import GDriveApiError, GDriveClient
from ..clouds.gdrive.auth import GDriveAuthError
from ..clouds.net.proxy import ProxyError
from ..core.db import transaction
from .budget import BufferPool, ByteRateLimiter, TransferBudget
from .quota import FileExceedsDailyLimitError, QuotaLedger
from .telemetry import TransferTelemetry

LogFn = Callable[[str], None]
_STALL_TIMEOUT_SEC = 60.0
_READ_CHUNK_BYTES = 1024 * 1024  # 1 MiB 零拷贝读取块，降低大文件流式下载 CPU/GC 开销


class _QuotaGateStop(Exception):
    """每次实际发送 PUT 前（含重试）触发 24h 配额硬熔断时抛出，在分片边界优雅暂停保留 uploadId。"""

    def __init__(self, defer_until: int):
        super().__init__("quota_deferred")
        self.defer_until = int(defer_until or 0)


@dataclass(slots=True)
class TransferOutcome:
    """单文件实体上传执行结果。"""

    status: str  # uploaded | rapid_ok | quota_deferred | gd_quota | too_large | paused | cancelled | uncertain | failed
    fid: str = ""
    pickcode: str = ""
    bytes_sent: int = 0
    defer_until: int = 0
    reason: str = ""


class StreamingUploader:
    """单文件 GD -> 115 OSS 流式分片传输器（复用于 RapidEngine 上传协调器）。"""

    def __init__(
        self,
        *,
        conn: sqlite3.Connection,
        db_lock: threading.Lock,
        api: P115ApiClient,
        oss: OssMultipartClient,
        gd: GDriveClient,
        quota: QuotaLedger,
        budget: TransferBudget,
        rate_limiter: ByteRateLimiter,
        uid: str,
        job_id: int,
        preferred_part_mb: int = 16,
        buffer_budget_mb: int = 256,
        round_context_fn: Optional[Callable[[], Any]] = None,
        stop_event: threading.Event,
        read_control_fn: Callable[[], str],
        telemetry: Optional[TransferTelemetry] = None,
        drive_name: str = "",
        dst_path: str = "",
        logger: Optional[LogFn] = None,
    ):
        self._conn = conn
        self._db_lock = db_lock
        self._api = api
        self._oss = oss
        self._gd = gd
        self._quota = quota
        self._budget = budget
        self._rate = rate_limiter
        self._uid = str(uid or "default")
        self._job_id = int(job_id)
        self._pref_part_mb = max(8, min(128, int(preferred_part_mb or 32)))
        self._buf_budget_bytes = max(64, int(buffer_budget_mb or 512)) * 1024 * 1024
        self._round_ctx = round_context_fn
        self._stop = stop_event
        self._read_ctrl = read_control_fn
        self._telemetry = telemetry
        self._drive_name = str(drive_name or "")
        self._dst_path = str(dst_path or "")
        self._logger = logger

        # 按默认分片大小建共享全局缓冲池（512 MiB / 32 MiB = 16 槽，充分支撑最高 10 文件双缓冲流水线）
        default_ps = self._pref_part_mb * 1024 * 1024
        max_slots = max(12, min(32, self._buf_budget_bytes // default_ps))
        self._default_pool = BufferPool(default_ps, max_slots)
        if self._telemetry is not None:
            self._telemetry.set_buffer_stats_fn(self._default_pool.usage)

    def _log(self, msg: str) -> None:
        if self._logger:
            self._logger(msg)

    def _check_stop(self) -> str:
        ctrl = self._read_ctrl()
        if ctrl in ("pause", "cancel"):
            return ctrl
        if self._stop.is_set():
            return "pause"
        return ""

    def _low_speed_guards(self) -> tuple[float, float, float]:
        """未开启低速手动限速时返回劣化连接自愈参数 (min_speed_bps, max_elapsed, recycle_slow_bps)。"""
        lim_bps = float(getattr(self._rate, "bps", 0.0) or 0.0)
        if 0.0 < lim_bps < 2 * 1024 * 1024:
            return 0.0, 0.0, 0.0
        return 128 * 1024.0, 240.0, 512 * 1024.0

    def _read_exact_from_gd(
        self,
        gd_id: str,
        start_offset: int,
        want_bytes: int,
        expected_total: int,
        dst_buf: bytearray,
        stream_holder: list[Any],
        *,
        on_bytes: Optional[Callable[[int], None]] = None,
    ) -> int:
        """从持续 GD 流中读取精确 want_bytes 字节到 dst_buf；遇断线或 60s 停滞自动按当前偏移 Range 续读。"""
        mv = memoryview(dst_buf)
        got = 0
        retries = 0
        while got < want_bytes:
            st = self._check_stop()
            if st:
                raise InterruptedError(st)
            stream = stream_holder[0]
            if stream is None:
                stream = self._gd.open_stream(
                    gd_id,
                    offset=start_offset + got,
                    expected_size=expected_total,
                    timeout=_STALL_TIMEOUT_SEC,
                )
                stream_holder[0] = stream
            step = min(_READ_CHUNK_BYTES, want_bytes - got)
            try:
                if hasattr(stream, "readinto"):
                    n = int(stream.readinto(mv[got : got + step]) or 0)
                else:
                    chunk = stream.read(step)
                    n = len(chunk) if chunk else 0
                    if n > 0:
                        mv[got : got + n] = chunk
            except Exception as exc:
                try:
                    stream.abort()
                except Exception:
                    pass
                stream_holder[0] = None
                retries += 1
                if retries > 5:
                    raise GDriveApiError(f"GD 下载流多次中断: {exc}", retryable=True) from exc
                time.sleep(min(10.0, 0.8 * (2 ** (retries - 1))))
                continue
            if n <= 0:
                try:
                    stream.abort()
                except Exception:
                    pass
                stream_holder[0] = None
                retries += 1
                if retries > 4:
                    raise GDriveApiError(
                        f"GD 下载流提前结束: offset={start_offset + got} / expected={expected_total}",
                        retryable=True,
                    )
                time.sleep(1.0)
                continue
            got += n
            if on_bytes is not None:
                on_bytes(n)
            self._rate.wait(n, self._stop)
        return got

    def _verify_and_hash_gd_prefix(
        self,
        gd_id: str,
        *,
        contiguous_parts: int,
        part_size: int,
        resume_parts: dict[int, tuple[str, int]],
        expected_total: int,
        sha1_h: Any,
        stream_holder: list[Any],
        on_bytes: Optional[Callable[[int], None]] = None,
    ) -> bool:
        """
        断点续传强校验（P1-2）：
        从 GD 顺序读取前 contiguous_parts 个已上传分片，同时更新整文件 SHA-1 并逐片计算 MD5 与 OSS ETag 核对。
        任一片 MD5 与 OSS ETag 不一致返回 False（说明 GD 文件在等待期间被原位替换，必须 Abort 重传）。
        """
        buf = bytearray(min(2 * 1024 * 1024, max(65536, part_size)))
        cur_off = 0
        for pno in range(1, contiguous_parts + 1):
            etag_raw, plen = resume_parts[pno]
            expect_md5 = str(etag_raw or "").strip().strip('"').lower()
            part_md5 = hashlib.md5()
            rem = plen
            while rem > 0:
                want = min(len(buf), rem)
                n = self._read_exact_from_gd(gd_id, cur_off, want, expected_total, buf, stream_holder, on_bytes=on_bytes)
                mv = memoryview(buf)[:n]
                sha1_h.update(mv)
                part_md5.update(mv)
                cur_off += n
                rem -= n
            if expect_md5 and len(expect_md5) == 32 and part_md5.hexdigest().lower() != expect_md5:
                self._log(
                    f"[hub115-upload] 续传分片 #{pno} MD5 校验不一致 (GD={part_md5.hexdigest()[:10]} vs OSS={expect_md5[:10]})，放弃旧断点"
                )
                return False
        return True

    def _load_resumable_session(self, item_id: int) -> Optional[dict[str, Any]]:
        with self._db_lock:
            row = self._conn.execute(
                "SELECT * FROM upload_sessions WHERE job_id = ? AND item_id = ? AND state IN ('active','completing') "
                "ORDER BY id DESC LIMIT 1",
                (self._job_id, int(item_id)),
            ).fetchone()
        return dict(row) if row is not None else None

    def _create_session_row(
        self,
        *,
        item_id: int,
        bucket: str,
        obj_key: str,
        upload_id: str,
        callback: dict[str, Any],
        part_size: int,
        size: int,
        sha1: str,
    ) -> int:
        now = int(time.time())
        with self._db_lock, transaction(self._conn):
            cur = self._conn.execute(
                "INSERT INTO upload_sessions("
                "uid, job_id, item_id, bucket, object, upload_id, callback_json, part_size, size, sha1, bytes_done, state, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 'active', ?, ?)",
                (
                    self._uid,
                    self._job_id,
                    int(item_id),
                    bucket,
                    obj_key,
                    upload_id,
                    json.dumps(callback, ensure_ascii=False),
                    int(part_size),
                    int(size),
                    sha1,
                    now,
                    now,
                ),
            )
            return int(cur.lastrowid)

    def _record_part_done(self, session_id: int, item_id: int, part_no: int, etag: str, size: int, md5_b64: str) -> None:
        now = int(time.time())
        with self._db_lock, transaction(self._conn):
            self._conn.execute(
                "INSERT OR REPLACE INTO upload_parts(session_id, part_no, etag, size, md5, done_at) VALUES (?, ?, ?, ?, ?, ?)",
                (int(session_id), int(part_no), str(etag), int(size), str(md5_b64), now),
            )
            self._conn.execute(
                "UPDATE upload_sessions SET bytes_done = (SELECT COALESCE(SUM(size), 0) FROM upload_parts WHERE session_id = ?), "
                "updated_at = ? WHERE id = ?",
                (int(session_id), now, int(session_id)),
            )
            self._conn.execute(
                "UPDATE rapid_job_items SET bytes_sent = bytes_sent + ?, updated_at = ? WHERE id = ?",
                (int(size), now, int(item_id)),
            )

    def _add_item_bytes_sent(self, item_id: int, nbytes: int) -> None:
        if nbytes <= 0:
            return
        now = int(time.time())
        with self._db_lock, transaction(self._conn):
            self._conn.execute(
                "UPDATE rapid_job_items SET bytes_sent = bytes_sent + ?, updated_at = ? WHERE id = ?",
                (int(nbytes), now, int(item_id)),
            )

    def _set_session_state(self, session_id: Optional[int], state: str, *, bytes_done: Optional[int] = None) -> None:
        if not session_id:
            return
        now = int(time.time())
        with self._db_lock, transaction(self._conn):
            if bytes_done is not None:
                self._conn.execute(
                    "UPDATE upload_sessions SET state = ?, bytes_done = ?, updated_at = ? WHERE id = ?",
                    (state, int(bytes_done), now, int(session_id)),
                )
            else:
                self._conn.execute(
                    "UPDATE upload_sessions SET state = ?, updated_at = ? WHERE id = ?",
                    (state, now, int(session_id)),
                )

    def transfer_item(
        self,
        *,
        item_id: int,
        gd_id: str,
        upload_name: str,
        dst_cid: str,
        size: int,
        sha1: str,
        init_res: Optional[dict[str, Any]] = None,
        display_name: str = "",
        rel_dir: str = "",
    ) -> TransferOutcome:
        """
        对单个文件执行：断点校验 -> 配额预占 -> 115 init（若已可秒传则 0 配额秒传完成）->
        流式 GD 下载 + OSS 分片上传（每次实际发送含重试均记账）-> 整文件 SHA-1 校验 -> Complete。
        """
        sz = max(0, int(size or 0))
        sha1_u = str(sha1 or "").strip().upper()
        part_size = compute_part_size(sz, self._pref_part_mb)

        # 1) 检查是否有可续传的 active / completing 会话，并强核对 sha1/size 与 OSS ListParts
        existing_sess = self._load_resumable_session(item_id)
        resume_parts: dict[int, tuple[str, int]] = {}  # part_no -> (etag, size)
        contiguous_parts = 0
        if existing_sess is not None:
            sess_sha1 = str(existing_sess.get("sha1") or "").strip().upper()
            sess_size = int(existing_sess.get("size") or 0)
            sess_cb_ok = False
            try:
                _cb_chk = json.loads(existing_sess.get("callback_json") or "{}")
                sess_cb_ok = bool(isinstance(_cb_chk, dict) and _cb_chk.get("_oss_seq_sha1"))
            except Exception:
                sess_cb_ok = False
            if sess_size != sz or (sha1_u and sess_sha1 and sess_sha1 != sha1_u) or not sess_cb_ok:
                # GD 源文件变化，或旧版未开启 sequential+x-oss-enable-sha1 的遗留会话 -> Abort 重新干净发起，杜绝 10002
                self._oss.abort(
                    str(existing_sess["bucket"]),
                    str(existing_sess["object"]),
                    str(existing_sess.get("upload_id") or ""),
                )
                self._set_session_state(int(existing_sess["id"]), "aborted")
                existing_sess = None
            elif existing_sess.get("upload_id"):
                try:
                    remote_parts = self._oss.list_parts(
                        str(existing_sess["bucket"]),
                        str(existing_sess["object"]),
                        str(existing_sess["upload_id"]),
                    )
                    for pno, etag, psz in remote_parts:
                        resume_parts[pno] = (etag, psz)
                    ps_old = int(existing_sess["part_size"])
                    while (contiguous_parts + 1) in resume_parts:
                        next_p = contiguous_parts + 1
                        expect_len = min(ps_old, sz - contiguous_parts * ps_old)
                        if resume_parts[next_p][1] != expect_len:
                            break
                        contiguous_parts += 1
                    part_size = ps_old
                except OssError as exc:
                    if exc.status_code == 404 or exc.oss_code == "NoSuchUpload":
                        was_completing = str(existing_sess.get("state") or "") == "completing"
                        self._set_session_state(int(existing_sess["id"]), "done" if was_completing else "aborted")
                        if was_completing:
                            # completing 遇 NoSuchUpload 极可能上次 Complete 已成功合并 -> 交给引擎对账确认，避免重复上传
                            return TransferOutcome(
                                status="uncertain",
                                reason="续传检测到上次 Complete 会话已结束 (NoSuchUpload)，转入 115 对账确认",
                            )
                        existing_sess = None
                    else:
                        # P1-3: 非 404 的瞬态网络/5xx 错误绝不丢弃旧会话重头上传（避免 OSS 孤儿与配额翻倍）
                        return TransferOutcome(
                            status="failed",
                            reason=f"续传对账 ListParts 临时失败（已保留断点会话）: {str(exc)[:180]}",
                        )

        resume_offset = contiguous_parts * part_size
        remaining_bytes = max(0, sz - resume_offset)

        # 2) 24h 滚动配额预占（若所有分片均已在 OSS 仅差 Complete，remaining_bytes=0 无需占额）
        res_id: Optional[int] = None
        if remaining_bytes > 0:
            try:
                with self._db_lock:
                    res_id, defer_until = self._quota.reserve_file(
                        self._conn,
                        uid=self._uid,
                        job_id=self._job_id,
                        item_id=item_id,
                        filesize=remaining_bytes,
                        part_size=part_size,
                    )
            except FileExceedsDailyLimitError as exc:
                return TransferOutcome(status="too_large", reason=str(exc))

            if res_id is None:
                return TransferOutcome(
                    status="quota_deferred",
                    defer_until=defer_until,
                    reason="24h 实体上传配额不足，延后至额度释放后自动续传",
                )

        session_id: Optional[int] = int(existing_sess["id"]) if existing_sess is not None else None
        bucket = str(existing_sess["bucket"]) if existing_sess is not None else ""
        obj_key = str(existing_sess["object"]) if existing_sess is not None else ""
        upload_id = str(existing_sess["upload_id"]) if existing_sess is not None else ""
        cb_dict: dict[str, Any] = {}
        if existing_sess is not None:
            try:
                cb_dict = json.loads(existing_sess.get("callback_json") or "{}")
            except Exception:
                cb_dict = {}

        stream_holder: list[Any] = [None]
        bytes_sent_this_run = 0
        sent_lock = threading.Lock()
        extra_lane_lock = threading.Lock()
        extra_lane_held = [False]
        telem = self._telemetry

        def _release_extra_lane_once() -> None:
            with extra_lane_lock:
                if not extra_lane_held[0]:
                    return
                extra_lane_held[0] = False
            self._budget.release_extra_lane()

        if telem is not None:
            telem.start_item(
                item_id=item_id,
                name=display_name or upload_name,
                rel_dir=rel_dir,
                drive_name=self._drive_name,
                dst_path=self._dst_path,
                size=sz,
                part_size=part_size,
                resume_bytes=resume_offset,
                done_parts=contiguous_parts,
                lanes=1,
            )

        def _before_send_quota(nbytes: int) -> None:
            """P1-1: 每次真实 PUT 发送（含 OSS 重试）前原子扣减 24h 配额，绝不少算字节。"""
            nonlocal bytes_sent_this_run
            if nbytes <= 0:
                return
            with self._db_lock:
                ok_q, def_ts = self._quota.consume_part_before_put(
                    self._conn,
                    uid=self._uid,
                    reservation_id=int(res_id or 0),
                    part_bytes=int(nbytes),
                )
            if not ok_q:
                raise _QuotaGateStop(def_ts)
            with sent_lock:
                bytes_sent_this_run += int(nbytes)

        try:
            # 3) 若无活跃续传会话，使用传入 init_res 或重新调 115 upload_init_full
            if existing_sess is None:
                ir = init_res
                if ir is None:
                    def _range_fn(sc: str) -> bytes:
                        s_i, e_i = map(int, sc.split("-"))
                        return self._gd.read_range(gd_id, s_i, e_i)

                    ir = self._api.upload_init_full(
                        filename=upload_name,
                        sha1=sha1_u,
                        filesize=sz,
                        pid=dst_cid,
                        read_range_fn=_range_fn,
                        round_context_fn=self._round_ctx,
                    )
                st_init = int(ir.get("status") or 0)
                if st_init == 2:
                    return TransferOutcome(
                        status="rapid_ok",
                        fid=str(ir.get("file_id") or ""),
                        pickcode=str(ir.get("pickcode") or ""),
                        reason="上传前二次探测秒传命中（0 实体流量）",
                    )
                if st_init != 1:
                    return TransferOutcome(
                        status="failed",
                        reason=f"115 初始化上传返回异常 status={st_init}: {ir.get('statusmsg') or ''}",
                    )
                bucket = str(ir.get("bucket") or "").strip()
                obj_key = str(ir.get("object") or "").strip()
                cb_dict = dict(ir.get("callback") or {})
                if not bucket or not obj_key:
                    return TransferOutcome(status="failed", reason="115 initupload 缺少 OSS bucket/object 参数")

            cb_str = str(cb_dict.get("callback") or "")
            cbv_str = str(cb_dict.get("callback_var") or "")

            # 4) 小文件（<4 MiB 且非续传）：单次 PUT + callback 一步完成（重试也通过 before_send 记账）
            if existing_sess is None and sz < SIMPLE_PUT_THRESHOLD:
                if telem is not None:
                    telem.set_phase(item_id, "transferring")
                buf = bytearray(sz)
                n = self._read_exact_from_gd(
                    gd_id,
                    0,
                    sz,
                    sz,
                    buf,
                    stream_holder,
                    on_bytes=(lambda nb: telem.on_dl_bytes(item_id, nb)) if telem is not None else None,
                )
                if sha1_u and hashlib.sha1(memoryview(buf)[:n]).hexdigest().upper() != sha1_u:
                    return TransferOutcome(status="failed", reason="GD 下载内容 SHA-1 与元数据不匹配，已放弃提交")
                md5_b64 = base64.b64encode(hashlib.md5(memoryview(buf)[:n]).digest()).decode("ascii")
                try:
                    cb_res = self._oss.put_object_simple(
                        bucket,
                        obj_key,
                        memoryview(buf)[:n],
                        callback=cb_str,
                        callback_var=cbv_str,
                        md5_b64=md5_b64,
                        before_send=_before_send_quota,
                        on_progress=(lambda nb: telem.on_up_bytes(item_id, 1, nb)) if telem is not None else None,
                        on_attempt_start=(lambda: telem.on_part_attempt_start(item_id, 1)) if telem is not None else None,
                        stop_check=lambda: bool(self._check_stop()),
                    )
                except OssCancelledError:
                    st_c = self._check_stop() or "pause"
                    return TransferOutcome(
                        status="cancelled" if st_c == "cancel" else "paused",
                        bytes_sent=bytes_sent_this_run,
                        reason="任务已取消" if st_c == "cancel" else "任务已暂停",
                    )
                except _QuotaGateStop as qs_exc:
                    return TransferOutcome(
                        status="quota_deferred",
                        defer_until=qs_exc.defer_until,
                        bytes_sent=bytes_sent_this_run,
                        reason="触发 24h 配额硬熔断，等待释放后上传",
                    )
                except OssError as exc:
                    if exc.status_code == 203:
                        self._add_item_bytes_sent(item_id, n)
                        return TransferOutcome(
                            status="uncertain",
                            bytes_sent=bytes_sent_this_run,
                            reason=f"小文件 PUT 已落盘但 115 回调异常 (203): {str(exc)[:140]}",
                        )
                    raise
                if telem is not None:
                    telem.on_part_committed(item_id, 1, n)
                self._add_item_bytes_sent(item_id, n)
                return TransferOutcome(
                    status="uploaded",
                    fid=str(cb_res.get("file_id") or ""),
                    pickcode=str(cb_res.get("pickcode") or ""),
                    bytes_sent=bytes_sent_this_run,
                    reason="实体上传完成 (OSS Simple PUT)",
                )

            # 5) 大文件分片上传（开启 sequential + x-oss-enable-sha1，确保 OSS 服务端计算 ${sha1} 100% 通过 115 回调校验）
            if existing_sess is None:
                upload_id = self._oss.initiate(bucket, obj_key, enable_sha1=True, sequential=True)
                cb_save = dict(cb_dict)
                cb_save["_oss_seq_sha1"] = True
                session_id = self._create_session_row(
                    item_id=item_id,
                    bucket=bucket,
                    obj_key=obj_key,
                    upload_id=upload_id,
                    callback=cb_save,
                    part_size=part_size,
                    size=sz,
                    sha1=sha1_u,
                )

            assert session_id is not None and upload_id
            completed_parts: dict[int, str] = {pno: resume_parts[pno][0] for pno in range(1, contiguous_parts + 1)}
            sha1_h = hashlib.sha1()

            # 5a) 续传时先用 GD 前缀逐片核对 MD5/ETag 并恢复整文件 SHA-1
            if resume_offset > 0:
                if telem is not None:
                    telem.set_phase(item_id, "verifying")
                try:
                    prefix_ok = self._verify_and_hash_gd_prefix(
                        gd_id,
                        contiguous_parts=contiguous_parts,
                        part_size=part_size,
                        resume_parts=resume_parts,
                        expected_total=sz,
                        sha1_h=sha1_h,
                        stream_holder=stream_holder,
                        on_bytes=(lambda nb: telem.on_dl_bytes(item_id, nb, advance_pos=False)) if telem is not None else None,
                    )
                except InterruptedError as ie:
                    st_i = str(ie) or "pause"
                    if st_i == "cancel":
                        self._oss.abort(bucket, obj_key, upload_id)
                        self._set_session_state(session_id, "aborted")
                        return TransferOutcome(status="cancelled", reason="任务取消，已清理 OSS 分片会话")
                    return TransferOutcome(status="paused", reason="任务暂停，已保存分片断点")
                if not prefix_ok:
                    # GD 文件在等待期间内容已变：Abort 旧会话并通知下次干净重传，绝不拼接损坏文件
                    self._oss.abort(bucket, obj_key, upload_id)
                    self._set_session_state(session_id, "aborted")
                    return TransferOutcome(
                        status="failed",
                        reason="断点续传校验发现 GD 源文件内容已变更（分片 MD5 与 OSS 不一致），已中止旧会话，重试将重新上传",
                    )

            # 5b) 若仍有剩余分片需上传，使用严格顺序单通道持久 OSS 连接 + 独立 GD 异步双缓冲预读队列（maxsize=2）
            #     既 100% 满足 sequential+x-oss-enable-sha1 顺序要求，又让 GD 下载与哈希和 OSS 发送完全重叠 0 气泡！
            if resume_offset < sz:
                buf_pool = self._default_pool if part_size == self._default_pool.slot_size else BufferPool(part_size, 3)
                num_lanes = 1
                if telem is not None:
                    telem.set_phase(item_id, "transferring")
                    telem.set_lanes(item_id, num_lanes)

                part_q: queue.Queue[tuple[int, bytearray, int, str]] = queue.Queue(maxsize=2)
                parts_lock = threading.Lock()
                pipe_stop = threading.Event()
                producer_done = threading.Event()
                worker_err: list[Any] = []  # [("quota", defer_ts) | ("exc", Exception)]

                def _oss_lane_worker(lane_idx: int) -> None:
                    while True:
                        # 第 2 条额外通道在片边界检测：若用户已调高并发文件数且有新文件排队等待连接，立即优雅让出连接
                        if lane_idx > 0 and self._budget.should_yield_extra_lane():
                            _release_extra_lane_once()
                            if telem is not None:
                                telem.set_lanes(item_id, 1)
                            return
                        if pipe_stop.is_set():
                            return
                        try:
                            item_p = part_q.get(timeout=0.3)
                        except queue.Empty:
                            if producer_done.is_set() or pipe_stop.is_set():
                                return
                            continue
                        pno, buf, length, md5_b64 = item_p
                        try:
                            if pipe_stop.is_set():
                                continue
                            min_bps, max_el, rec_bps = self._low_speed_guards()
                            etag = self._oss.upload_part(
                                bucket,
                                obj_key,
                                upload_id,
                                pno,
                                memoryview(buf)[:length],
                                md5_b64=md5_b64,
                                before_send=_before_send_quota,
                                on_progress=(
                                    (lambda nb, _p=pno: telem.on_up_bytes(item_id, _p, nb))
                                    if telem is not None
                                    else None
                                ),
                                on_attempt_start=(
                                    (lambda _p=pno: telem.on_part_attempt_start(item_id, _p))
                                    if telem is not None
                                    else None
                                ),
                                stop_check=lambda: pipe_stop.is_set() or bool(self._check_stop()),
                                min_speed_bps=min_bps,
                                max_elapsed=max_el,
                                recycle_slow_bps=rec_bps,
                            )
                            if telem is not None:
                                telem.on_part_committed(item_id, pno, length)
                            self._record_part_done(session_id, item_id, pno, etag, length, md5_b64)
                            with parts_lock:
                                completed_parts[pno] = etag
                        except OssCancelledError:
                            pipe_stop.set()
                        except _QuotaGateStop as qs_exc:
                            worker_err.append(("quota", qs_exc.defer_until))
                            pipe_stop.set()
                        except Exception as exc:
                            worker_err.append(("exc", exc))
                            pipe_stop.set()
                        finally:
                            buf_pool.release(buf)

                lanes = [
                    threading.Thread(target=_oss_lane_worker, args=(i,), name=f"hub115-oss-{item_id}-{i}", daemon=True)
                    for i in range(num_lanes)
                ]
                for t in lanes:
                    t.start()

                ctrl_aborted = ""
                try:
                    cur_off = resume_offset
                    cur_pno = contiguous_parts + 1
                    while cur_off < sz and not pipe_stop.is_set():
                        st = self._check_stop()
                        if st:
                            ctrl_aborted = st
                            pipe_stop.set()
                            break
                        want = min(part_size, sz - cur_off)
                        buf = buf_pool.acquire(pipe_stop)
                        if buf is None:
                            break
                        try:
                            n = self._read_exact_from_gd(
                                gd_id,
                                cur_off,
                                want,
                                sz,
                                buf,
                                stream_holder,
                                on_bytes=(lambda nb: telem.on_dl_bytes(item_id, nb)) if telem is not None else None,
                            )
                        except InterruptedError as ie:
                            buf_pool.release(buf)
                            ctrl_aborted = str(ie) or "pause"
                            pipe_stop.set()
                            break
                        except Exception:
                            buf_pool.release(buf)
                            raise
                        mv = memoryview(buf)[:n]
                        sha1_h.update(mv)
                        md5_b64 = base64.b64encode(hashlib.md5(mv).digest()).decode("ascii")
                        pushed = False
                        while not pipe_stop.is_set():
                            try:
                                part_q.put((cur_pno, buf, n, md5_b64), timeout=0.5)
                                pushed = True
                                break
                            except queue.Full:
                                st2 = self._check_stop()
                                if st2:
                                    ctrl_aborted = st2
                                    pipe_stop.set()
                                    break
                        if not pushed:
                            buf_pool.release(buf)
                            break
                        cur_off += n
                        cur_pno += 1
                finally:
                    producer_done.set()
                    oss_interrupted = False
                    stop_wait_t0: Optional[float] = None
                    while any(t.is_alive() for t in lanes):
                        if not ctrl_aborted:
                            st_f = self._check_stop()
                            if st_f:
                                ctrl_aborted = st_f
                                pipe_stop.set()
                        if pipe_stop.is_set():
                            if stop_wait_t0 is None:
                                stop_wait_t0 = time.monotonic()
                            waited = time.monotonic() - stop_wait_t0
                            if not oss_interrupted and (
                                (ctrl_aborted == "cancel" and waited >= 2.0) or waited >= 5.0
                            ):
                                oss_interrupted = True
                                self._oss.interrupt_all()
                        for t in lanes:
                            t.join(timeout=0.5)
                    # 若因 pipe_stop 提前终止，归还队列里未被消费的 buffer 槽位，防止池泄漏
                    while True:
                        try:
                            _, leftover_buf, _, _ = part_q.get_nowait()
                            buf_pool.release(leftover_buf)
                        except queue.Empty:
                            break

                if not ctrl_aborted:
                    st_after = self._check_stop()
                    if st_after:
                        ctrl_aborted = st_after

                if ctrl_aborted == "cancel":
                    self._oss.abort(bucket, obj_key, upload_id)
                    self._set_session_state(session_id, "aborted")
                    return TransferOutcome(status="cancelled", bytes_sent=bytes_sent_this_run, reason="任务取消，已清理 OSS 分片会话")

                if worker_err:
                    kind_e, val_e = worker_err[0]
                    if kind_e == "quota":
                        return TransferOutcome(
                            status="quota_deferred",
                            defer_until=int(val_e),
                            bytes_sent=bytes_sent_this_run,
                            reason="分片上传前触发 24h 配额硬熔断，已保留断点待额度释放自动续传",
                        )
                    if ctrl_aborted == "pause":
                        return TransferOutcome(status="paused", bytes_sent=bytes_sent_this_run, reason="任务暂停，已保存分片断点")
                    exc_e = val_e
                    if isinstance(exc_e, OssError) and (exc_e.status_code == 404 or exc_e.oss_code == "NoSuchUpload"):
                        self._set_session_state(session_id, "aborted")
                    elif isinstance(exc_e, OssError) and exc_e.oss_code == "PartAlreadyExist":
                        cleaned = self._oss.abort(bucket, obj_key, upload_id)
                        self._set_session_state(session_id, "aborted" if cleaned else "orphan")
                    raise exc_e

                if ctrl_aborted == "pause":
                    return TransferOutcome(status="paused", bytes_sent=bytes_sent_this_run, reason="任务暂停，已保存分片断点")

            # 6) 整文件 SHA-1 完整性强校验（不匹配立即 Abort，绝不向 115 提交损坏文件）
            if sha1_u and sha1_h.hexdigest().upper() != sha1_u:
                self._oss.abort(bucket, obj_key, upload_id)
                self._set_session_state(session_id, "aborted")
                return TransferOutcome(
                    status="failed",
                    bytes_sent=bytes_sent_this_run,
                    reason="GD 下载数据 SHA-1 与校验和不一致，已中止 OSS 会话防损坏入库",
                )

            # 7) CompleteMultipartUpload + 115 回调注册（任何超时/203/网络异常均保持 completing 并转 uncertain 对账，绝不白扔分片）
            if telem is not None:
                telem.set_phase(item_id, "completing")
            self._set_session_state(session_id, "completing", bytes_done=sz)
            parts_list = sorted(completed_parts.items(), key=lambda x: x[0])
            try:
                cb_res = self._oss.complete(
                    bucket, obj_key, upload_id, parts_list, callback=cb_str, callback_var=cbv_str
                )
            except OssError as exc:
                if exc.status_code == 203:
                    self._log(f"[hub115-upload] {upload_name} 遇到 OSS 203/回调异常，标记 uncertain 交由对账")
                    self._set_session_state(session_id, "done", bytes_done=sz)
                    return TransferOutcome(
                        status="uncertain",
                        bytes_sent=bytes_sent_this_run,
                        reason=f"OSS 已合并但 115 回调异常 (203): {str(exc)[:140]}",
                    )
                if exc.retryable or exc.status_code in (0, 408, 429, 500, 502, 503, 504):
                    self._log(f"[hub115-upload] {upload_name} Complete 阶段网络/超时异常，保留 completing 会话并转对账: {exc}")
                    return TransferOutcome(
                        status="uncertain",
                        bytes_sent=bytes_sent_this_run,
                        reason=f"OSS Complete 结果未知（已保留分片会话待对账/续合）: {str(exc)[:140]}",
                    )
                raise

            self._set_session_state(session_id, "done", bytes_done=sz)
            return TransferOutcome(
                status="uploaded",
                fid=str(cb_res.get("file_id") or ""),
                pickcode=str(cb_res.get("pickcode") or ""),
                bytes_sent=bytes_sent_this_run,
                reason=f"实体分片上传完成 ({len(parts_list)} 片)",
            )
        except GDriveApiError as exc:
            if exc.status_code == 403 and exc.reason in ("downloadQuotaExceeded", "cannotDownloadFile"):
                return TransferOutcome(
                    status="gd_quota",
                    defer_until=int(time.time()) + 6 * 3600,
                    bytes_sent=bytes_sent_this_run,
                    reason=f"GD 下载配额受限 ({exc.reason})，已延后 6 小时自动重试",
                )
            return TransferOutcome(status="failed", bytes_sent=bytes_sent_this_run, reason=f"GD 下载失败: {str(exc)[:200]}")
        except (GDriveAuthError, ProxyError):
            raise
        except OssError as exc:
            if exc.status_code == 404 or exc.oss_code == "NoSuchUpload":
                self._set_session_state(session_id, "aborted")
            return TransferOutcome(status="failed", bytes_sent=bytes_sent_this_run, reason=str(exc)[:220])
        except Exception as exc:
            return TransferOutcome(
                status="failed",
                bytes_sent=bytes_sent_this_run,
                reason=f"实体上传异常: {type(exc).__name__}: {exc}"[:220],
            )
        finally:
            if telem is not None:
                telem.finish_item(item_id)
            if stream_holder[0] is not None:
                try:
                    stream_holder[0].abort()
                except Exception:
                    pass
            _release_extra_lane_once()
            if res_id is not None:
                with self._db_lock:
                    self._quota.release_reservation(self._conn, res_id)


__all__ = ["TransferOutcome", "StreamingUploader"]
