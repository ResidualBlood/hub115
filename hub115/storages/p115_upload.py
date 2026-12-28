# -*- coding: utf-8 -*-
"""
浏览器直传 115 网盘（后台任务化，p115_upload.py）：
  1) HTTP 请求线程只负责把请求体流式落盘临时文件，并同步计算整文件 SHA-1 + 前 128 KiB preid（零内存暴涨），
     落盘前按 Content-Length 预检剩余空间（预留 2 GiB 安全余量，绝不把 hub115.db 所在磁盘写满）；
  2) 字节收完立即返回 task_id，后续由单线程后台队列执行：
       同名检测（list_dir_children 实时列目录）→ 115 4.0 秒传 → 未命中走阿里云 OSS（严格遵循 24h QuotaLedger）
     前端轮询任务进度，可随时取消；
  3) 115 API 调用复用 DriveService 写客户端（共享 P115Gate 全局限速与风控冷却），短促 API 调用期间持写通道/账号锁，
     OSS 分片传输期间不占用；成功后登记 fs_ops，Emby 受控目录实时生成 STRM；
  4) 覆盖策略采用「先上传新文件、成功后再删除旧文件」，上传失败绝不丢失原文件。
"""

from __future__ import annotations

import base64
import hashlib
import os
import queue
import secrets
import shutil
import tempfile
import threading
import time
from collections.abc import Callable
from typing import Any, BinaryIO, Optional

from api115 import (
    SIMPLE_PUT_THRESHOLD,
    OssError,
    OssMultipartClient,
    compute_part_size,
)

from ..core.config import HubConfig
from ..core.db import connect
from ..rapid.quota import FileExceedsDailyLimitError, QuotaLedger, resolve_master_uid
from ..rapid.scanner import sanitize_115_name
from .base import StorageError

_CHUNK_SIZE = 1024 * 1024  # 1 MiB
_RESERVE_FREE_BYTES = 2 * 1024 * 1024 * 1024  # 落盘后至少保留 2 GiB 剩余空间
_TASK_KEEP_SEC = 2 * 3600
_MAX_TASKS = 200
_STALE_TMP_SEC = 24 * 3600
_TERMINAL_STATES = frozenset({"done", "skipped", "failed", "cancelled"})

LogFn = Callable[[str], None]


class _Cancelled(Exception):
    pass


def _read_range(path: str, range_spec: str) -> bytes:
    s_i, e_i = map(int, str(range_spec).split("-", 1))
    length = max(0, e_i - s_i + 1)
    with open(path, "rb") as fp:
        fp.seek(s_i)
        return fp.read(length)


def _split_ext(name: str) -> tuple[str, str]:
    stem, ext = os.path.splitext(name)
    return (stem, ext) if stem else (name, "")


def _resolve_conflict_name(
    existing: dict[str, dict[str, Any]],
    name: str,
    conflict: str,
    sha1: str,
    size: int,
) -> tuple[str, str, Optional[str]]:
    """返回 (action: 'upload'|'skip', final_name, old_fid_to_delete_after_success)。"""
    ex = existing.get(name.casefold())
    if ex is None:
        return "upload", name, None
    if ex.get("is_dir"):
        if conflict == "skip":
            return "skip", name, None
        if conflict == "replace":
            raise StorageError(f"目标目录存在同名文件夹「{name}」，无法直接覆盖", status=409)
    else:
        if ex.get("sha1") and str(ex.get("sha1")).upper() == sha1 and int(ex.get("size") or -1) == size:
            return "skip", name, None
        if conflict == "skip":
            return "skip", name, None
        if conflict == "replace":
            return "upload", name, (str(ex.get("id") or "") or None)
    stem, ext = _split_ext(name)
    for idx in range(1, 1000):
        cand = f"{stem} ({idx}){ext}"
        if cand.casefold() not in existing:
            return "upload", cand, None
    return "upload", f"{stem}_{int(time.time())}{ext}", None


