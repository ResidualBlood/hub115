# -*- coding: utf-8 -*-
"""
115 网盘高速 CDN 流式下载器与源目录树扫描器（backup/p115_stream.py）：
  - 面向 `115 → GD` 与 `115 → 本机` 传输方向；
  - 仅在首次建流（或直链过期重取）时经 P115ApiClient 调用一次官方取链 API，
    随后几十 GB 视频流量全程走独立直连 HTTPS 长连接，绝不占用 P115Gate 锁；
  - 支持 Range 断线自动续读、readinto 1 MiB 零拷贝与直链过期自动刷新重试。
"""

from __future__ import annotations

import http.client
import socket
import ssl
import time
import urllib.parse
from collections import deque
from collections.abc import Callable
from typing import Any, Optional

from api115 import P115ApiClient

from .filters import BackupFileFilter

_DEFAULT_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"


class P115DownloadError(RuntimeError):
    """115 CDN 流式下载失败。"""


class P115StreamReader:
    """支持按偏移续读、readinto 零拷贝与直链过期自愈的 115 文件顺序流读取器。"""

    def __init__(
        self,
        api: P115ApiClient,
        pickcode: str,
        *,
        expected_size: int,
        timeout: float = 60.0,
    ) -> None:
        self._api = api
        self._pickcode = str(pickcode or "").strip()
        self._size = max(0, int(expected_size or 0))
        self._timeout = max(15.0, float(timeout))
        self._ssl_ctx = ssl.create_default_context()
        self._url: str = ""
        self._headers: dict[str, str] = {}
        self._conn: Optional[http.client.HTTPConnection] = None
        self._resp: Optional[http.client.HTTPResponse] = None
        self._pos: int = 0

    def _close_conn(self) -> None:
        if self._resp is not None:
            try:
                self._resp.close()
            except Exception:
                pass
            self._resp = None
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def close(self) -> None:
        self._close_conn()

    def _refresh_url(self) -> None:
        url_obj = self._api.get_download_url(self._pickcode)
        u = str(url_obj or "").strip()
        if not u or not u.startswith(("http://", "https://")):
            raise P115DownloadError(f"115 取直链失败 (pickcode={self._pickcode})")
        hdrs = dict(getattr(url_obj, "headers", None) or {})
        hdrs.setdefault("User-Agent", _DEFAULT_UA)
        self._url = u
        self._headers = hdrs

    def _open_at(self, offset: int) -> None:
        self._close_conn()
        if not self._url:
            self._refresh_url()
        last_err: Optional[Exception] = None
        for attempt in range(4):
            cur_url = self._url
            cur_hdrs = dict(self._headers)
            if offset > 0:
                cur_hdrs["Range"] = f"bytes={offset}-"
            cur_hdrs["Accept-Encoding"] = "identity"
            cur_hdrs["Connection"] = "close"

            try:
                # 处理最多 4 次 302 跳转
                for _redir in range(5):
                    sp = urllib.parse.urlsplit(cur_url)
                    scheme = sp.scheme.lower()
                    host = sp.hostname or ""
                    port = sp.port or (443 if scheme == "https" else 80)
                    path = (sp.path or "/") + (f"?{sp.query}" if sp.query else "")
                    if scheme == "https":
                        conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                            host, port, timeout=self._timeout, context=self._ssl_ctx
                        )
                    else:
                        conn = http.client.HTTPConnection(host, port, timeout=self._timeout)
                    conn.connect()
                    if conn.sock is not None:
                        try:
                            conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                            conn.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
                        except OSError:
                            pass
                    req_h = dict(cur_hdrs)
                    req_h["Host"] = host if (port in (80, 443)) else f"{host}:{port}"
                    conn.request("GET", path, headers=req_h)
                    resp = conn.getresponse()
                    st = int(resp.status)
                    if st in (301, 302, 303, 307, 308):
                        loc = resp.getheader("Location") or ""
                        resp.close()
                        conn.close()
                        if not loc:
                            raise P115DownloadError(f"115 CDN 302 缺少 Location")
                        cur_url = urllib.parse.urljoin(cur_url, loc)
                        continue
                    if st in (401, 403, 410):
                        resp.close()
                        conn.close()
                        # 直链过期：重新取链
                        self._refresh_url()
                        last_err = P115DownloadError(f"115 CDN 直链返回 HTTP {st}，已刷新直链重试")
                        break
                    if offset > 0 and st != 206:
                        resp.close()
                        conn.close()
                        raise P115DownloadError(f"115 CDN 未响应 Range 请求 (期望 206，实得 {st})")
                    if offset == 0 and st not in (200, 206):
                        resp.close()
                        conn.close()
                        raise P115DownloadError(f"115 CDN 下载异常 (HTTP {st})")
                    self._conn = conn
                    self._resp = resp
                    self._pos = offset
                    return
            except P115DownloadError:
                raise
            except Exception as exc:
                self._close_conn()
                last_err = exc
                time.sleep(min(6.0, 0.8 * (2 ** attempt)))
                continue
        raise P115DownloadError(f"115 CDN 建立下载流失败: {last_err}")

    def read_exact_at(
        self,
        offset: int,
        want: int,
        dst_buf: bytearray,
        *,
        on_bytes: Optional[Callable[[int], None]] = None,
        check_stop: Optional[Callable[[], str]] = None,
    ) -> int:
        """从 offset 处精确读取 want 字节进 dst_buf（零拷贝 readinto + 断线自动 Range 续读）。"""
        mv = memoryview(dst_buf)
        got = 0
        retries = 0
        while got < want:
            if check_stop is not None:
                st = check_stop()
                if st:
                    raise InterruptedError(st)
            target_off = offset + got
            if self._resp is None or self._pos != target_off:
                self._open_at(target_off)
            assert self._resp is not None
            step = min(1024 * 1024, want - got)
            try:
                n = int(self._resp.readinto(mv[got : got + step]) or 0)
            except Exception as exc:
                self._close_conn()
                retries += 1
                if retries > 5:
                    raise P115DownloadError(f"115 下载流多次中断: {exc}") from exc
                time.sleep(min(8.0, 0.8 * (2 ** (retries - 1))))
                continue
            if n <= 0:
                self._close_conn()
                if target_off >= self._size and self._size > 0:
                    break
                retries += 1
                if retries > 4:
                    raise P115DownloadError(f"115 下载流提前结束: offset={target_off}/{self._size}")
                time.sleep(1.0)
                continue
            got += n
            self._pos += n
            if on_bytes is not None:
                on_bytes(n)
        return got


