# -*- coding: utf-8 -*-
"""
媒体整理纯 Python 标准库 HTTPS 客户端（替代 requests，保持 hub115 零第三方依赖）。

特性：
  - 每线程按 (host, port, proxy_key) 维护 HTTP/1.1 Keep-Alive 连接（适配 TMDB 多线程并发）；
  - 复用 hub115.clouds.net.proxy.open_https_connection 支持 direct / HTTP CONNECT / SOCKS5 代理；
  - 当未显式传入 proxy 时，兼容环境变量 HTTP_PROXY / HTTPS_PROXY / NO_PROXY（与 requests 默认一致）；
  - 4xx / 5xx 状态码返回 HttpResponse 对象而不抛出异常，100% 保持上游 online_api 状态分支口径；
  - 自动处理 Accept-Encoding: gzip 解压（带 32 MiB 解压上限防内存炸弹）；
  - URL / 异常脱敏：绝不在日志或错误消息中暴露 api_key / apikey / Bearer / 代理密码。
"""

from __future__ import annotations

import email.utils
import gzip
import http.client
import json
import re
import socket
import ssl
import threading
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

from ..clouds.net.proxy import ProxyError, ProxySpec, open_https_connection

_MAX_RESP_BYTES = 32 * 1024 * 1024  # 32 MiB 硬上限
_SECRET_QS_RE = re.compile(r"(?i)([?&](?:api_key|apikey|token|access_token)=)[^&\s]+")
_PROXY_AUTH_RE = re.compile(r"(?i)([a-z][a-z0-9+.-]*://)([^/@\s]+)@")


class HttpError(RuntimeError):
    """网络层 / 连接 / TLS / 代理 / 解压异常（对应 requests.RequestException）。"""


def mask_url_secrets(raw: str) -> str:
    s = str(raw or "")
    s = _SECRET_QS_RE.sub(r"\1***", s)
    s = _PROXY_AUTH_RE.sub(r"\1***@", s)
    return s


def parse_proxy_url(raw: str) -> ProxySpec:
    """将 http://[user:pass@]host:port 或 socks5://... 解析为校验过的 ProxySpec。"""
    s = str(raw or "").strip()
    if not s:
        return ProxySpec(type="direct").validate()
    if "://" not in s:
        s = "http://" + s
    u = urllib.parse.urlsplit(s)
    scheme = (u.scheme or "").lower()
    if scheme in ("socks5h", "socks5"):
        ptype = "socks5"
    elif scheme == "http":
        ptype = "http"
    elif scheme == "https":
        ptype = "https"
    else:
        raise ProxyError(f"不支持的代理协议: {scheme!r}（请使用 http:// 或 socks5://）", stage="config")
    host = u.hostname or ""
    port = u.port or (1080 if ptype == "socks5" else 8080)
    user = urllib.parse.unquote(u.username) if u.username else ""
    pwd = urllib.parse.unquote(u.password) if u.password else ""
    return ProxySpec(type=ptype, host=host, port=port, user=user, password=pwd).validate()


def proxy_safe_info(raw: str) -> dict[str, Any]:
    """返回脱敏后的代理摘要（绝不回显用户名和密码）。"""
    s = str(raw or "").strip()
    if not s:
        return {"enabled": False, "scheme": "", "host": "", "port": 0, "auth_set": False, "display": ""}
    try:
        spec = parse_proxy_url(s)
        if spec.type == "direct":
            return {"enabled": False, "scheme": "", "host": "", "port": 0, "auth_set": False, "display": ""}
        return {
            "enabled": True,
            "scheme": spec.type,
            "host": spec.host,
            "port": spec.port,
            "auth_set": spec.has_auth,
            "display": spec.safe_summary(),
        }
    except Exception:
        return {"enabled": True, "scheme": "", "host": "", "port": 0, "auth_set": False, "display": "invalid"}


