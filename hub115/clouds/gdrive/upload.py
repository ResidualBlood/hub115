# -*- coding: utf-8 -*-
"""
Google Drive v3 纯标准库写入与 Resumable 分片上传客户端（gdrive/upload.py）：
  - 复用 GDriveClient 的 OAuth 令牌与隔离 ProxiedPool（HTTP/SOCKS5 代理完全隔离，不污染 115）；
  - 支持创建文件夹（create_folder）、移入回收站（trash_file，用于 sync 清理多余项）；
  - 支持 Resumable 分片上传（16/32 MiB 严格对齐 256 KiB 边界），零本地大盘临时文件，
    支持断线查询 308 偏移续传、1 MiB 实时发送进度回调与每日 750 GB GD 上传限额识别。
"""

from __future__ import annotations

import json
import random
import socket
import threading
import time
import urllib.parse
from collections.abc import Callable
from typing import Any, Optional

from ..net.proxy import open_https_connection
from .api import DRIVE_FILES_URL, FOLDER_MIME, GDriveApiError, GDriveClient, extract_gd_folder_id

UPLOAD_FILES_URL = "https://www.googleapis.com/upload/drive/v3/files"
_CHUNK_ALIGN = 256 * 1024  # Google Drive Resumable 分片必须为 256 KiB 整数倍
_SEND_SLICE = 1024 * 1024  # 1 MiB 发送片，降低锁争用


class GDriveUploadQuotaError(GDriveApiError):
    """Google Drive 单账号每日 750 GB 上传配额或速率上限触发。"""


