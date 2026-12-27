# -*- coding: utf-8 -*-
"""
hub115 Phase 2 Emby 反向代理 + 播放路由 + /hub/ 用户中心（100% 纯 Python 标准库）。

核心能力：
  - 全流式 HTTP 反向代理（透传 Emby 全部 API / 图片 / 字幕 / 静态资源 / 本地盘直通）；
  - 原始 TCP 双向 WebSocket 隧道（/embywebsocket 零损透传）；
  - 精准拦截并改写 PlaybackInfo（强制走代理 DirectStream，兼容 Infuse/SenPlayer/VidHub/Emby 全端/外置播放器/Web）；
  - 实时按流请求精准 User-Agent 走 PlaybackRouter 返回 302 CDN 直链（含 Referrer-Policy: no-referrer 与 CORS）；
  - 拦截 /Users/AuthenticateByName 为用户密封账号自动签发新设备 Token 封装；
  - 拦截 /Sessions/Playing/Stopped 即时释放并发槽；
  - 挂载 /hub/ 与 /hub/invite/{token} 用户自助中心；
  - 暴露仅限回环地址访问的 /_internal/* 内部控制接口，供管理面板（8115）实时读写缓存/会话/账号与重载。
"""

from __future__ import annotations

import collections
import hmac
import http.client
import http.server
import json
import re
import select
import selectors
import signal
import socket
import ssl
import sys
import threading
import time
import urllib.parse
from logging import Logger
from typing import Any, Optional

from .. import __version__
from ..core.config import HubConfig, load_config
from ..core.db import connect
from ..gateway.stats import GatewayStats
from ..playback import (
    AccountManager,
    NegativeCache,
    PlaybackRouter,
    RapidTransferEngine,
    SessionTracker,
    SlidingLinkCache,
)
from ..vault import Vault
from .emby import EmbyBridge, extract_auth_user_hint, extract_emby_token, guess_video_mime, is_valid_emby_guid
from .portal import PortalService
from .security import (
    STRIPPED_PROXY_HEADERS,
    check_login_username,
    inspect_emby_request,
    is_trusted_proxy_peer,
    resolve_client_ip,
    sanitize_log_value,
    split_request_target,
)

_HOP_BY_HOP = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
})

_INTERNAL_PROXY_HEADERS = frozenset({
    "x-forwarded-for",
    "forwarded",
    "x-real-ip",
    "cf-connecting-ip",
})

_RE_PLAYBACK_INFO = re.compile(r"^(?:/emby)*/Items/([^/]+)/PlaybackInfo/?$", re.I)
_RE_STREAM_VIDEO = re.compile(r"^(?:/emby)*/Videos/([^/]+)/(?:stream(?:\.[^/?]+)?|original(?:\.[^/?]+)?)$", re.I)
_RE_STREAM_DOWNLOAD = re.compile(r"^(?:/emby)*/Items/([^/]+)/Download/?$", re.I)
_RE_STREAM_AUDIO = re.compile(r"^(?:/emby)*/Audio/([^/]+)/(?:universal(?:\.[^/?]+)?|stream(?:\.[^/?]+)?)$", re.I)
_RE_AUTH_BY_NAME = re.compile(r"^(?:/emby)*/Users/AuthenticateByName/?$", re.I)
_RE_PLAY_STOPPED = re.compile(r"^(?:/emby)*/Sessions/Playing/Stopped/?$", re.I)
_RE_PLAY_PROGRESS = re.compile(r"^(?:/emby)*/Sessions/Playing/Progress/?$", re.I)
_RE_DIGIT_SEARCH_NON_MEDIA_EP = re.compile(
    r"^(?:/emby)*/(?:Persons|Studios|Genres|MusicGenres|Artists|Artists/AlbumArtists|Tags)/?$",
    re.I,
)
_RE_ITEMS_SEARCH_EP = re.compile(r"^(?:/emby)*(?:/Users/[^/]+)?/Items/?$", re.I)
_NON_TMDB_SEARCH_ITEM_TYPES = frozenset({
    "person",
    "episode",
    "audio",
    "musicalbum",
    "musicartist",
    "musicgenre",
    "studio",
    "genre",
    "tag",
    "channel",
    "tvchannel",
    "program",
    "livetvprogram",
    "book",
    "game",
    "gamesystem",
    "trailer",
})


def _optimize_digit_search(
    path: str,
    raw_query: str,
    query: dict[str, list[str]],
) -> tuple[bool, Optional[str]]:
    """纯数字 TMDB ID 搜索快通路。

    返回 (short_circuit, rewritten_target):
      - short_circuit=True: 非影视实体或纯非影视类型查询，直接 1ms 返回空结果；
      - rewritten_target!=None: 混合 IncludeItemTypes（如 TopResults）剔除 Person/Episode/Audio 等慢类型后透传；
      - (False, None): 非纯数字搜索或纯电影/剧集查询，原样透传。
    """
    term = ""
    include_types_raw: list[str] = []
    for k, vals in query.items():
        kl = k.lower()
        if kl == "searchterm" and vals:
            term = str(vals[0]).strip()
        elif kl == "includeitemtypes" and vals:
            include_types_raw.extend(str(v) for v in vals)
    if len(term) < 2 or not term.isascii() or not term.isdigit():
        return False, None
    if _RE_DIGIT_SEARCH_NON_MEDIA_EP.match(path):
        return True, None
    if _RE_ITEMS_SEARCH_EP.match(path) and include_types_raw:
        orig_types = [t.strip() for raw in include_types_raw for t in raw.split(",") if t.strip()]
        if orig_types:
            kept = [t for t in orig_types if t.lower() not in _NON_TMDB_SEARCH_ITEM_TYPES]
            if not kept:
                return True, None
            if len(kept) < len(orig_types) and raw_query:
                pairs = urllib.parse.parse_qsl(raw_query, keep_blank_values=True)
                new_pairs: list[tuple[str, str]] = []
                replaced = False
                for pk, pv in pairs:
                    if pk.lower() == "includeitemtypes":
                        if not replaced:
                            new_pairs.append((pk, ",".join(kept)))
                            replaced = True
                    else:
                        new_pairs.append((pk, pv))
                rewritten_q = urllib.parse.urlencode(new_pairs, doseq=True)
                return False, f"{path}?{rewritten_q}" if rewritten_q else path
    return False, None