def parse_retry_after(raw: Any, default: float = 2.0, *, min_sec: float = 1.0, max_sec: float = 15.0) -> float:
    """兼容秒数与 HTTP-date 两种 Retry-After 头格式。"""
    if raw in (None, ""):
        return default
    s = str(raw).strip()
    try:
        val = float(s)
        return min(max(val, min_sec), max_sec)
    except (TypeError, ValueError):
        pass
    try:
        dt = email.utils.parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return min(max(delta, min_sec), max_sec)
    except Exception:
        return default


def _env_proxy_for_host(scheme: str, host: str) -> ProxySpec:
    """无显式代理时检查环境变量 HTTP(S)_PROXY 与 NO_PROXY。"""
    try:
        if urllib.request.proxy_bypass(host):
            return ProxySpec(type="direct")
    except Exception:
        pass
    proxies = urllib.request.getproxies() or {}
    raw = proxies.get(scheme) or proxies.get("https") or proxies.get("http") or ""
    if not raw:
        return ProxySpec(type="direct")
    try:
        return parse_proxy_url(raw)
    except Exception:
        return ProxySpec(type="direct")


def _read_bounded(resp: http.client.HTTPResponse, max_bytes: int = _MAX_RESP_BYTES) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = resp.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HttpError(f"响应体超过上限 ({max_bytes} bytes)")
        chunks.append(chunk)
    return b"".join(chunks)


def _decompress_bounded(raw: bytes, encoding: str, max_bytes: int = _MAX_RESP_BYTES) -> bytes:
    enc = (encoding or "").strip().lower()
    if not enc or enc == "identity":
        return raw
    if enc not in ("gzip", "deflate"):
        return raw

    def _run_dec(wbits: int) -> bytes:
        dec = zlib.decompressobj(wbits)
        out = bytearray()
        view = memoryview(raw)
        step = 65536
        for i in range(0, len(view), step):
            buf = view[i : i + step].tobytes()
            while buf:
                rem = max_bytes - len(out) + 1
                part = dec.decompress(buf, rem)
                out.extend(part)
                if len(out) > max_bytes:
                    raise HttpError(f"解压后响应体超过上限 ({max_bytes} bytes)")
                buf = dec.unconsumed_tail
        while True:
            rem = max_bytes - len(out) + 1
            tail = dec.flush(rem)
            if not tail:
                break
            out.extend(tail)
            if len(out) > max_bytes:
                raise HttpError(f"解压后响应体超过上限 ({max_bytes} bytes)")
        return bytes(out)

    try:
        return _run_dec(16 + zlib.MAX_WBITS if enc == "gzip" else zlib.MAX_WBITS)
    except zlib.error as exc:
        if enc == "deflate":
            try:
                return _run_dec(-zlib.MAX_WBITS)
            except zlib.error:
                pass
        raise HttpError(f"响应解压失败: {exc}") from exc


class _CaseInsensitiveHeaders(dict):
    """兼容 requests.structures.CaseInsensitiveDict 的轻量响应头容器。"""

    def __init__(self, pairs: list[tuple[str, str]]):
        super().__init__()
        self._lower: dict[str, str] = {}
        for k, v in pairs:
            self[k] = v
            self._lower[k.lower()] = v

    def get(self, key: str, default: Any = None) -> Any:
        return self._lower.get(str(key).lower(), default)

    def __getitem__(self, key: str) -> str:
        kl = str(key).lower()
        if kl in self._lower:
            return self._lower[kl]
        raise KeyError(key)

    def __contains__(self, key: object) -> bool:
        return str(key).lower() in self._lower


@dataclass
class HttpResponse:
    status_code: int
    headers: _CaseInsensitiveHeaders
    content: bytes
    url: str = ""

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")

    def json(self) -> Any:
        try:
            return json.loads(self.content.decode("utf-8"))
        except Exception as exc:
            raise HttpError(f"JSON 解析失败: {exc}") from exc

    def raise_for_status(self) -> None:
        if 400 <= self.status_code < 600:
            raise HttpError(f"HTTP {self.status_code} ({mask_url_secrets(self.url)})")


