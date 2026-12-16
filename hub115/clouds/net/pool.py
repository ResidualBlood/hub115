# -*- coding: utf-8 -*-
"""
外部云盘专用 Keep-Alive 连接池（ProxiedPool）：
  - 完全独立于 api115/transport.py 与系统环境变量，所有流量严格经由显式传入的 ProxySpec 发出；
  - 强制 HTTPS + 目标域名白名单（默认仅允许 Google API / OAuth / googleusercontent），防 SSRF；
  - 自动处理 302 跳转并剥离跨域 Authorization / Cookie 头；
  - 支持 stream=True 流式响应与 abort() 瞬时断连，确保 Range 读取遇到 HTTP 200 时 0 字节外泄。
"""

from __future__ import annotations

import http.client
import ssl
import threading
import time
import urllib.parse
import zlib
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Optional

from .proxy import ProxyError, ProxySpec, open_https_connection

DEFAULT_GOOGLE_ALLOWED_HOSTS: tuple[str, ...] = (
    "oauth2.googleapis.com",
    "www.googleapis.com",
    "*.googleusercontent.com",
)


class HostBlockedError(ProxyError):
    """目标域名不在允许白名单内或非 HTTPS 协议。"""

    def __init__(self, msg: str):
        super().__init__(msg, stage="api")


def is_host_allowed(host: str, patterns: Sequence[str]) -> bool:
    h = str(host or "").strip().lower().rstrip(".")
    if not h:
        return False
    for pat in patterns:
        p = str(pat or "").strip().lower().rstrip(".")
        if not p:
            continue
        if p.startswith("*."):
            suffix = p[1:]  # 保留前导点，例如 ".googleusercontent.com"
            if h.endswith(suffix) and len(h) > len(suffix):
                return True
        elif h == p:
            return True
    return False


@dataclass(slots=True)
class PoolResponse:
    status: int
    headers: dict[str, str]
    body: bytes
    url: str
    timing: dict[str, float]


class StreamResponse:
    """流式响应句柄：支持按需定长读取与异常瞬时断连（不会把残余连接放回池中）。"""

    def __init__(
        self,
        *,
        status: int,
        headers: dict[str, str],
        url: str,
        raw_resp: http.client.HTTPResponse,
        release_fn: Callable[[bool], None],
        timing: dict[str, float],
    ):
        self.status = int(status)
        self.headers = headers
        self.url = url
        self._raw = raw_resp
        self._release = release_fn
        self.timing = timing
        self._closed = False
        self._drained = False

    def read(self, amt: Optional[int] = None) -> bytes:
        if self._closed:
            return b""
        data = self._raw.read(amt)
        if amt is None or not data:
            self._drained = True
        return data

    def readinto(self, buf: Any) -> int:
        """零拷贝直接从底层 TLS/HTTP 流读入预分配 memoryview，大幅降低大文件流式下载 GC 与 CPU 开销。"""
        if self._closed:
            return 0
        n = int(self._raw.readinto(buf) or 0)
        if n <= 0:
            self._drained = True
        return n

    def read_exact(self, want: int, *, hard_cap: Optional[int] = None) -> bytes:
        cap = int(want if hard_cap is None else min(want, hard_cap))
        if cap < 0:
            return b""
        buf = bytearray()
        while len(buf) < cap:
            chunk = self._raw.read(min(65536, cap - len(buf)))
            if not chunk:
                break
            buf.extend(chunk)
        # 检查是否恰好读尽响应体以决定连接能否复用
        try:
            rem = getattr(self._raw, "length", None)
            if rem == 0:
                self._drained = True
        except Exception:
            pass
        return bytes(buf)

    def abort(self) -> None:
        """强制关闭底层连接（用于收到非预期 200 整文件或读取异常时立即掐断流量）。"""
        if self._closed:
            return
        self._closed = True
        self._drained = False
        try:
            self._raw.close()
        except Exception:
            pass
        self._release(False)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        reusable = bool(self._drained and not getattr(self._raw, "will_close", True))
        try:
            if not reusable:
                self._raw.close()
        except Exception:
            reusable = False
        self._release(reusable)

    def __enter__(self) -> "StreamResponse":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if exc_type is not None:
            self.abort()
        else:
            self.close()