def _align_chunk_size(mb: int) -> int:
    raw = max(4, min(64, int(mb or 16))) * 1024 * 1024
    return max(_CHUNK_ALIGN, (raw // _CHUNK_ALIGN) * _CHUNK_ALIGN)


def _parse_range_end(range_hdr: str) -> int:
    """解析 Google 308 响应的 Range: bytes=0-16777215，返回已成功落盘的字节数（end + 1）。"""
    s = str(range_hdr or "").strip()
    if not s:
        return 0
    if "=" in s:
        s = s.split("=", 1)[1].strip()
    if "," in s:
        s = s.split(",")[-1].strip()
    if "-" not in s:
        return 0
    try:
        end = int(s.split("-", 1)[1].strip())
        return max(0, end + 1)
    except ValueError:
        return 0


class GDriveWriter:
    """基于 GDriveClient 的目录写入与流式 Resumable 上传封装。"""

    def __init__(self, gd: GDriveClient):
        self._gd = gd

    def create_folder(self, parent_id: str, name: str) -> dict[str, Any]:
        pid = extract_gd_folder_id(parent_id)
        nm = str(name or "").strip()
        if not nm:
            raise GDriveApiError("文件夹名称不能为空", status_code=400)
        url = f"{DRIVE_FILES_URL}?supportsAllDrives=true&fields=id,name,mimeType,parents"
        body = json.dumps(
            {"name": nm, "mimeType": FOLDER_MIME, "parents": [pid]},
            ensure_ascii=False,
        ).encode("utf-8")
        return self._gd._api_json(  # noqa: SLF001
            "POST",
            url,
            headers={"Content-Type": "application/json; charset=utf-8"},
            body=body,
        )

    def trash_file(self, file_id: str) -> None:
        fid = extract_gd_folder_id(file_id)
        url = f"{DRIVE_FILES_URL}/{urllib.parse.quote(fid, safe='')}?supportsAllDrives=true"
        body = json.dumps({"trashed": True}).encode("utf-8")
        self._gd._api_json(  # noqa: SLF001
            "PATCH",
            url,
            headers={"Content-Type": "application/json; charset=utf-8"},
            body=body,
        )

    def _initiate_resumable(
        self,
        *,
        parent_id: str,
        filename: str,
        size: int,
        mime: str = "application/octet-stream",
        existing_file_id: str = "",
    ) -> str:
        """发起 Google Drive Resumable 会话，返回 session Location URL。"""
        if existing_file_id:
            fid = extract_gd_folder_id(existing_file_id)
            url = f"{UPLOAD_FILES_URL}/{urllib.parse.quote(fid, safe='')}?uploadType=resumable&supportsAllDrives=true&fields=id,name,size,sha1Checksum,md5Checksum"
            method = "PATCH"
            meta: dict[str, Any] = {"name": filename}
        else:
            pid = extract_gd_folder_id(parent_id)
            url = f"{UPLOAD_FILES_URL}?uploadType=resumable&supportsAllDrives=true&fields=id,name,size,sha1Checksum,md5Checksum"
            method = "POST"
            meta = {"name": filename, "parents": [pid]}

        body = json.dumps(meta, ensure_ascii=False).encode("utf-8")
        refreshed = False
        last_err: Optional[Exception] = None
        for attempt in range(5):
            tok = self._gd.auth.get_token(force_refresh=False)
            self._gd._bucket.wait()  # noqa: SLF001
            resp = self._gd.pool.request(
                method,
                url,
                headers={
                    "Authorization": f"Bearer {tok}",
                    "Content-Type": "application/json; charset=UTF-8",
                    "X-Upload-Content-Type": mime or "application/octet-stream",
                    "X-Upload-Content-Length": str(max(0, int(size))),
                },
                body=body,
                timeout=30.0,
                follow_redirects=False,
            )
            if resp.status == 401 and not refreshed:
                refreshed = True
                self._gd.auth.get_token(force_refresh=True)
                continue
            if resp.status in (200, 201):
                loc = str(resp.headers.get("location") or "").strip()
                if not loc:
                    raise GDriveApiError("GD Resumable 初始化未返回 Location 上传会话地址", status_code=resp.status)
                return loc
            reason, msg = self._gd._parse_error(resp.body, resp.status)  # noqa: SLF001
            if resp.status in (403, 429) and reason in ("userRateLimitExceeded", "quotaExceeded", "storageQuotaExceeded"):
                raise GDriveUploadQuotaError(f"GD 上传配额或速率受限 ({reason}): {msg}", status_code=resp.status, reason=reason, retryable=True)
            if resp.status in (429, 500, 502, 503, 504) and attempt < 4:
                time.sleep(min(15.0, 1.0 * (2 ** attempt)) + random.uniform(0.1, 0.5))
                last_err = GDriveApiError(msg, status_code=resp.status, reason=reason, retryable=True)
                continue
            raise GDriveApiError(f"GD Resumable 初始化失败 (HTTP {resp.status}): {msg}", status_code=resp.status, reason=reason)
        raise last_err or GDriveApiError("GD Resumable 初始化重试耗尽", status_code=503, retryable=True)

    def _send_chunk_put(
        self,
        session_url: str,
        *,
        data: memoryview | bytes,
        start: int,
        total_size: int,
        timeout: float = 120.0,
        on_progress: Optional[Callable[[int], None]] = None,
    ) -> tuple[int, dict[str, str], bytes]:
        """独立 HTTPS 长连接发送单个 Resumable PUT 块（经由隔离代理或直连，不经系统代理）。"""
        parts = urllib.parse.urlsplit(session_url)
        host = parts.hostname or "www.googleapis.com"
        port = parts.port or 443
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        conn = open_https_connection(
            host,
            port,
            self._gd.pool.proxy,
            timeout=timeout,
            ssl_context=self._gd.pool._ssl_ctx,  # noqa: SLF001
        )
        try:
            sock = getattr(conn, "sock", None)
            if sock is not None:
                try:
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * 1024 * 1024)
                except OSError:
                    pass
            n = len(data)
            if n > 0:
                cr = f"bytes {start}-{start + n - 1}/{total_size}"
            else:
                cr = f"bytes */{total_size}"
            conn.putrequest("PUT", path, skip_accept_encoding=True)
            conn.putheader("Host", host)
            conn.putheader("Content-Length", str(n))
            conn.putheader("Content-Range", cr)
            conn.putheader("Content-Type", "application/octet-stream")
            conn.putheader("Connection", "close")
            conn.endheaders()
            if n > 0:
                mv = memoryview(data)
                off = 0
                while off < n:
                    blk = mv[off : off + _SEND_SLICE]
                    conn.send(blk)
                    sent = len(blk)
                    off += sent
                    if on_progress is not None:
                        on_progress(sent)
            resp = conn.getresponse()
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            body = resp.read(2 * 1024 * 1024)
            return int(resp.status), hdrs, body
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def _query_offset(self, session_url: str, total_size: int) -> tuple[int, Optional[dict[str, Any]]]:
        """断线后向 Google 查询已确认上传字节偏移；若已 200/201 完成则直接返回元数据。"""
        st, hdrs, body = self._send_chunk_put(session_url, data=b"", start=0, total_size=total_size, timeout=30.0)
        if st in (200, 201):
            try:
                return total_size, json.loads(body.decode("utf-8", errors="replace"))
            except Exception:
                return total_size, {}
        if st == 308:
            return _parse_range_end(hdrs.get("range", "")), None
        raise GDriveApiError(f"GD 续传偏移查询异常 (HTTP {st})", status_code=st, retryable=(st >= 500 or st == 429))

    def upload_stream(
        self,
        *,
        parent_id: str,
        filename: str,
        size: int,
        read_chunk_at: Callable[[int, int, bytearray], int],
        existing_file_id: str = "",
        chunk_mb: int = 16,
        stop_event: Optional[threading.Event] = None,
        check_control: Optional[Callable[[], str]] = None,
        on_progress: Optional[Callable[[int], None]] = None,
        on_chunk_committed: Optional[Callable[[int, int], None]] = None,
    ) -> dict[str, Any]:
        """
        执行完整 Google Drive Resumable 分片上传：
          - read_chunk_at(offset, want_bytes, dst_buf) -> 实际读取字节数（支持按偏移续读以应对断线重试）；
          - 支持 0 字节空文件；
          - 返回 GD 文件元数据 {id, name, size, sha1Checksum, md5Checksum}。
        """
        sz = max(0, int(size or 0))
        chunk_sz = _align_chunk_size(chunk_mb)
        session_url = self._initiate_resumable(
            parent_id=parent_id,
            filename=filename,
            size=sz,
            existing_file_id=existing_file_id,
        )

        # 0 字节文件直接发送空 PUT 完成
        if sz == 0:
            st, _h, body = self._send_chunk_put(session_url, data=b"", start=0, total_size=0, timeout=30.0)
            if st in (200, 201):
                return json.loads(body.decode("utf-8", errors="replace")) if body else {"id": "", "name": filename}
            raise GDriveApiError(f"GD 空文件上传失败 (HTTP {st})", status_code=st)

        buf = bytearray(min(chunk_sz, sz))
        offset = 0
        part_no = 0
        while offset < sz:
            if (stop_event is not None and stop_event.is_set()) or (check_control is not None and check_control() in ("pause", "cancel")):
                ctrl = check_control() if check_control is not None else "pause"
                raise InterruptedError(ctrl or "pause")

            want = min(len(buf), sz - offset)
            got = read_chunk_at(offset, want, buf)
            if got <= 0:
                raise GDriveApiError(f"源流提前结束 (offset={offset}/{sz})", status_code=500, retryable=True)
            mv = memoryview(buf)[:got]
            part_no += 1

            sent_ok = False
            last_exc: Optional[Exception] = None
            for attempt in range(5):
                try:
                    st, hdrs, body = self._send_chunk_put(
                        session_url,
                        data=mv,
                        start=offset,
                        total_size=sz,
                        timeout=150.0,
                        on_progress=on_progress,
                    )
                except Exception as exc:
                    last_exc = exc
                    if attempt < 4:
                        time.sleep(min(15.0, 1.0 * (2 ** attempt)))
                        # 断线查询远端已确认偏移
                        try:
                            confirmed, done_meta = self._query_offset(session_url, sz)
                            if done_meta is not None:
                                if on_chunk_committed is not None:
                                    on_chunk_committed(part_no, got)
                                return done_meta
                            if confirmed >= offset + got:
                                offset = confirmed
                                sent_ok = True
                                if on_chunk_committed is not None:
                                    on_chunk_committed(part_no, got)
                                break
                            if confirmed > offset:
                                offset = confirmed
                                sent_ok = True
                                break
                        except Exception:
                            pass
                        continue
                    raise GDriveApiError(f"GD 分片上传网络异常: {exc}", status_code=0, retryable=True) from exc

                if st in (200, 201):
                    if on_chunk_committed is not None:
                        on_chunk_committed(part_no, got)
                    try:
                        return json.loads(body.decode("utf-8", errors="replace")) if body else {"id": "", "name": filename}
                    except Exception:
                        return {"id": "", "name": filename}
                if st == 308:
                    confirmed = _parse_range_end(hdrs.get("range", ""))
                    if confirmed > offset:
                        offset = confirmed
                    else:
                        offset += got
                    if on_chunk_committed is not None:
                        on_chunk_committed(part_no, got)
                    sent_ok = True
                    break
                reason, msg = self._gd._parse_error(body, st)  # noqa: SLF001
                if st in (403, 429) and reason in ("userRateLimitExceeded", "quotaExceeded", "storageQuotaExceeded"):
                    raise GDriveUploadQuotaError(f"GD 每日上传配额或速率受限 ({reason}): {msg}", status_code=st, reason=reason, retryable=True)
                if st in (408, 429, 500, 502, 503, 504) and attempt < 4:
                    time.sleep(min(20.0, 1.5 * (2 ** attempt)) + random.uniform(0.1, 0.5))
                    last_exc = GDriveApiError(msg, status_code=st, reason=reason, retryable=True)
                    continue
                raise GDriveApiError(f"GD 分片上传失败 (HTTP {st} {reason}): {msg}", status_code=st, reason=reason)

            if not sent_ok:
                raise last_exc or GDriveApiError("GD 分片上传重试耗尽", status_code=503, retryable=True)

        raise GDriveApiError("GD Resumable 上传到达文件尾但未收到 200 完成确认", status_code=500, retryable=True)


__all__ = ["GDriveUploadQuotaError", "GDriveWriter"]