class _EmbyConnPool:
    """纯标准库线程安全上游 Emby (:8096) HTTP/HTTPS Keep-Alive 连接池，消除每次反代新建 TCP 与 TIME_WAIT。"""

    def __init__(self, *, max_idle: int = 16, idle_ttl: float = 30.0):
        self._lock = threading.Lock()
        self._idle: dict[tuple[str, str, int], collections.deque[tuple[http.client.HTTPConnection, float]]] = {}
        self._max_idle = max(2, int(max_idle))
        self._idle_ttl = max(5.0, float(idle_ttl))
        self._ssl_ctx = ssl.create_default_context()

    @staticmethod
    def _is_dead(conn: http.client.HTTPConnection) -> bool:
        sock = getattr(conn, "sock", None)
        if sock is None:
            return True
        try:
            r, _, _ = select.select([sock], [], [], 0.0)
            return bool(r)
        except Exception:
            return True

    def _new(self, scheme: str, host: str, port: int, timeout: float) -> http.client.HTTPConnection:
        if scheme == "https":
            return http.client.HTTPSConnection(host, port, timeout=timeout, context=self._ssl_ctx)
        return http.client.HTTPConnection(host, port, timeout=timeout)

    def acquire(self, emby_url: str, timeout: float = 30.0) -> tuple[http.client.HTTPConnection, tuple[str, str, int], bool]:
        u = urllib.parse.urlsplit(emby_url)
        scheme = (u.scheme or "http").lower()
        host = u.hostname or "127.0.0.1"
        port = int(u.port or (443 if scheme == "https" else 80))
        key = (scheme, host, port)
        now = time.monotonic()
        with self._lock:
            dq = self._idle.get(key)
            while dq:
                conn, ts = dq.pop()
                if (now - ts) < self._idle_ttl and not self._is_dead(conn):
                    try:
                        conn.timeout = timeout
                        if conn.sock is not None:
                            conn.sock.settimeout(timeout)
                        return conn, key, True
                    except Exception:
                        pass
                try:
                    conn.close()
                except Exception:
                    pass
        return self._new(scheme, host, port, timeout), key, False

    def release(self, key: tuple[str, str, int], conn: http.client.HTTPConnection, *, reusable: bool) -> None:
        if not reusable:
            try:
                conn.close()
            except Exception:
                pass
            return
        with self._lock:
            dq = self._idle.setdefault(key, collections.deque())
            if len(dq) >= self._max_idle:
                try:
                    conn.close()
                except Exception:
                    pass
            else:
                dq.append((conn, time.monotonic()))

    def close_all(self) -> None:
        with self._lock:
            for dq in self._idle.values():
                while dq:
                    c, _ = dq.pop()
                    try:
                        c.close()
                    except Exception:
                        pass
            self._idle.clear()


class ProxyRuntime:
    def __init__(self, cfg: HubConfig, logger: Logger):
        self.cfg = cfg
        self.log = logger
        self.started_at = time.time()
        # 确保 SQLite 升级至 schema v2
        conn = connect(cfg.db_path, readonly=False)
        conn.close()

        self.vault = Vault(cfg.proxy.vault_key_path)
        self.accounts = AccountManager(cfg, self.vault, logger=logger.info)
        self.link_cache = SlidingLinkCache(
            max_entries=cfg.proxy.link_cache_max,
            ttl_seconds=float(cfg.proxy.link_cache_ttl),
        )
        self.neg_cache = NegativeCache(ttl_seconds=float(cfg.proxy.negative_cache_ttl))
        self.sessions = SessionTracker()
        self.stats = GatewayStats(cfg.db_path.parent / "proxy_stats.json")
        self.transfer = RapidTransferEngine(cfg, self.accounts, self.neg_cache, logger=logger.info)
        self.router = PlaybackRouter(
            cfg,
            self.accounts,
            self.transfer,
            self.link_cache,
            self.neg_cache,
            self.sessions,
            self.stats,
            logger=logger.info,
        )
        self.emby = EmbyBridge(cfg, self.vault)
        self.portal = PortalService(cfg, self.vault, self.accounts, self.sessions, self.emby, logger=logger.info)
        self.emby_pool = _EmbyConnPool(max_idle=16, idle_ttl=30.0)

    def reload_config(self) -> None:
        fresh = load_config(self.cfg.config_path)
        self.cfg = fresh
        self.accounts.cfg = fresh
        self.transfer.cfg = fresh
        self.router.cfg = fresh
        self.emby.cfg = fresh
        self.portal.cfg = fresh
        self.link_cache.ttl_seconds = float(fresh.proxy.link_cache_ttl)
        self.neg_cache.ttl_seconds = float(fresh.proxy.negative_cache_ttl)
        self.router.reload_ua_bans()
        self.router.invalidate_policy_cache()
        self.accounts.invalidate_account_cache()
        self.log.info("[hub115-proxy] 已重载配置 (require_relay=%s, ttl=%ss)", fresh.proxy.require_relay, fresh.proxy.link_cache_ttl)

    def close(self) -> None:
        try:
            self.router.close()
        except Exception:
            pass
        try:
            self.stats.close()
        except Exception:
            pass
        try:
            self.accounts.close_all()
        except Exception:
            pass
        try:
            self.transfer.close()
        except Exception:
            pass
        try:
            self.emby_pool.close_all()
        except Exception:
            pass