def scan_115_tree(
    api: P115ApiClient,
    root_cid: str,
    *,
    dir_mode: str = "contents",
    root_name: str = "",
    file_filter: Optional[BackupFileFilter] = None,
    check_control: Optional[Callable[[], str]] = None,
    on_progress: Optional[Callable[[str], None]] = None,
    on_short: Optional[Callable[[str], None]] = None,
) -> tuple[str, list[dict[str, Any]], list[str]]:
    """
    BFS 扫描 115 指定目录（自动支持排除目录剪枝与 BackupFileFilter），
    返回 (status='done'|'paused'|'cancelled', files_list, rel_dirs_list)。
    """
    rcid = str(root_cid or "0").strip() or "0"
    start_rel = root_name.strip("/") if (dir_mode == "keep_root" and root_name and rcid != "0") else ""
    q: deque[tuple[str, str, int]] = deque([(rcid, start_rel, 0)])
    visited: set[str] = {rcid}
    files: list[dict[str, Any]] = []
    dirs_seen: list[str] = [start_rel] if start_rel else []
    scanned_dirs = 0

    while q:
        if check_control is not None:
            ctrl = check_control()
            if ctrl in ("pause", "cancel"):
                return ("cancelled" if ctrl == "cancel" else "paused"), files, dirs_seen
        cur_cid, cur_rel, depth = q.popleft()
        scanned_dirs += 1
        if on_progress is not None and (scanned_dirs == 1 or scanned_dirs % 10 == 0):
            on_progress(f"扫描 115 目录 ({scanned_dirs} 目录 / {len(files)} 文件)…")

        offset = want = 0
        ids: set[str] = set()
        while True:
            if check_control is not None:
                ctrl = check_control()
                if ctrl in ("pause", "cancel"):
                    return ("cancelled" if ctrl == "cancel" else "paused"), files, dirs_seen
            page = api.list_dir_page(cur_cid, offset=offset, limit=200, order="file_name", asc=True)
            items = page.get("items") or []
            for it in items:
                nm = str(it.get("name") or "").strip()
                if not nm:
                    continue
                ids.add(str(it.get("id") or ""))
                if it.get("is_dir"):
                    cid_sub = str(it.get("id") or "").strip()
                    if not cid_sub or cid_sub in visited:
                        continue
                    next_rel = (f"{cur_rel}/{nm}" if cur_rel else nm) if dir_mode != "flatten" else ""
                    if file_filter is not None:
                        skip_d, _ = file_filter.should_skip_dir(nm, next_rel)
                        if skip_d:
                            continue
                    if depth >= 40:
                        if on_short is not None:
                            on_short(f"115 目录 {next_rel or nm} 超过目录层级上限")
                        continue
                    visited.add(cid_sub)
                    if next_rel:
                        dirs_seen.append(next_rel)
                    q.append((cid_sub, next_rel, depth + 1))
                else:
                    sz = max(0, int(it.get("size") or 0))
                    sha1 = str(it.get("sha1") or "").strip().upper()
                    pc = str(it.get("pickcode") or "").strip()
                    fid = str(it.get("id") or "").strip()
                    mt = int(it.get("mtime") or 0)
                    state = "pending"
                    reason = ""
                    if file_filter is not None:
                        keep, why = file_filter.evaluate_file(nm, rel_dir=cur_rel, size=sz, mtime=mt)
                        if not keep:
                            state, reason = "filtered", why
                    files.append(
                        {
                            "src_id": pc or fid,
                            "fid": fid,
                            "pickcode": pc,
                            "rel_dir": cur_rel,
                            "name": nm,
                            "size": sz,
                            "sha1": sha1,
                            "mtime": mt,
                            "state": state,
                            "reason": reason,
                        }
                    )
            cnt = int(page.get("count") or 0)
            offset += len(items)
            want = max(want, cnt)
            if not items or offset >= cnt:
                if len(ids) < want and on_short is not None:
                    on_short(f"115 目录列表不完整（{len(ids)}/{want}）")
                break

    return "done", files, dirs_seen


__all__ = ["P115DownloadError", "P115StreamReader", "scan_115_tree"]