class ProxiedPool:
    """线程安全的隔离 HTTPS Keep-Alive 连接池（按 (host, port) 复用，永不读系统代理）。"""

    def __init__(
        self,
        proxy: ProxySpec,
        *,
        allowed_hosts: Sequence[str] = DEFAULT_GOOGLE_ALLOWED_HOSTS,
        timeout: float = 25.0,
        max_idle_per_host: int = 8,
        idle_ttl: float = 45.0,
    ):
        self.proxy = proxy.validate()
        self.allowed_hosts = tuple(allowed_hosts)
        self.timeout = max(3.0, float(timeout))
        self._max_idle = max(1, int(max_idle_per_host))
        self._idle_ttl = max(5.0, float(idle_ttl))
        self._ssl_ctx = ssl.create_default_context()
        try:
            self._ssl_ctx.keylog_filename = None
        except Exception:
            pass
        self._lock = threading.Lock()
        self._idle: dict[tuple[str, int], deque[tuple[http.client.HTTPSConnection, float]]] = {}
        self._closed = False

    def _borrow(
        self,
        host: str,
        port: int,
        timeout: float,
        timing_sink: Optional[dict[str, Any]],
    ) -> tuple[http.client.HTTPSConnection, bool]:
        key = (host, port)
        now = time.monotonic()
        with self._lock:
            q = self._idle.get(key)
            while q:
                conn, ts = q.pop()
                if (now - ts) > self._idle_ttl or conn.sock is None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    continue
                conn.timeout = timeout
                try:
                    conn.sock.settimeout(timeout)
                except OSError:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    continue
                return conn, True
        conn = open_https_connection(
            host,
            port,
            self.proxy,
            timeout=timeout,
            ssl_context=self._ssl_ctx,
            timing_sink=timing_sink,
        )
        return conn, False

    def _return(self, key: tuple[str, int], conn: http.client.HTTPSConnection, reusable: bool) -> None:
        if not reusable or self._closed or conn.sock is None:
            try:
                conn.close()
            except Exception:
                pass
            return
        now = time.monotonic()
        with self._lock:
            if self._closed:
                try:
                    conn.close()
                except Exception:
                    pass
                return
            q = self._idle.setdefault(key, deque())
            while len(q) >= self._max_idle:
                old, _ = q.popleft()
                try:
                    old.close()
                except Exception:
                    pass
            q.append((conn, now))

    def close(self) -> None:
        with self._lock:
            self._closed = True
            items = list(self._idle.values())
            self._idle.clear()
        for q in items:
            while q:
                conn, _ = q.popleft()
                try:
                    conn.close()
                except Exception:
                    pass

    def _check_url(self, url: str) -> tuple[str, int, str]:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme.lower() != "https":
            raise HostBlockedError(f"仅允许 HTTPS 请求，已拒绝: {parsed.scheme!r}")
        host = (parsed.hostname or "").strip().lower()
        if not host or not is_host_allowed(host, self.allowed_hosts):
            raise HostBlockedError(f"目标域名不在白名单内，已拦截: {host!r}")
        port = int(parsed.port or 443)
        if port != 443:
            raise HostBlockedError(f"仅允许标准 HTTPS 443 端口，已拦截端口: {port}")
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        return host, port, path

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Optional[Mapping[str, str]] = None,
        body: Optional[bytes] = None,
        timeout: Optional[float] = None,
        follow_redirects: bool = True,
        max_redirects: int = 5,
        stream: bool = False,
        max_bytes: int = 16 * 1024 * 1024,
        fresh_conn: bool = False,
    ) -> PoolResponse | StreamResponse:
        m_upper = str(method or "GET").strip().upper()
        eff_timeout = float(timeout) if (timeout is not None and float(timeout) > 0) else self.timeout
        cur_url = str(url)
        cur_headers: dict[str, str] = {str(k): str(v) for k, v in (headers or {}).items()}
        cur_headers.setdefault("User-Agent", "hub115-gdrive/1.0")
        cur_headers.setdefault("Connection", "keep-alive")
        if stream:
            cur_headers.setdefault("Accept-Encoding", "identity")
        else:
            cur_headers.setdefault("Accept-Encoding", "gzip")
        cur_body = body
        timing: dict[str, float] = {}
        orig_parsed = urllib.parse.urlsplit(cur_url)
        orig_origin = ((orig_parsed.hostname or "").strip().lower(), int(orig_parsed.port or 443))

        for _hop in range(max(0, int(max_redirects)) + 1):
            host, port, path = self._check_url(cur_url)
            key = (host, port)

            # 对复用连接遇到陈旧断连允许透明重连一次；任何异常均关闭底层连接防 FD 泄漏
            last_exc: Optional[Exception] = None
            for attempt in range(2):
                if fresh_conn and attempt == 0:
                    conn = open_https_connection(
                        host,
                        port,
                        self.proxy,
                        timeout=eff_timeout,
                        ssl_context=self._ssl_ctx,
                        timing_sink=timing,
                    )
                    reused = False
                else:
                    conn, reused = self._borrow(host, port, eff_timeout, timing)

                req_hdrs = dict(cur_headers)
                if cur_body is not None and "Content-Length" not in req_hdrs:
                    req_hdrs["Content-Length"] = str(len(cur_body))
                try:
                    conn.request(m_upper, path, body=cur_body, headers=req_hdrs)
                    raw_resp = conn.getresponse()
                    break
                except ProxyError:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    raise
                except (
                    http.client.RemoteDisconnected,
                    http.client.BadStatusLine,
                    http.client.CannotSendRequest,
                    BrokenPipeError,
                    ConnectionResetError,
                ) as exc:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    last_exc = exc
                    if reused and attempt == 0:
                        continue
                    raise ProxyError(f"请求 {host} 连接中断: {exc}", stage="api") from exc
                except (http.client.HTTPException, OSError) as exc:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    raise ProxyError(f"请求 {host} 协议/网络错误: {exc}", stage="api") from exc
                except BaseException:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    raise
            else:
                raise ProxyError(f"请求 {host} 失败: {last_exc}", stage="api")

            status = int(raw_resp.status)
            resp_hdrs = {k.lower(): v for k, v in raw_resp.getheaders()}

            # 跟随重定向（跨源剥离认证头，仅读尽小型响应体时才允许复用连接）
            if follow_redirects and status in (301, 302, 303, 307, 308):
                loc = resp_hdrs.get("location", "").strip()
                reusable_redir = False
                try:
                    raw_resp.read(65536)
                    rem = getattr(raw_resp, "length", None)
                    drained = raw_resp.isclosed() or (rem == 0)
                    reusable_redir = bool(drained and not getattr(raw_resp, "will_close", True))
                except Exception:
                    reusable_redir = False
                self._return(key, conn, reusable_redir)
                if not loc:
                    if stream:
                        raise ProxyError(f"收到 HTTP {status} 但缺少 Location 头", stage="api")
                    return PoolResponse(status=status, headers=resp_hdrs, body=b"", url=cur_url, timing=timing)
                next_url = urllib.parse.urljoin(cur_url, loc)
                np = urllib.parse.urlsplit(next_url)
                next_origin = ((np.hostname or "").strip().lower(), int(np.port or 443))
                if next_origin != orig_origin:
                    cur_headers = {
                        k: v
                        for k, v in cur_headers.items()
                        if k.lower() not in ("authorization", "cookie")
                    }
                if status == 303 and m_upper not in ("GET", "HEAD"):
                    m_upper = "GET"
                    cur_body = None
                cur_url = next_url
                continue

            if stream:
                def _release(reusable: bool, _k=key, _c=conn) -> None:
                    self._return(_k, _c, reusable)

                return StreamResponse(
                    status=status,
                    headers=resp_hdrs,
                    url=cur_url,
                    raw_resp=raw_resp,
                    release_fn=_release,
                    timing=timing,
                )

            # 非流式：带上限读全响应体
            chunks: list[bytes] = []
            total_read = 0
            cap = max(1024, int(max_bytes))
            reusable = True
            try:
                while True:
                    chunk = raw_resp.read(65536)
                    if not chunk:
                        break
                    total_read += len(chunk)
                    if total_read > cap:
                        reusable = False
                        raw_resp.close()
                        raise ProxyError(f"响应体超过安全上限 ({cap} 字节)", stage="api")
                    chunks.append(chunk)
                if getattr(raw_resp, "will_close", True):
                    reusable = False
            except ProxyError:
                self._return(key, conn, False)
                raise
            except Exception as exc:
                self._return(key, conn, False)
                raise ProxyError(f"读取响应体失败 ({host}): {exc}", stage="api") from exc
            self._return(key, conn, reusable)
            raw_body = b"".join(chunks)
            if resp_hdrs.get("content-encoding", "").strip().lower() == "gzip" and raw_body:
                try:
                    dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
                    raw_body = dec.decompress(raw_body, cap + 1)
                    if len(raw_body) > cap or dec.unconsumed_tail:
                        raise ProxyError(f"Gzip 解压响应超过安全上限 ({cap} 字节)", stage="api")
                    tail = dec.flush()
                    if tail:
                        if len(raw_body) + len(tail) > cap:
                            raise ProxyError(f"Gzip 解压响应超过安全上限 ({cap} 字节)", stage="api")
                        raw_body += tail
                except ProxyError:
                    raise
                except zlib.error as exc:
                    raise ProxyError(f"Gzip 响应解压失败 ({host}): {exc}", stage="api") from exc
            return PoolResponse(
                status=status,
                headers=resp_hdrs,
                body=raw_body,
                url=cur_url,
                timing=timing,
            )

        raise ProxyError(f"重定向次数超过上限 ({max_redirects})", stage="api")


__all__ = [
    "DEFAULT_GOOGLE_ALLOWED_HOSTS",
    "HostBlockedError",
    "PoolResponse",
    "StreamResponse",
    "ProxiedPool",
    "is_host_allowed",
]