_WS_IDLE_TIMEOUT = 600.0
_WS_WRITE_TIMEOUT = 30.0
_WS_SELECT_POLL = 30.0


def _enable_tcp_keepalive(sock: Any) -> None:
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except OSError:
        return
    for opt_name, val in (("TCP_KEEPIDLE", 60), ("TCP_KEEPINTVL", 15), ("TCP_KEEPCNT", 4)):
        opt = getattr(socket, opt_name, None)
        if opt is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, opt, val)
            except OSError:
                pass


class _ProxyServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 256

    def __init__(self, server_address: Any, RequestHandlerClass: Any) -> None:
        self._conn_sem = threading.BoundedSemaphore(256)
        super().__init__(server_address, RequestHandlerClass)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._conn_sem.acquire(blocking=False):
            try:
                self.shutdown_request(request)
            except Exception:
                pass
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._conn_sem.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._conn_sem.release()

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def _make_handler(rt: ProxyRuntime) -> type[http.server.BaseHTTPRequestHandler]:
    class Hub115ProxyHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = f"hub115-proxy/{__version__}"
        timeout = 30.0

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _is_trusted_proxy_peer(self) -> bool:
            ip = str(self.client_address[0] if self.client_address else "")
            return is_trusted_proxy_peer(ip)

        def _client_ip(self) -> str:
            peer = str(self.client_address[0] if self.client_address else "")
            return resolve_client_ip(peer, self.headers, trusted=self._is_trusted_proxy_peer())

        def _is_loopback(self) -> bool:
            ip = str(self.client_address[0] if self.client_address else "")
            return ip in ("127.0.0.1", "::1") or ip.startswith("::ffff:127.")

        def _is_internal_authed(self) -> bool:
            # 拒绝经由外部反代转发进来的 /_internal/* 请求，强制校验派生内部共享令牌
            if any(k.lower() in _INTERNAL_PROXY_HEADERS for k in self.headers):
                return False
            tok = str(self.headers.get("X-Hub115-Internal") or "").strip()
            expected = str(rt.vault.internal_token or "").strip()
            return bool(tok and expected and hmac.compare_digest(tok, expected))

        def _read_body(self, max_bytes: int = 32 * 1024 * 1024) -> bytes:
            te = (self.headers.get("Transfer-Encoding") or "").lower()
            if "chunked" in te:
                out = bytearray()
                while True:
                    line = self.rfile.readline(1024)
                    if not line:
                        break
                    size_s = line.split(b";", 1)[0].strip()
                    n = int(size_s, 16)
                    if n == 0:
                        self.rfile.readline(1024)
                        break
                    if len(out) + n > max_bytes:
                        raise ValueError("chunked body too large")
                    out.extend(self.rfile.read(n))
                    self.rfile.read(2)
                return bytes(out)
            cl = int(self.headers.get("Content-Length") or 0)
            if cl <= 0:
                return b""
            if cl > max_bytes:
                raise ValueError("request body too large")
            return self.rfile.read(cl)

        def _send_bytes(
            self,
            code: int,
            data: bytes,
            ctype: str,
            *,
            extra: Optional[dict[str, str]] = None,
            head_only: bool = False,
        ) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if not head_only and data:
                self.wfile.write(data)

        def _send_json(self, code: int, obj: Any, *, head_only: bool = False) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send_bytes(code, raw, "application/json; charset=utf-8", extra={"Cache-Control": "no-store"}, head_only=head_only)

        def _reject_security(self, rule: str, reason: str, *, status: int = 400) -> None:
            peer = str(self.client_address[0] if self.client_address else "")
            rt.log.warning(
                "[hub115-security] 拦截非法请求 rule=%s method=%s peer=%s path=%s reason=%s",
                sanitize_log_value(rule, 48),
                sanitize_log_value(self.command, 16),
                sanitize_log_value(peer, 64),
                sanitize_log_value(self.path or "/", 160),
                sanitize_log_value(reason, 120),
            )
            self.close_connection = True
            self._send_bytes(
                status,
                b"Bad Request\n",
                "text/plain; charset=utf-8",
                extra={"Cache-Control": "no-store", "Connection": "close"},
                head_only=(self.command == "HEAD"),
            )

        # ------------------------------------------------------------ 入口分发
        def _dispatch(self) -> None:
            try:
                raw_target = self.path or "/"
                path, raw_query = split_request_target(raw_target)
                query = urllib.parse.parse_qs(raw_query, keep_blank_values=True)

                # 1. 健康检查
                if path in ("/hub115/health", "/_hub115_health"):
                    self._send_json(
                        200,
                        {
                            "status": "ok",
                            "version": __version__,
                            "uptime": int(time.time() - rt.started_at),
                            "cached_links": len(rt.link_cache),
                            "active_sessions": len(rt.sessions.list_active()),
                        },
                        head_only=(self.command == "HEAD"),
                    )
                    return

                # 2. 仅限回环的内部控制接口（供管理面板 8115 实时查看/清理缓存、会话、重载配置）
                if path.startswith("/_internal/"):
                    self._handle_internal(path, query)
                    return

                # 3. 用户自助中心（/hub/ 与 /hub/invite/{token}）
                if path == "/hub" or path.startswith("/hub/"):
                    body = self._read_body(2 * 1024 * 1024) if self.command in ("POST", "PUT") else b""
                    hdrs = {k: v for k, v in self.headers.items()}
                    code, ctype, data, extra = rt.portal.handle(
                        method=self.command,
                        path=path,
                        query=query,
                        headers=hdrs,
                        body_bytes=body,
                        client_ip=self._client_ip(),
                    )
                    self._send_bytes(code, data, ctype, extra=extra, head_only=(self.command == "HEAD"))
                    return

                # 4. 上游 Emby 请求安全防护（覆盖全部 HTTP 方法，转发前执行）
                sec = inspect_emby_request(self.command, raw_target, self.headers)
                if sec.blocked:
                    self._reject_security(sec.rule, sec.reason, status=sec.status)
                    return

                auth_body: Optional[bytes] = None
                if sec.check_login_body:
                    cl_raw = (self.headers.get("Content-Length") or "").strip()
                    te_raw = (self.headers.get("Transfer-Encoding") or "").lower()
                    has_body = (
                        self.command in ("POST", "PUT", "PATCH")
                        or (cl_raw.isdigit() and int(cl_raw) > 0)
                        or ("chunked" in te_raw)
                    )
                    auth_body = self._read_body(1024 * 1024) if has_body else b""
                    query_pairs = urllib.parse.parse_qsl(raw_query, keep_blank_values=True) if raw_query else []
                    login_sec = check_login_username(auth_body, query_pairs)
                    if login_sec.blocked:
                        self._reject_security(login_sec.rule, login_sec.reason, status=login_sec.status)
                        return

                # 4.2 WebSocket Upgrade 原始 TCP 透传（/embywebsocket）
                if (self.headers.get("Upgrade") or "").lower() == "websocket":
                    self._tunnel_websocket()
                    return

                # 4.5 被动采集正常 Emby 请求中的 token -> 合法 UserId（零网络开销）
                rt.emby.observe_request(path, self.headers, query)

                # 5. 拦截 Emby 登录：自动为用户密封账号签发新设备令牌封装
                if self.command == "POST" and _RE_AUTH_BY_NAME.match(path):
                    self._handle_emby_login(pre_read_body=auth_body)
                    return

                # 6. 拦截 Emby 停止/进度心跳通知：即时释放或续期会话并发槽
                if self.command == "POST" and _RE_PLAY_STOPPED.match(path):
                    self._handle_play_stopped(query)
                    return
                if self.command == "POST" and _RE_PLAY_PROGRESS.match(path):
                    self._handle_play_progress(query)
                    return

                # 7. 拦截 PlaybackInfo：改写 hub115 STRM MediaSource（全主流播放器兼容核心）
                m_pb = _RE_PLAYBACK_INFO.match(path) if self.command in ("POST", "GET") else None
                if m_pb is not None:
                    self._handle_playback_info(m_pb.group(1), path, query)
                    return

                # 8. 拦截视频/音频/下载流请求 -> 302 播放路由
                if self.command in ("GET", "HEAD"):
                    m_st = _RE_STREAM_VIDEO.match(path) or _RE_STREAM_DOWNLOAD.match(path) or _RE_STREAM_AUDIO.match(path)
                    if m_st is not None:
                        if self._try_handle_stream(m_st.group(1), query):
                            return

                # 8.5 纯数字 TMDB ID 搜索快通路（proxy.fast_digit_search 开启时）：短路演员/分集/音频/工作室等慢查询，并裁剪混合 TopResults
                digit_rewritten_target: Optional[str] = None
                if self.command in ("GET", "HEAD") and rt.cfg.proxy.fast_digit_search:
                    if sec.rewritten_target:
                        eff_path, eff_raw_q = split_request_target(sec.rewritten_target)
                        eff_q = urllib.parse.parse_qs(eff_raw_q, keep_blank_values=True)
                    else:
                        eff_path, eff_raw_q, eff_q = path, raw_query, query
                    sc_empty, digit_rewritten_target = _optimize_digit_search(eff_path, eff_raw_q, eff_q)
                    if sc_empty:
                        self._send_bytes(
                            200,
                            b'{"Items":[],"TotalRecordCount":0,"StartIndex":0}',
                            "application/json; charset=utf-8",
                            extra={"Cache-Control": "no-cache", "Access-Control-Allow-Origin": "*"},
                            head_only=(self.command == "HEAD"),
                        )
                        return

                # 9. 其他一切请求全流式透传给 Emby :8096
                self._passthrough(
                    pre_read_body=auth_body,
                    target_path=(digit_rewritten_target or sec.rewritten_target),
                    strip_blank_device_id=sec.strip_blank_device_id_header,
                )
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as exc:
                safe_path = re.sub(r"(?i)(api_key|x-emby-token|token)=[^&]+", r"\1=***", str(self.path))
                rt.log.warning("[hub115-proxy] %s %s 异常: %s: %s", self.command, safe_path, type(exc).__name__, exc)
                try:
                    self._send_bytes(502, f"hub115 proxy error: {type(exc).__name__}\n".encode("utf-8"), "text/plain; charset=utf-8")
                except Exception:
                    pass

        do_GET = _dispatch
        do_HEAD = _dispatch
        do_POST = _dispatch
        do_PUT = _dispatch
        do_DELETE = _dispatch
        do_OPTIONS = _dispatch
        do_PATCH = _dispatch

        # ------------------------------------------------------------ 内部控制 API（令牌 + 反代拦截）
        def _handle_internal(self, path: str, query: dict[str, list[str]]) -> None:
            if not self._is_internal_authed():
                self._send_json(403, {"ok": False, "error": "forbidden"})
                return
            body = self._read_body(2 * 1024 * 1024) if self.command == "POST" else b""
            data = json.loads(body.decode("utf-8")) if body else {}

            if path == "/_internal/status":
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "version": __version__,
                        "started_at": int(rt.started_at),
                        "uptime": int(time.time() - rt.started_at),
                        "cached_links": len(rt.link_cache),
                        "cache_max": rt.link_cache.max_entries,
                        "cache_ttl": int(rt.link_cache.ttl_seconds),
                        "neg_cached": len(rt.neg_cache.list_entries(1000)),
                        "active_sessions": len(rt.sessions.list_active()),
                        "require_relay": rt.cfg.proxy.require_relay,
                        "default_user_mode": rt.cfg.proxy.default_user_mode,
                        "stats": rt.stats.snapshot(recent_limit=120),
                    },
                )
            elif path == "/_internal/cache":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "links": rt.link_cache.list_entries(300),
                        "negative": rt.neg_cache.list_entries(300),
                    },
                )
            elif path == "/_internal/cache/clear" and self.command == "POST":
                n = rt.link_cache.invalidate(
                    account_key=data.get("account_key") or None,
                    pickcode=data.get("pickcode") or None,
                    ua_fp=data.get("ua_fp") or None,
                )
                self._send_json(200, {"ok": True, "removed": n})
            elif path == "/_internal/negcache/clear" and self.command == "POST":
                n = rt.neg_cache.clear(data.get("key") or None)
                self._send_json(200, {"ok": True, "removed": n})
            elif path == "/_internal/sessions":
                self._send_json(200, {"ok": True, "sessions": rt.sessions.list_active()})
            elif path == "/_internal/sessions/kill" and self.command == "POST":
                killed = rt.sessions.kill_session(str(data.get("session_key") or ""))
                self._send_json(200, {"ok": killed is not None})
            elif path == "/_internal/reload" and self.command == "POST":
                rt.reload_config()
                if data.get("evict_account_id"):
                    rt.accounts.evict_client(int(data["evict_account_id"]))
                if data.get("reset_master"):
                    rt.transfer.reset_master_client()
                self._send_json(200, {"ok": True})
            else:
                self._send_json(404, {"ok": False, "error": "unknown internal api"})

        # ------------------------------------------------------------ 上游 Emby 长连接复用发送
        def _request_emby(
            self,
            method: str,
            req_path: str,
            *,
            body: Optional[bytes],
            headers: dict[str, str],
            timeout: float = 30.0,
        ) -> tuple[http.client.HTTPConnection, tuple[str, str, int], http.client.HTTPResponse]:
            conn, key, reused = rt.emby_pool.acquire(rt.emby.emby_url, timeout=timeout)
            try:
                try:
                    conn.request(method, req_path, body=body, headers=headers)
                    resp = conn.getresponse()
                    return conn, key, resp
                except (BrokenPipeError, ConnectionResetError, http.client.RemoteDisconnected):
                    if not reused:
                        raise
                    rt.emby_pool.release(key, conn, reusable=False)
                    conn, key, _ = rt.emby_pool.acquire(rt.emby.emby_url, timeout=timeout)
                    conn.request(method, req_path, body=body, headers=headers)
                    resp = conn.getresponse()
                    return conn, key, resp
            except BaseException:
                rt.emby_pool.release(key, conn, reusable=False)
                raise

        def _forward_headers(
            self,
            *,
            force_identity: bool = False,
            strip_blank_device_id: bool = False,
        ) -> dict[str, str]:
            u = urllib.parse.urlsplit(rt.emby.emby_url)
            out: dict[str, str] = {}
            orig_host = ""
            for k, v in self.headers.items():
                kl = k.lower()
                if kl in _HOP_BY_HOP or kl in STRIPPED_PROXY_HEADERS:
                    continue
                if kl == "host":
                    orig_host = str(v)
                    continue
                if force_identity and kl == "accept-encoding":
                    continue
                if strip_blank_device_id and kl == "x-emby-device-id" and not str(v or "").strip():
                    continue
                out[k] = v
            out["Host"] = orig_host or u.netloc
            if force_identity:
                out["Accept-Encoding"] = "identity"
            ip = self._client_ip()
            if ip:
                out["X-Real-IP"] = ip
                out["X-Forwarded-For"] = ip
            return out

        def _passthrough(
            self,
            *,
            pre_read_body: Optional[bytes] = None,
            target_path: Optional[str] = None,
            strip_blank_device_id: bool = False,
        ) -> None:
            body = self._read_body() if (pre_read_body is None and self.command in ("POST", "PUT", "PATCH")) else (pre_read_body or b"")
            hdrs = self._forward_headers(strip_blank_device_id=strip_blank_device_id)
            if body:
                hdrs["Content-Length"] = str(len(body))
            req_target = target_path if target_path is not None else self.path
            conn, key, resp = self._request_emby(self.command, req_target, body=body if body else None, headers=hdrs, timeout=120.0)
            reusable = False
            try:
                status = int(resp.status)
                no_body = (self.command == "HEAD") or (100 <= status < 200) or (status in (204, 304))

                # 使用 send_response_only 避免自动插入重复的 Server / Date 头
                self.send_response_only(status, resp.reason)
                has_len = False
                for k, v in resp.getheaders():
                    kl = k.lower()
                    if kl in _HOP_BY_HOP:
                        continue
                    if kl == "content-length":
                        has_len = True
                    self.send_header(k, v)
                if (not no_body) and (not has_len):
                    # 仅对真正携带未知长度消息体的响应使用 Connection: close 作为 EOF 边界；
                    # 304 / 204 / HEAD 必须保持 Keep-Alive，避免客户端反复断连重试形成 304 死循环
                    self.send_header("Connection", "close")
                    self.close_connection = True
                self.end_headers()
                if not no_body:
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                    self.wfile.flush()
                else:
                    resp.read()
                reusable = (not resp.will_close) and (has_len or no_body)
            finally:
                rt.emby_pool.release(key, conn, reusable=reusable)

        # ------------------------------------------------------------ WebSocket 原始 TCP 双向透传
        def _tunnel_websocket(self) -> None:
            u = urllib.parse.urlsplit(rt.emby.emby_url)
            host = u.hostname or "127.0.0.1"
            port = u.port or (443 if u.scheme == "https" else 80)
            upstream = socket.create_connection((host, port), timeout=15.0)
            if u.scheme == "https":
                upstream = ssl.create_default_context().wrap_socket(upstream, server_hostname=host)
            _enable_tcp_keepalive(upstream)
            _enable_tcp_keepalive(self.connection)
            upstream.settimeout(_WS_WRITE_TIMEOUT)
            self.connection.settimeout(_WS_WRITE_TIMEOUT)
            self.close_connection = True
            try:
                lines = [f"{self.command} {self.path} HTTP/1.1"]
                for k, v in self.headers.items():
                    kl = k.lower()
                    if kl == "host":
                        lines.append(f"Host: {u.netloc}")
                    elif kl in STRIPPED_PROXY_HEADERS:
                        continue
                    else:
                        lines.append(f"{k}: {v}")
                ip = self._client_ip()
                if ip:
                    lines.append(f"X-Real-IP: {ip}")
                    lines.append(f"X-Forwarded-For: {ip}")
                lines.append("")
                lines.append("")
                upstream.sendall("\r\n".join(lines).encode("latin-1"))

                sel = selectors.DefaultSelector()
                sel.register(self.connection, selectors.EVENT_READ, upstream)
                sel.register(upstream, selectors.EVENT_READ, self.connection)
                last_active = time.monotonic()
                try:
                    while True:
                        remaining = _WS_IDLE_TIMEOUT - (time.monotonic() - last_active)
                        if remaining <= 0:
                            return
                        events = sel.select(timeout=min(_WS_SELECT_POLL, remaining))
                        if not events:
                            if (time.monotonic() - last_active) >= _WS_IDLE_TIMEOUT:
                                return
                            continue
                        for key, _mask in events:
                            src = key.fileobj
                            dst = key.data
                            data = src.recv(65536)  # type: ignore[union-attr]
                            if not data:
                                return
                            last_active = time.monotonic()
                            dst.sendall(data)
                            pending_fn = getattr(src, "pending", None)
                            while callable(pending_fn):
                                pend = pending_fn()
                                if not pend or pend <= 0:
                                    break
                                extra = src.recv(min(65536, int(pend)))  # type: ignore[union-attr]
                                if not extra:
                                    return
                                last_active = time.monotonic()
                                dst.sendall(extra)
                finally:
                    sel.close()
            except (TimeoutError, OSError):
                return
            finally:
                try:
                    upstream.close()
                except Exception:
                    pass

        # ------------------------------------------------------------ 登录拦截（自动签发用户密封设备令牌）
        def _handle_emby_login(self, *, pre_read_body: Optional[bytes] = None) -> None:
            body = self._read_body(1024 * 1024) if pre_read_body is None else pre_read_body
            pw = ""
            try:
                req_obj = json.loads(body.decode("utf-8"))
                if isinstance(req_obj, dict):
                    pw = str(req_obj.get("Pw") or req_obj.get("Password") or "")
            except Exception:
                pass
            hdrs = self._forward_headers(force_identity=True)
            hdrs["Content-Length"] = str(len(body))
            conn, key, resp = self._request_emby("POST", self.path, body=body, headers=hdrs, timeout=30.0)
            reusable = False
            try:
                resp_body = resp.read()
                reusable = not resp.will_close
                if resp.status == 200 and pw:
                    try:
                        obj = json.loads(resp_body.decode("utf-8"))
                        uobj = obj.get("User") or {}
                        uid = str(uobj.get("Id") or "").strip()
                        uname = str(uobj.get("Name") or "").strip()
                        tok = str(obj.get("AccessToken") or "").strip()
                        if uid and tok:
                            rt.emby.cache_token_user(tok, uid, uname)
                            acc = rt.accounts.get_user_account(uid)
                            if acc is not None and acc.secret_id:
                                db = connect(rt.cfg.db_path, readonly=False)
                                try:
                                    if rt.vault.add_token_wrap_with_password(db, acc.secret_id, pw, tok):
                                        rt.log.info("[vault] 已为用户 %s 的新登录设备自动签发令牌封装", uname)
                                finally:
                                    db.close()
                    except Exception:
                        pass
                self.send_response_only(resp.status, resp.reason)
                for k, v in resp.getheaders():
                    if k.lower() not in _HOP_BY_HOP and k.lower() != "content-length":
                        self.send_header(k, v)
                self.send_header("Content-Length", str(len(resp_body)))
                self.end_headers()
                self.wfile.write(resp_body)
            finally:
                rt.emby_pool.release(key, conn, reusable=reusable)

        # ------------------------------------------------------------ 播放进度心跳（防长片会话过期）
        def _handle_play_progress(self, query: dict[str, list[str]]) -> None:
            body = self._read_body(512 * 1024)
            try:
                token = extract_emby_token(self.headers, query)
                hint = extract_auth_user_hint(self.headers, query)
                item_id = ""
                if body:
                    obj = json.loads(body.decode("utf-8"))
                    if isinstance(obj, dict):
                        item_id = str(obj.get("ItemId") or "")
                        if not hint and obj.get("UserId"):
                            hint = str(obj["UserId"]).strip()
                uinfo = rt.emby.resolve_token_user(token, user_hint=hint)
                if uinfo is not None:
                    rt.sessions.touch_user_item(uinfo[0], item_id)
            except Exception:
                pass
            self._passthrough(pre_read_body=body)

        # ------------------------------------------------------------ 停止播放信号释放并发槽
        def _handle_play_stopped(self, query: dict[str, list[str]]) -> None:
            body = self._read_body(1024 * 1024)
            try:
                token = extract_emby_token(self.headers, query)
                hint = extract_auth_user_hint(self.headers, query)
                item_id = ""
                if body:
                    obj = json.loads(body.decode("utf-8"))
                    if isinstance(obj, dict):
                        item_id = str(obj.get("ItemId") or "")
                        if not hint and obj.get("UserId"):
                            hint = str(obj["UserId"]).strip()
                uinfo = rt.emby.resolve_token_user(token, user_hint=hint)
                if uinfo is not None:
                    n = rt.sessions.release_user_item(uinfo[0], item_id)
                    if n:
                        rt.log.info("[session] 收到 Stopped 信号，释放用户 %s 的 %d 个会话槽", uinfo[1], n)
            except Exception:
                pass
            self._passthrough(pre_read_body=body)

        # ------------------------------------------------------------ PlaybackInfo 改写 + 黄金窗口异步预热
        def _handle_playback_info(self, item_id: str, path: str, query: dict[str, list[str]]) -> None:
            body = self._read_body(2 * 1024 * 1024) if self.command == "POST" else b""
            token = extract_emby_token(self.headers, query)
            hint = extract_auth_user_hint(self.headers, query, path)
            is_playback = any(
                k.lower() == "isplayback" and vals and str(vals[0]).lower() == "true"
                for k, vals in query.items()
            )
            if body:
                try:
                    pb_req = json.loads(body.decode("utf-8"))
                    if isinstance(pb_req, dict):
                        if not hint and pb_req.get("UserId"):
                            hint = str(pb_req["UserId"]).strip()
                            rt.emby.observe_token_uid(token, hint)
                        if pb_req.get("IsPlayback") is True:
                            is_playback = True
                except Exception:
                    pass

            hdrs = self._forward_headers(force_identity=True)
            if body:
                hdrs["Content-Length"] = str(len(body))
            conn, key, resp = self._request_emby(self.command, self.path, body=body if body else None, headers=hdrs, timeout=30.0)
            reusable = False
            uinfo_prewarm = None
            did_rewrite = False
            try:
                raw = resp.read()
                reusable = not resp.will_close
                out_body = raw
                if resp.status == 200 and raw:
                    allow_transcode = rt.cfg.proxy.allow_transcode_strm
                    # 仅当确实命中 hub115 STRM 时才查询用户策略，本地盘视频零额外查询原样透传
                    if rt.emby.has_hub115_source(raw):
                        uinfo_prewarm = rt.emby.resolve_token_user(token, user_hint=hint)
                        if uinfo_prewarm is not None:
                            try:
                                pol = rt.router.get_or_create_user_policy(uinfo_prewarm[0], uinfo_prewarm[1])
                                allow_transcode = pol.allow_transcode
                            except Exception:
                                pass
                    out_body, cnt = rt.emby.rewrite_playback_info(
                        raw,
                        item_id=item_id,
                        path_prefix=path,
                        token=token,
                        allow_transcode=allow_transcode,
                        user_id=(uinfo_prewarm[0] if (uinfo_prewarm and is_valid_emby_guid(uinfo_prewarm[0])) else ""),
                    )
                    did_rewrite = cnt > 0
                self.send_response_only(resp.status, resp.reason)
                for k, v in resp.getheaders():
                    kl = k.lower()
                    if kl in _HOP_BY_HOP or kl in ("content-length", "content-encoding"):
                        continue
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(out_body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(out_body)
            finally:
                rt.emby_pool.release(key, conn, reusable=reusable)

            # 响应已发给客户端后，立即在后台预热 Vault / user_key / L1 / L2（IsPlayback=true 时按配额单飞预热 L3）
            if did_rewrite and uinfo_prewarm is not None:
                try:
                    ref_pw = rt.emby.resolve_stream_target(item_id, "", token=token, user_id=uinfo_prewarm[0])
                    if ref_pw is not None:
                        rt.router.prewarm_from_playback_info(
                            emby_user_id=uinfo_prewarm[0],
                            emby_user_name=uinfo_prewarm[1],
                            emby_token=token,
                            ref=ref_pw,
                            is_playback=is_playback,
                        )
                except Exception:
                    pass

        # ------------------------------------------------------------ 流媒体请求 302 拦截
        def _try_handle_stream(self, item_id: str, query: dict[str, list[str]]) -> bool:
            # 转码切片（非 Static=true 且带 VideoCodec/Transcoding 参数时）不拦截，直接交 Emby
            static_v = ""
            ms_id = ""
            for k, vals in query.items():
                kl = k.lower()
                if kl == "static" and vals:
                    static_v = str(vals[0]).lower()
                elif kl == "mediasourceid" and vals:
                    ms_id = str(vals[0])

            # 快速通道：PlaybackInfo 已标记为本地盘/非 hub115 源，零开销直接透传上游 Emby
            if rt.emby.is_known_non_hub(item_id, ms_id):
                return False

            token = extract_emby_token(self.headers, query)
            hint = extract_auth_user_hint(self.headers, query)
            uinfo = rt.emby.resolve_token_user(token, user_hint=hint)
            if uinfo is None:
                self._send_bytes(
                    401,
                    b"missing or invalid Emby token\n",
                    "text/plain; charset=utf-8",
                    extra={"Cache-Control": "no-store"},
                    head_only=(self.command == "HEAD"),
                )
                return True
            user_id, user_name = uinfo

            ref = rt.emby.resolve_stream_target(item_id, ms_id, token=token, user_id=user_id)
            if ref is None:
                # 非 hub115 STRM（本地硬盘媒体库或外部挂载）-> 透传给 Emby 本地直通
                return False

            # 若是非 Static 转码流，仅在用户允许转码时透传给 Emby，否则也直接按 302 处理或拒绝
            if static_v == "false" and any(k.lower() in ("videocodec", "maxstreamingbitrate") for k in query):
                pol = rt.router.get_or_create_user_policy(user_id, user_name)
                if pol.allow_transcode:
                    return False

            # HEAD 探针：直接用主索引精确文件大小回答（0 秒传、0 115 API），兼容 Infuse / SenPlayer / AVPlayer
            if self.command == "HEAD":
                origin = self.headers.get("Origin") or "*"
                self.send_response(200)
                self.send_header("Content-Type", guess_video_mime(ref.name))
                if ref.size > 0:
                    self.send_header("Content-Length", str(ref.size))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Access-Control-Allow-Origin", origin)
                self.end_headers()
                return True

            decision = rt.router.route_stream(
                emby_user_id=user_id,
                emby_user_name=user_name,
                emby_token=token,
                item_id=item_id,
                ref=ref,
                user_agent=self.headers.get("User-Agent") or "Mozilla/5.0",
                client_ip=self._client_ip(),
            )
            if decision.action == "passthrough":
                return False
            if decision.action == "error":
                self._send_bytes(
                    decision.status,
                    (decision.error_message + "\n").encode("utf-8"),
                    "text/plain; charset=utf-8",
                    extra={"Cache-Control": "no-store"},
                )
                return True

            origin = self.headers.get("Origin") or "*"
            self.send_response(302)
            self.send_header("Location", decision.location)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("X-Hub115-Tier", decision.tier)
            self.send_header("X-Hub115-Cache", "HIT" if decision.cache_hit else "MISS")
            self.end_headers()
            return True

    return Hub115ProxyHandler


def serve_proxy(
    cfg: HubConfig,
    *,
    host: Optional[str] = None,
    port: Optional[int] = None,
    logger: Logger,
) -> int:
    """启动 Phase 2 Emby 反向代理 + 播放路由 + /hub/ 用户中心。"""
    bind_host = str(host or cfg.proxy.host or "0.0.0.0").strip()
    bind_port = int(port or cfg.proxy.port or 8116)
    rt = ProxyRuntime(cfg, logger)
    httpd = _ProxyServer((bind_host, bind_port), _make_handler(rt))

    def _shutdown(signum, _frame):
        logger.info("[hub115-proxy] 收到信号 %s，正在优雅关闭代理服务...", signum)
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    for sig in (getattr(signal, "SIGINT", None), getattr(signal, "SIGTERM", None)):
        if sig is not None:
            try:
                signal.signal(sig, _shutdown)
            except Exception:
                pass

    logger.info(
        "[hub115-proxy] Emby 反代与播放中枢已启动: http://%s:%s -> Emby %s | /hub/ 用户中心=%s | require_relay=%s",
        bind_host,
        bind_port,
        rt.emby.emby_url,
        "开" if cfg.proxy.portal_enabled else "关",
        cfg.proxy.require_relay,
    )
    try:
        httpd.serve_forever(poll_interval=0.5)
    finally:
        httpd.server_close()
        rt.close()
        logger.info("[hub115-proxy] 代理服务已停止")
    return 0


__all__ = ["ProxyRuntime", "serve_proxy"]
