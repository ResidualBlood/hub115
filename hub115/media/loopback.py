# -*- coding: utf-8 -*-
"""
127.0.0.1 随机端口一次性 Range 回环代理（MediaLoopbackServer）：
  - 严格绑定 127.0.0.1:0（绝不挂在 0.0.0.0:8115），校验来源 IP、Host 头、GET/HEAD 与短期高熵 token；
  - HEAD 直接用元数据返回 Content-Length + Accept-Ranges（0 上游流量）；
  - 1 MiB 对齐分块缓存 + 1→2→4→8 MiB 自适应预读 + 单块 single-flight；
  - 单次探测累计上游字节硬上限（默认 64 MiB，超限即熔断并标记 truncated=True）；
  - 探测结束后立刻注销 token，块缓存按 content_key 保留 range_cache_ttl（默认 60s）供强制重探零冗余复用；
  - 无活跃会话空闲 5 分钟后自动关闭监听释放线程资源。
"""

from __future__ import annotations

import http.server
import re
import secrets
import socketserver
import threading
import time
import urllib.parse
from collections import OrderedDict
from typing import Any, Optional

from .sources import RangeSource, RangeSourceError

_BLOCK_SIZE = 256 * 1024           # 256 KiB 精细缓存块（避免云端头尾探测被大块预读白拉流量）
_IDLE_SHUTDOWN_SEC = 300.0         # 空闲 5 分钟自动关闭回环监听
_GLOBAL_BLOCK_CACHE_CAP = 192 * 1024 * 1024  # 全局保留块缓存内存硬顶 192 MiB
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


class _BlockCache:
    """单个内容 key 的 1 MiB 对齐块缓存（支持同会话多轮 CLI 零额外云端拉流与短时跨探测复用）。"""

    def __init__(self, content_key: str, *, ttl: float = 60.0):
        self.content_key = content_key
        self.ttl = max(10.0, float(ttl))
        self.lock = threading.Lock()
        self.blocks: dict[int, bytes] = {}
        self.inflight: dict[int, threading.Event] = {}
        self.total_bytes = 0
        self.touched_at = time.monotonic()

    def is_expired(self, now: float) -> bool:
        return (now - self.touched_at) > self.ttl