class HttpSession:
    """线程隔离的轻量 HTTP/HTTPS Keep-Alive 会话，API 兼容 requests.Session 的 get/post/headers。"""

    def __init__(self, proxy: str = "", default_headers: Optional[Mapping[str, str]] = None):
        self.headers: dict[str, str] = {
            "Accept-Encoding": "gzip, deflate",
            "Connection": "keep-alive",
            "User-Agent": "hub115-tidy/1.0",
        }
        if default_headers:
            self.headers.update(default_headers)
        try:
            self._explicit_proxy: Optional[ProxySpec] = parse_proxy_url(proxy) if str(proxy or "").strip() else None
        except ProxyError as exc:
            raise HttpError(f"代理配置非法: {exc}") from exc
        self._ssl_ctx = ssl.create_default_context()
        self._local = threading.local()
        self._conns_lock = threading.Lock()
        self._all_conns: set[http.client.HTTPConnection] = set()

    def close(self) -> None:
        with self._conns_lock:
            for c in list(self._all_conns):
                try:
                    c.close()
                except Exception:
                    pass
            self._all_conns.clear()

    def _drop_conn(self, pool: dict[Any, http.client.HTTPConnection], pkey: Any, conn: http.client.HTTPConnection) -> None:
        pool.pop(pkey, None)
        with self._conns_lock:
            self._all_conns.discard(conn)
        try:
            conn.close()
        except Exception:
            pass

    def _pool(self) -> dict[tuple[str, str, int, str], http.client.HTTPConnection]:
        p = getattr(self._local, "conns", None)
        if p is None:
            p = {}
            self._local.conns = p
        return p

    def _open_conn(self, scheme: str, host: str, port: int, proxy: ProxySpec, timeout: float) -> http.client.HTTPConnection:
        if scheme == "https":
            conn = open_https_connection(host, port, proxy, timeout=timeout, ssl_context=self._ssl_ctx)
        elif scheme == "http":
            if proxy.type == "direct":
                conn = http.client.HTTPConnection(host, port, timeout=timeout)
            elif proxy.type == "http":
                conn = http.client.HTTPConnection(proxy.host, proxy.port, timeout=timeout)
            else:
                raise HttpError(f"HTTP 明文暂不支持 {proxy.type} 代理")
        else:
            raise HttpError(f"不支持的 URL 协议: {scheme}")
        with self._conns_lock:
            self._all_conns.add(conn)
        return conn

    def request(
        self,
        method: str,
        url: str,
        *,
        params: Optional[Mapping[str, Any]] = None,
        data: Optional[Mapping[str, Any] | bytes | str] = None,
        headers: Optional[Mapping[str, str]] = None,
        timeout: float = 20.0,
    ) -> HttpResponse:
        u = urllib.parse.urlsplit(url)
        scheme = (u.scheme or "https").lower()
        host = u.hostname or ""
        if not host:
            raise HttpError(f"无效 URL: {mask_url_secrets(url)}")
        port = u.port or (443 if scheme == "https" else 80)

        qs_pairs = urllib.parse.parse_qsl(u.query, keep_blank_values=True)
        if params:
            for k, v in params.items():
                if v is None:
                    continue
                if isinstance(v, (list, tuple)):
                    for item in v:
                        qs_pairs.append((str(k), str(item)))
                else:
                    qs_pairs.append((str(k), str(v)))
        query = urllib.parse.urlencode(qs_pairs)
        target_path = u.path or "/"
        if query:
            target_path = f"{target_path}?{query}"

        req_headers = dict(self.headers)
        if headers:
            req_headers.update(headers)
        body: Optional[bytes] = None
        if data is not None:
            if isinstance(data, Mapping):
                body = urllib.parse.urlencode(list(data.items()), doseq=True).encode("utf-8")
                req_headers.setdefault("Content-Type", "application/x-www-form-urlencoded; charset=utf-8")
            elif isinstance(data, str):
                body = data.encode("utf-8")
            else:
                body = bytes(data)

        proxy = self._explicit_proxy if self._explicit_proxy is not None else _env_proxy_for_host(scheme, host)
        req_target = target_path
        if scheme == "http" and proxy.type == "http":
            req_target = urllib.parse.urlunsplit((scheme, u.netloc, u.path or "/", query, ""))
            if proxy.has_auth:
                import base64

                cred = base64.b64encode(f"{proxy.user}:{proxy.password}".encode("utf-8")).decode("ascii")
                req_headers["Proxy-Authorization"] = f"Basic {cred}"

        pool = self._pool()
        pkey = (scheme, host, port, proxy.safe_summary())

        # 对断开的 keep-alive 连接自动透明重连 1 次（仅限非超时的陈旧连接断开，不盲目重发超时 POST）
        meth_up = method.upper()
        for attempt in range(2):
            reused = pkey in pool
            conn = pool.get(pkey)
            if conn is None:
                try:
                    conn = self._open_conn(scheme, host, port, proxy, timeout)
                except (ProxyError, OSError, ssl.SSLError, http.client.HTTPException) as exc:
                    raise HttpError(f"连接失败 ({host}): {mask_url_secrets(str(exc))}") from exc
                pool[pkey] = conn
            else:
                conn.timeout = timeout
                if getattr(conn, "sock", None) is not None:
                    try:
                        conn.sock.settimeout(timeout)
                    except OSError:
                        pass

            try:
                conn.request(meth_up, req_target, body=body, headers=req_headers)
                resp = conn.getresponse()
                raw = _read_bounded(resp)
                hdrs = _CaseInsensitiveHeaders(resp.getheaders())
                status = int(resp.status)
                will_close = bool(resp.will_close) or (hdrs.get("connection", "").lower() == "close")
                if will_close:
                    self._drop_conn(pool, pkey, conn)
                content = _decompress_bounded(raw, hdrs.get("content-encoding", ""))
                return HttpResponse(status_code=status, headers=hdrs, content=content, url=mask_url_secrets(url))
            except HttpError:
                self._drop_conn(pool, pkey, conn)
                raise
            except (TimeoutError, socket.timeout) as exc:
                self._drop_conn(pool, pkey, conn)
                raise HttpError(f"请求超时 ({host}): {mask_url_secrets(str(exc))}") from exc
            except (ProxyError, OSError, ssl.SSLError, http.client.HTTPException) as exc:
                self._drop_conn(pool, pkey, conn)
                if reused and attempt == 0 and meth_up in ("GET", "HEAD"):
                    continue
                raise HttpError(f"请求失败 ({host}): {mask_url_secrets(str(exc))}") from exc

        raise HttpError(f"请求失败 ({host})")

    def get(
        self,
        url: str,
        *,
        params: Optional[Mapping[str, Any]] = None,
        headers: Optional[Mapping[str, str]] = None,
        timeout: float = 20.0,
    ) -> HttpResponse:
        return self.request("GET", url, params=params, headers=headers, timeout=timeout)

    def post(
        self,
        url: str,
        *,
        params: Optional[Mapping[str, Any]] = None,
        data: Optional[Mapping[str, Any] | bytes | str] = None,
        headers: Optional[Mapping[str, str]] = None,
        timeout: float = 20.0,
    ) -> HttpResponse:
        return self.request("POST", url, params=params, data=data, headers=headers, timeout=timeout)


__all__ = [
    "HttpError",
    "HttpResponse",
    "HttpSession",
    "mask_url_secrets",
    "parse_proxy_url",
    "parse_retry_after",
    "proxy_safe_info",
]