class P115UploadManager:
    """浏览器直传 115 的后台任务管理器（单线程串行处理，任务状态保存在内存中，最多保留 2 小时）。"""

    def __init__(self, cfg_getter: Callable[[], HubConfig], drive_service: Any, *, logger: Optional[LogFn] = None):
        self._cfg_getter = cfg_getter
        self._drive = drive_service
        self._logger = logger
        self._lock = threading.Lock()
        self._tasks: dict[str, dict[str, Any]] = {}
        self._private: dict[str, dict[str, Any]] = {}
        self._stops: dict[str, threading.Event] = {}
        self._queue: "queue.Queue[Optional[str]]" = queue.Queue()
        self._closed = threading.Event()
        self._worker = threading.Thread(target=self._loop, name="hub115-web-upload", daemon=True)
        self._worker.start()
        self._gc_thread = threading.Thread(target=self._cleanup_stale_tmp, name="hub115-web-upload-gc", daemon=True)
        self._gc_thread.start()

    # ------------------------------------------------------------------ 基础设施
    def _log(self, msg: str) -> None:
        if self._logger:
            try:
                self._logger(msg)
            except Exception:
                pass

    def _tmp_dir_path(self) -> str:
        env_dir = str(os.environ.get("HUB115_UPLOAD_TMP_DIR") or "").strip()
        return env_dir or str(self._cfg_getter().db_path.parent / "tmp_uploads")

    def tmp_dir(self) -> str:
        d = self._tmp_dir_path()
        os.makedirs(d, exist_ok=True)
        return d

    def _cleanup_stale_tmp(self) -> None:
        if self._closed.is_set():
            return
        try:
            d = self._tmp_dir_path()
            if not os.path.isdir(d):
                return
            now = time.time()
            for nm in os.listdir(d):
                if self._closed.is_set():
                    return
                if not nm.startswith("hub115_up_"):
                    continue
                p = os.path.join(d, nm)
                try:
                    if now - os.path.getmtime(p) > _STALE_TMP_SEC:
                        os.remove(p)
                except OSError:
                    pass
        except Exception:
            pass

    def _set(self, tid: str, **fields: Any) -> None:
        with self._lock:
            t = self._tasks.get(tid)
            if t is None:
                return
            t.update(fields)
            t["updated_at"] = int(time.time())

    def _gc_tasks(self) -> None:
        now = time.time()
        with self._lock:
            done_ids = [k for k, v in self._tasks.items() if v.get("state") in _TERMINAL_STATES]
            for k in done_ids:
                if now - float(self._tasks[k].get("updated_at") or 0) > _TASK_KEEP_SEC:
                    self._tasks.pop(k, None)
                    self._stops.pop(k, None)
            if len(self._tasks) > _MAX_TASKS:
                for k in sorted(done_ids, key=lambda x: self._tasks.get(x, {}).get("updated_at") or 0):
                    if len(self._tasks) <= _MAX_TASKS:
                        break
                    self._tasks.pop(k, None)
                    self._stops.pop(k, None)

    # ------------------------------------------------------------------ 对外接口
    def get(self, tid: str) -> Optional[dict[str, Any]]:
        with self._lock:
            t = self._tasks.get(str(tid))
            return dict(t) if t is not None else None

    def list(self) -> list[dict[str, Any]]:
        self._gc_tasks()
        with self._lock:
            items = [dict(v) for v in self._tasks.values()]
        items.sort(key=lambda x: x.get("created_at") or 0, reverse=True)
        return items

    def cancel(self, tid: str) -> Optional[dict[str, Any]]:
        with self._lock:
            t = self._tasks.get(str(tid))
            ev = self._stops.get(str(tid))
            if t is None:
                return None
            if t.get("state") in _TERMINAL_STATES:
                return dict(t)
            if ev is not None:
                ev.set()
            if t.get("state") == "queued":
                t["state"] = "cancelled"
                t["phase"] = "已取消"
                t["updated_at"] = int(time.time())
            return dict(t)

    def close(self) -> None:
        self._closed.set()
        with self._lock:
            for ev in self._stops.values():
                ev.set()
        self._queue.put(None)
        cur = threading.current_thread()
        for t in (self._gc_thread, self._worker):
            if t is not None and t is not cur and t.is_alive():
                t.join(timeout=5.0)

    def receive(
        self,
        *,
        cid: str,
        raw_name: str,
        rfile: BinaryIO,
        content_length: int,
        conflict: str = "rename",
    ) -> dict[str, Any]:
        """在请求线程内流式接收文件字节并计算哈希；收完立即登记后台任务并返回（不等待秒传 / OSS）。"""
        target_cid = str(cid or "0").strip() or "0"
        if not target_cid.isdigit():
            raise StorageError(f"非法 115 目录 CID: {target_cid!r}", status=400)
        clean_raw = str(raw_name or "").replace("\\", "/").split("/")[-1].strip()
        if not clean_raw or clean_raw in (".", ".."):
            raise StorageError("上传文件名非法", status=400)
        if content_length < 0:
            raise StorageError("缺少有效的 Content-Length 请求头", status=411)
        if content_length == 0:
            raise StorageError("115 网盘暂不支持上传 0 字节空文件", status=400)
        conf_mode = str(conflict or "rename").strip().lower()
        if conf_mode not in ("replace", "skip", "rename"):
            conf_mode = "rename"

        # 先解析目标目录（不存在立即报错，避免白传大文件），再预检临时目录剩余空间
        scope = self._drive.web_upload_scope(target_cid)
        tmp_dir = self.tmp_dir()
        try:
            free_b = int(shutil.disk_usage(tmp_dir).free)
        except OSError:
            free_b = -1
        if free_b >= 0 and free_b < int(content_length) + _RESERVE_FREE_BYTES:
            raise StorageError(
                f"上传临时目录剩余空间不足（剩余 {free_b / 1e9:.1f} GB，需要 {content_length / 1e9:.1f} GB + 2 GB 安全余量）。"
                "可设置环境变量 HUB115_UPLOAD_TMP_DIR 指向更大的磁盘",
                status=507,
            )

        fd, tmp_path = tempfile.mkstemp(prefix="hub115_up_", dir=tmp_dir)
        sha_full = hashlib.sha1()
        sha_pre = hashlib.sha1()
        pre_rem = 128 * 1024
        written = 0
        try:
            with os.fdopen(fd, "wb") as tf:
                rem = int(content_length)
                while rem > 0:
                    if self._closed.is_set():
                        raise StorageError("服务正在关闭，上传已中止", status=503)
                    chunk = rfile.read(min(_CHUNK_SIZE, rem))
                    if not chunk:
                        raise StorageError(f"上传连接提前断开 ({written}/{content_length})", status=400)
                    tf.write(chunk)
                    sha_full.update(chunk)
                    if pre_rem > 0:
                        take = min(pre_rem, len(chunk))
                        sha_pre.update(chunk[:take])
                        pre_rem -= take
                    written += len(chunk)
                    rem -= len(chunk)
        except Exception:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            raise

        tid = secrets.token_hex(8)
        now = int(time.time())
        task = {
            "id": tid,
            "name": sanitize_115_name(clean_raw),
            "final_name": "",
            "cid": target_cid,
            "size": written,
            "sha1": sha_full.hexdigest().upper(),
            "state": "queued",
            "phase": "已接收，排队处理…",
            "bytes_done": 0,
            "via": "",
            "file_id": "",
            "skipped": False,
            "error": "",
            "created_at": now,
            "updated_at": now,
        }
        with self._lock:
            self._tasks[tid] = task
            self._private[tid] = {
                "tmp": tmp_path,
                "preid": sha_pre.hexdigest().upper(),
                "scope": scope,
                "conflict": conf_mode,
            }
            self._stops[tid] = threading.Event()
        self._gc_tasks()
        self._queue.put(tid)
        return dict(task)

    # ------------------------------------------------------------------ 后台处理
    def _loop(self) -> None:
        while True:
            tid = self._queue.get()
            if tid is None or self._closed.is_set():
                # 关闭时清理所有未处理任务的临时文件
                with self._lock:
                    leftovers = list(self._private.values())
                    self._private.clear()
                for pv in leftovers:
                    try:
                        os.remove(pv.get("tmp") or "")
                    except OSError:
                        pass
                return
            try:
                self._process(tid)
            except Exception as exc:  # 兜底：绝不让工作线程退出
                self._set(tid, state="failed", phase="失败", error=f"{type(exc).__name__}: {exc}"[:300])

    def _check_stop(self, ev: threading.Event) -> None:
        if ev.is_set() or self._closed.is_set():
            raise _Cancelled()

    def _process(self, tid: str) -> None:
        with self._lock:
            task = self._tasks.get(tid)
            priv = self._private.pop(tid, None)
            ev = self._stops.get(tid) or threading.Event()
        if task is None or priv is None:
            return
        tmp_path = str(priv["tmp"])
        try:
            if task.get("state") == "cancelled":
                return
            self._check_stop(ev)
            scope = priv["scope"]
            controlled = bool(scope.get("controlled"))
            cid = str(task["cid"])
            name = str(task["name"])
            sha1 = str(task["sha1"])
            size = int(task["size"])

            self._set(tid, state="checking", phase="检查同名文件…")
            api = self._drive.web_upload_api()
            with self._drive.web_upload_guard(controlled):
                children = api.list_dir_children(cid)
            existing: dict[str, dict[str, Any]] = {}
            for it in children or []:
                nm = str(it.get("name") or "").strip()
                if nm:
                    existing[nm.casefold()] = it
            action, final_name, old_fid = _resolve_conflict_name(existing, name, str(priv["conflict"]), sha1, size)
            if action == "skip":
                self._set(tid, state="skipped", phase="目标已存在同名文件，已跳过", skipped=True, final_name=final_name, bytes_done=size)
                return

            self._check_stop(ev)
            self._set(tid, final_name=final_name, phase="115 4.0 秒传校验中…")
            with self._drive.web_upload_guard(controlled):
                ir = api.upload_init_full(
                    filename=final_name,
                    sha1=sha1,
                    filesize=size,
                    pid=cid,
                    preid=str(priv["preid"]),
                    read_range_fn=lambda sc: _read_range(tmp_path, sc),
                )
            st_i = int(ir.get("status") or 0)
            if st_i == 2:
                fid_new = str(ir.get("file_id") or "")
                pc_new = str(ir.get("pickcode") or "")
                via = "rapid"
            elif st_i == 1:
                fid_new, pc_new = self._upload_oss(tid, ev, api, ir, tmp_path, size)
                via = "upload"
            else:
                raise StorageError(f"115 初始化上传失败 (status={st_i}): {ir.get('statusmsg') or ''}", status=502)

            if old_fid and old_fid != fid_new:
                try:
                    with self._drive.web_upload_guard(controlled):
                        api.batch_delete([old_fid])
                except Exception as exc_del:
                    self._log(f"[hub115-upload] 覆盖模式删除旧文件失败（新文件已上传，可手动清理）: {exc_del}")

            try:
                self._drive.record_web_upload(
                    scope=scope, fid=fid_new, name=final_name, sha1=sha1, size=size, pickcode=pc_new
                )
            except Exception as exc_rec:
                self._log(f"[hub115-upload] 上传成功但登记目录联动失败: {exc_rec}")
            self._set(
                tid,
                state="done",
                phase="秒传完成" if via == "rapid" else "上传完成",
                via=via,
                file_id=fid_new,
                bytes_done=size,
            )
            self._log(f"[hub115-upload] {final_name} 已上传到 115 (cid={cid}, via={via}, {size} B)")
        except _Cancelled:
            self._set(tid, state="cancelled", phase="已取消")
        except StorageError as exc:
            self._set(tid, state="failed", phase="失败", error=str(exc)[:300])
        except Exception as exc:
            self._set(tid, state="failed", phase="失败", error=f"{type(exc).__name__}: {exc}"[:300])
        finally:
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    def _upload_oss(
        self,
        tid: str,
        ev: threading.Event,
        api: Any,
        ir: dict[str, Any],
        tmp_path: str,
        size: int,
    ) -> tuple[str, str]:
        cfg = self._cfg_getter()
        bucket = str(ir.get("bucket") or "").strip()
        obj_key = str(ir.get("object") or "").strip()
        cb_dict = dict(ir.get("callback") or {})
        cb_str = str(cb_dict.get("callback") or "")
        cbv_str = str(cb_dict.get("callback_var") or "")
        part_size = compute_part_size(size, cfg.backup.part_size_mb)
        uid = resolve_master_uid(cfg)
        quota = QuotaLedger(
            daily_limit_bytes=cfg.backup.daily_limit_bytes,
            window_slack_min=cfg.backup.window_slack_min,
        )
        conn = connect(cfg.db_path, readonly=False, check_same_thread=False)
        oss: Optional[OssMultipartClient] = None
        res_id: Optional[int] = None
        upload_id = ""
        hb_stop = threading.Event()
        hb_thread: Optional[threading.Thread] = None
        db_lock = threading.Lock()
        try:
            try:
                with db_lock:
                    res_id, _defer_ts = quota.reserve_file(
                        conn, uid=uid, job_id=0, item_id=0, filesize=size, part_size=part_size
                    )
            except FileExceedsDailyLimitError as exc:
                raise StorageError(str(exc), status=413) from exc
            if res_id is None:
                raise StorageError(
                    "115 今日 24h 非秒传实体上传配额不足，已安全拦截（秒传未命中，请稍后重试或在备份中心查看配额）",
                    status=429,
                )

            def _hb() -> None:
                # 配额预占心跳：大分片上传超过 90 秒时防止被其他进程当作僵尸预占回收
                while not hb_stop.wait(20.0):
                    try:
                        with db_lock:
                            quota.heartbeat_reservations(conn)
                    except Exception:
                        pass

            hb_thread = threading.Thread(target=_hb, name=f"hub115-web-upload-hb-{tid}", daemon=True)
            hb_thread.start()

            oss = OssMultipartClient(lambda force: api.get_upload_token(force_refresh=force))

            def _before_put(nb: int) -> None:
                if nb <= 0 or res_id is None:
                    return
                if ev.is_set() or self._closed.is_set():
                    raise _Cancelled()
                with db_lock:
                    ok_q, _ = quota.consume_part_before_put(conn, uid=uid, reservation_id=res_id, part_bytes=int(nb))
                if not ok_q:
                    raise StorageError("触发 115 今日 24h 实体上传配额硬熔断，已中止上传", status=429)

            self._set(tid, state="uploading", phase="上传到 115 OSS…", bytes_done=0)
            if size < SIMPLE_PUT_THRESHOLD:
                with open(tmp_path, "rb") as fp:
                    data = fp.read()
                md5_b64 = base64.b64encode(hashlib.md5(data).digest()).decode("ascii")
                cb_res = oss.put_object_simple(
                    bucket,
                    obj_key,
                    data,
                    callback=cb_str,
                    callback_var=cbv_str,
                    md5_b64=md5_b64,
                    before_send=_before_put,
                )
                self._set(tid, bytes_done=size)
            else:
                upload_id = oss.initiate(bucket, obj_key, enable_sha1=True, sequential=True)
                parts_done: list[tuple[int, str]] = []
                pno = 1
                done_b = 0
                with open(tmp_path, "rb") as fp:
                    while True:
                        self._check_stop(ev)
                        chunk_p = fp.read(part_size)
                        if not chunk_p:
                            break
                        md5_b64 = base64.b64encode(hashlib.md5(chunk_p).digest()).decode("ascii")
                        etag = oss.upload_part(
                            bucket,
                            obj_key,
                            upload_id,
                            pno,
                            chunk_p,
                            md5_b64=md5_b64,
                            before_send=_before_put,
                        )
                        parts_done.append((pno, etag))
                        done_b += len(chunk_p)
                        self._set(tid, bytes_done=done_b, phase=f"上传到 115 OSS（第 {pno} 片）…")
                        pno += 1
                self._check_stop(ev)
                self._set(tid, phase="合并分片中…")
                cb_res = oss.complete(bucket, obj_key, upload_id, parts_done, callback=cb_str, callback_var=cbv_str)
                upload_id = ""
            return str(cb_res.get("file_id") or ""), str(cb_res.get("pickcode") or "")
        except OssError as exc:
            raise StorageError(f"115 OSS 上传失败: {exc}", status=502) from exc
        finally:
            if upload_id and oss is not None:
                try:
                    oss.abort(bucket, obj_key, upload_id)
                except Exception:
                    pass
            hb_stop.set()
            if hb_thread is not None:
                hb_thread.join(timeout=2.0)
            if oss is not None:
                try:
                    oss.close()
                except Exception:
                    pass
            if res_id is not None:
                try:
                    with db_lock:
                        quota.release_reservation(conn, res_id)
                except Exception:
                    pass
            try:
                conn.close()
            except Exception:
                pass


__all__ = ["P115UploadManager"]