class ProbeSession:
    """单次 MediaInfo 探测回环会话（跨 3 次 CLI 运行共享同一块缓存与字节预算）。"""

    def __init__(
        self,
        *,
        token: str,
        content_key: str,
        filename: str,
        source: RangeSource,
        block_cache: _BlockCache,
        max_bytes: int,
        ttl: float = 60.0,
    ):
        self.token = token
        self.content_key = content_key
        self.filename = filename
        self.source = source
        self.block_cache = block_cache
        self.size = max(0, int(source.size))
        self.max_bytes = max(_BLOCK_SIZE, int(max_bytes))
        self.expires_at = time.monotonic() + max(15.0, float(ttl))

        self._lock = threading.Lock()
        self.upstream_bytes = 0
        self.upstream_reqs = 0
        self.truncated = False
        self.closed = False
        self._last_read_end = -1
        self._seq_blocks = 1  # 自适应预读：1 -> 2 -> 4 -> 8 MiB

    def is_alive(self) -> bool:
        return (not self.closed) and (time.monotonic() < self.expires_at)

    def _fetch_blocks_from_upstream(self, start_blk: int) -> None:
        """从 start_blk 开始按自适应窗口（1/2/4/8 MiB）向云端拉取缺失块并写入 block_cache。
        严格锁内预扣 max_bytes 预算（防止并发击穿），并拒绝将短读块写入缓存。
        """
        with self._lock:
            if self.closed:
                return
            rem_budget = self.max_bytes - self.upstream_bytes
            if rem_budget <= 0:
                self.truncated = True
                return
            off_start = start_blk * _BLOCK_SIZE
            if off_start >= self.size:
                return
            if off_start == self._last_read_end:
                self._seq_blocks = min(4, self._seq_blocks * 2)  # 256 KiB -> 512 KiB -> 1 MiB
            else:
                self._seq_blocks = 1
            n_blks = self._seq_blocks
            want_bytes = min(n_blks * _BLOCK_SIZE, self.size - off_start, rem_budget)
            if want_bytes < _BLOCK_SIZE and (off_start + want_bytes) < self.size:
                self.truncated = True
                return
            # 若受预算截断，向下对齐到整块边界（除非已经到达文件尾）
            if (off_start + want_bytes) < self.size:
                want_bytes = (want_bytes // _BLOCK_SIZE) * _BLOCK_SIZE
                if want_bytes <= 0:
                    self.truncated = True
                    return
            actual_blks = max(1, (want_bytes + _BLOCK_SIZE - 1) // _BLOCK_SIZE)

        claimed: list[int] = []
        bc = self.block_cache
        with bc.lock:
            bc.touched_at = time.monotonic()
            for bi in range(start_blk, start_blk + actual_blks):
                if bi in bc.blocks or bi in bc.inflight:
                    break
                bc.inflight[bi] = threading.Event()
                claimed.append(bi)

        if not claimed:
            return
        fetch_off = claimed[0] * _BLOCK_SIZE
        fetch_len = min(len(claimed) * _BLOCK_SIZE, self.size - fetch_off)

        # 在 _lock 内原子预扣预算，防止多个并发 Range 请求合力超过 max_bytes
        reserved = 0
        with self._lock:
            if self.closed:
                with bc.lock:
                    for bi in claimed:
                        ev = bc.inflight.pop(bi, None)
                        if ev is not None:
                            ev.set()
                return
            rem_now = self.max_bytes - self.upstream_bytes
            if rem_now < fetch_len:
                self.truncated = True
                with bc.lock:
                    for bi in claimed:
                        ev = bc.inflight.pop(bi, None)
                        if ev is not None:
                            ev.set()
                return
            self.upstream_bytes += fetch_len
            reserved = fetch_len
            self._last_read_end = fetch_off + fetch_len

        got_len = 0
        try:
            data = self.source.read_range(fetch_off, fetch_len)
            got_len = len(data)
            with self._lock:
                self.upstream_reqs += 1
            # P1-2：非尾块发生短读绝不写入缓存（防止污染后续响应与重探）
            if got_len < fetch_len:
                raise RangeSourceError(f"上游返回短读 ({got_len}/{fetch_len} B @ {fetch_off})")
            with bc.lock:
                bc.touched_at = time.monotonic()
                for idx, bi in enumerate(claimed):
                    expected_blk_len = min(_BLOCK_SIZE, self.size - bi * _BLOCK_SIZE)
                    seg = data[idx * _BLOCK_SIZE : idx * _BLOCK_SIZE + expected_blk_len]
                    if len(seg) == expected_blk_len and seg:
                        bc.blocks[bi] = seg
                        bc.total_bytes += len(seg)
        finally:
            # 归还多预扣的字节（失败或短读按实际消耗记账）
            refund = max(0, reserved - got_len)
            if refund > 0:
                with self._lock:
                    self.upstream_bytes = max(0, self.upstream_bytes - refund)
            with bc.lock:
                for bi in claimed:
                    ev = bc.inflight.pop(bi, None)
                    if ev is not None:
                        ev.set()

    def get_block(self, blk_idx: int) -> Optional[bytes]:
        if blk_idx < 0 or blk_idx * _BLOCK_SIZE >= self.size:
            return b""
        bc = self.block_cache
        for _ in range(3):
            with bc.lock:
                bc.touched_at = time.monotonic()
                hit = bc.blocks.get(blk_idx)
                if hit is not None:
                    return hit
                wait_ev = bc.inflight.get(blk_idx)
            if wait_ev is not None:
                wait_ev.wait(timeout=25.0)
                continue
            self._fetch_blocks_from_upstream(blk_idx)
            with bc.lock:
                hit = bc.blocks.get(blk_idx)
                if hit is not None:
                    return hit
            if self.truncated or self.closed:
                return None
        return None

    def read_span(self, start: int, end: int):
        """按 64 KiB 子片流出 [start, end] 闭区间字节，确保 mediainfo 关闭连接时立即止损不触发下一块预读。"""
        cur = start
        while cur <= end:
            if self.closed:
                break
            bi = cur // _BLOCK_SIZE
            in_off = cur % _BLOCK_SIZE
            blk = self.get_block(bi)
            if blk is None or not blk:
                break
            take = min(len(blk) - in_off, end - cur + 1)
            if take <= 0:
                break
            view = blk[in_off : in_off + take]
            pos = 0
            while pos < len(view):
                yield view[pos : pos + 65536]
                pos += 65536
            cur += take

    def close(self) -> None:
        with self._lock:
            self.closed = True
        try:
            self.source.close()
        except Exception:
            pass


class _ThreadingLoopbackHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class MediaLoopbackServer:
    """懒启动、5 分钟空闲自动关闭的 127.0.0.1:0 一次性 Range 代理服务。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._httpd: Optional[_ThreadingLoopbackHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._port: int = 0
        self._sessions: dict[str, ProbeSession] = {}
        self._caches: OrderedDict[str, _BlockCache] = OrderedDict()
        self._last_active = time.monotonic()
        self._stop_ev = threading.Event()
        self._watchdog: Optional[threading.Thread] = None

    def _ensure_started_locked(self) -> int:
        if self._httpd is not None and self._port > 0:
            return self._port
        owner = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                # 严禁记录含 token 的 URL
                return

            def _validate_and_get_session(self) -> Optional[ProbeSession]:
                if not self.client_address or self.client_address[0] != "127.0.0.1":
                    return None
                host_hdr = (self.headers.get("Host") or "").strip().lower()
                allowed_hosts = {f"127.0.0.1:{owner._port}", "127.0.0.1", f"localhost:{owner._port}", "localhost"}
                if host_hdr and host_hdr not in allowed_hosts:
                    return None
                u = urllib.parse.urlsplit(self.path)
                parts = [p for p in u.path.split("/") if p]
                if len(parts) < 2 or parts[0] != "s":
                    return None
                tok = parts[1]
                return owner._get_session(tok)

            def _send_404(self) -> None:
                try:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                except OSError:
                    pass

            def do_HEAD(self) -> None:
                sess = self._validate_and_get_session()
                if sess is None:
                    self._send_404()
                    return
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(sess.size))
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Connection", "close")
                    self.end_headers()
                except OSError:
                    pass

            def do_GET(self) -> None:
                sess = self._validate_and_get_session()
                if sess is None:
                    self._send_404()
                    return
                if sess.size <= 0:
                    try:
                        self.send_response(200)
                        self.send_header("Content-Type", "application/octet-stream")
                        self.send_header("Content-Length", "0")
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Connection", "close")
                        self.end_headers()
                    except OSError:
                        pass
                    return

                rng_hdr = (self.headers.get("Range") or "").strip()
                is_partial = False
                start = 0
                end = sess.size - 1
                if rng_hdr:
                    m = _RANGE_RE.match(rng_hdr)
                    if not m:
                        try:
                            self.send_response(416)
                            self.send_header("Content-Range", f"bytes */{sess.size}")
                            self.send_header("Content-Length", "0")
                            self.send_header("Connection", "close")
                            self.end_headers()
                        except OSError:
                            pass
                        return
                    s_raw, e_raw = m.group(1), m.group(2)
                    if s_raw == "" and e_raw != "":
                        # 后缀 Range: bytes=-N
                        suf = int(e_raw)
                        if suf <= 0:
                            self._send_404()
                            return
                        start = max(0, sess.size - suf)
                        end = sess.size - 1
                    else:
                        start = int(s_raw) if s_raw else 0
                        end = int(e_raw) if e_raw else (sess.size - 1)
                    if start >= sess.size or start > end:
                        try:
                            self.send_response(416)
                            self.send_header("Content-Range", f"bytes */{sess.size}")
                            self.send_header("Content-Length", "0")
                            self.send_header("Connection", "close")
                            self.end_headers()
                        except OSError:
                            pass
                        return
                    end = min(end, sess.size - 1)
                    is_partial = True

                total_len = end - start + 1
                try:
                    self.send_response(206 if is_partial else 200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Accept-Ranges", "bytes")
                    if is_partial:
                        self.send_header("Content-Range", f"bytes {start}-{end}/{sess.size}")
                    self.send_header("Content-Length", str(total_len))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    for chunk in sess.read_span(start, end):
                        self.wfile.write(chunk)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError, RangeSourceError):
                    return

        httpd = _ThreadingLoopbackHTTPServer(("127.0.0.1", 0), _Handler)
        port = int(httpd.server_address[1])
        self._httpd = httpd
        self._port = port
        self._last_active = time.monotonic()
        self._stop_ev.clear()
        self._thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.5}, name="hub115-media-loopback", daemon=True)
        self._thread.start()
        if self._watchdog is None or not self._watchdog.is_alive():
            self._watchdog = threading.Thread(target=self._idle_watchdog, name="hub115-media-watchdog", daemon=True)
            self._watchdog.start()
        return port

    def _idle_watchdog(self) -> None:
        while not self._stop_ev.wait(30.0):
            now = time.monotonic()
            to_shutdown: Optional[_ThreadingLoopbackHTTPServer] = None
            with self._lock:
                # 清理过期块缓存
                for ck in [k for k, bc in self._caches.items() if bc.is_expired(now)]:
                    self._caches.pop(ck, None)
                if not self._sessions and self._httpd is not None and (now - self._last_active) >= _IDLE_SHUTDOWN_SEC:
                    to_shutdown = self._httpd
                    self._httpd = None
                    self._port = 0
            if to_shutdown is not None:
                try:
                    to_shutdown.shutdown()
                    to_shutdown.server_close()
                except Exception:
                    pass
                return

    def _trim_caches_locked(self) -> None:
        now = time.monotonic()
        for ck in [k for k, bc in self._caches.items() if bc.is_expired(now)]:
            self._caches.pop(ck, None)
        tot = sum(bc.total_bytes for bc in self._caches.values())
        while tot > _GLOBAL_BLOCK_CACHE_CAP and len(self._caches) > 1:
            _, evicted = self._caches.popitem(last=False)
            tot -= evicted.total_bytes

    def _get_session(self, token: str) -> Optional[ProbeSession]:
        with self._lock:
            self._last_active = time.monotonic()
            sess = self._sessions.get(token)
            if sess is None or not sess.is_alive():
                return None
            return sess

    def open_session(
        self,
        *,
        content_key: str,
        filename: str,
        source: RangeSource,
        max_bytes: int,
        ttl: float = 60.0,
        range_cache_ttl: float = 60.0,
    ) -> tuple[ProbeSession, str]:
        """创建一次性探测会话并返回 (ProbeSession, 回环 URL)。"""
        tok = secrets.token_urlsafe(32)
        safe_nm = urllib.parse.quote((filename or "media.bin").replace("/", "_").replace("\\", "_"))
        with self._lock:
            port = self._ensure_started_locked()
            self._last_active = time.monotonic()
            self._trim_caches_locked()
            bc = self._caches.get(content_key)
            if bc is None or bc.is_expired(time.monotonic()):
                bc = _BlockCache(content_key, ttl=range_cache_ttl)
                self._caches[content_key] = bc
            else:
                bc.ttl = max(10.0, float(range_cache_ttl))
                bc.touched_at = time.monotonic()
                self._caches.move_to_end(content_key)
            sess = ProbeSession(
                token=tok,
                content_key=content_key,
                filename=filename,
                source=source,
                block_cache=bc,
                max_bytes=max_bytes,
                ttl=ttl,
            )
            self._sessions[tok] = sess
        url = f"http://127.0.0.1:{port}/s/{tok}/{safe_nm}"
        return sess, url

    def revoke_session(self, sess: ProbeSession) -> None:
        sess.close()
        with self._lock:
            self._sessions.pop(sess.token, None)
            self._last_active = time.monotonic()
            self._trim_caches_locked()

    def close(self) -> None:
        self._stop_ev.set()
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
            self._caches.clear()
            httpd = self._httpd
            self._httpd = None
            self._port = 0
        for s in sessions:
            s.close()
        if httpd is not None:
            try:
                httpd.shutdown()
                httpd.server_close()
            except Exception:
                pass


__all__ = ["MediaLoopbackServer", "ProbeSession"]
