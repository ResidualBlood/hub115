# -*- coding: utf-8 -*-
"""
hub115 轻量 302 直链播放与 MediaInfo 扫描网关（100% 纯 Python 标准库 ThreadingHTTPServer）。

核心职责：
  - 路由 `GET/HEAD /d/{pickcode}/{sha1}/{encoded_filename}`：
      1) 通过 hub115.core.naming.parse_strm_request_path 直接解析原始未解码路径；
      2) 查本地 SQLite WAL `master_files` 校验合法性（先 pickcode，未命中回退 sha1）；
      3) 按来访 `User-Agent` 查内存 LRU 缓存（含单飞去重）；未命中经 api115.get_download_url(pc, user_agent=ua)
         受 P115Gate <= 3.0 次/秒保护申请直链；
      4) 返回 `302 Found` + `Location: <115_cdn_url>`，供 Emby ffprobe 扫 MediaInfo 及播放器直连。
  - 路由 `GET /health`：返回服务健康状态与缓存/API 统计。
  - 路由 `GET /stats`（仅回环地址可访问）：返回小时级活跃时间线、客户端类型分布与最近 302 事件，供管理面板展示。

隔离说明：
  - 本期支持显式开启 `gateway.allow_master_temp_mode=true`（或 `--allow-master-temp`）使用大号 Cookie
    服务本机 Emby MediaInfo 扫描验证；
  - 后续 Phase 2 接入小号池播放时，同一路由层无缝切换至 WorkerPoolProtocol 调度小号 302。
"""

from __future__ import annotations

import http.server
import json
import queue
import signal
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional

from api115 import BatchFatalError, BudgetExceededError, P115ApiClient, P115Gate, create_client

from ..core.config import ConfigError, HubConfig
from ..core.contracts import DirectLink, MasterFileRef
from ..core.db import connect, lookup_master_for_gateway
from ..core.naming import parse_strm_request_path
from .cache import DirectLinkCache
from .fmp4 import (
    CachedFmp4Patch,
    Fmp4PatchCache,
    NormalMp4Cache,
    is_lavf_mp4_probe,
    plan_from_cached_patch,
    prepare_fmp4_fast_probe,
    stream_fmp4_fast_probe,
)
from .stats import GatewayStats

LogFn = Callable[[str], None]


class GatewayRuntime:
    """302 网关共享运行态（线程安全，供所有 HTTP 请求处理线程复用）。"""

    def __init__(
        self,
        cfg: HubConfig,
        *,
        allow_master_temp: bool = False,
        logger: Optional[LogFn] = None,
    ):
        self.cfg = cfg
        self.allow_master_temp = bool(allow_master_temp or cfg.gateway.allow_master_temp_mode)
        self.logger = logger

        if not self.allow_master_temp:
            raise ConfigError(
                "当前 Phase 2 小号池尚未启用；如需使用大号 Cookie 临时服务本机 Emby 扫 MediaInfo，"
                "请在配置 gateway.allow_master_temp_mode=true 或启动时传 --allow-master-temp。"
            )

        self.cache = DirectLinkCache(
            max_entries=cfg.gateway.link_cache_max,
            ttl_seconds=float(cfg.gateway.link_cache_ttl),
        )
        # 同一 pickcode 内容不变，非 fMP4 标记缓存 24 小时；fMP4 修补头缓存 30 分钟
        self.normal_mp4_cache = NormalMp4Cache(
            max_entries=cfg.gateway.link_cache_max,
            ttl_seconds=86400.0,
        )
        self.fmp4_patch_cache = Fmp4PatchCache(max_entries=256, ttl_seconds=1800.0)
        # 有界只读 SQLite 连接池（最多常驻 8 条连接，彻底根除 ThreadingHTTPServer 短线程导致的 FD 泄漏）
        self._db_pool: queue.LifoQueue[Any] = queue.LifoQueue(maxsize=8)
        self._hit_log_lock = threading.Lock()
        self._recent_hit_log: dict[tuple[str, str], float] = {}
        self.started_at = time.time()
        self.stats = GatewayStats(cfg.db_path.parent / "gateway_stats.json")

        self.api: Optional[P115ApiClient] = None
        self.gate: Optional[P115Gate] = None
        self.account_key: str = "master"

        call_log = str(cfg.log_dir / "gateway_api_calls.jsonl")
        self.api, self.gate = create_client(
            cookie_path=cfg.account.cookie_path,
            auth_cookie_path=cfg.account.auth_cookie_path,
            open_token_path=cfg.account.open_token_path,
            open_app_id=cfg.account.open_app_id,
            cookie_only=cfg.account.cookie_only,
            rate=cfg.gateway.rate,
            max_calls=0,
            call_log_path=call_log,
            logger=self._log,
        )
        self.account_key = f"master:{self.api.user_id or 'default'}"

    def _log(self, msg: str) -> None:
        if self.logger:
            self.logger(msg)

    def should_log_hit(self, pickcode: str, ua: str) -> bool:
        """30 秒内同一 (pickcode, ua) 的重复 ffprobe Range HIT 日志静音去重，避免 MP4 分片扫库刷屏。"""
        now = time.monotonic()
        key = (pickcode, ua[:48])
        with self._hit_log_lock:
            if len(self._recent_hit_log) > 2048:
                cutoff = now - 60.0
                self._recent_hit_log = {k: v for k, v in self._recent_hit_log.items() if v > cutoff}
            last = self._recent_hit_log.get(key, 0.0)
            if (now - last) < 30.0:
                return False
            self._recent_hit_log[key] = now
            return True

    def _acquire_ro_db(self):
        try:
            return self._db_pool.get_nowait()
        except queue.Empty:
            pass
        db_path: Path = self.cfg.db_path
        if not db_path.is_file():
            return None
        return connect(db_path, readonly=True, check_same_thread=False)

    def _release_ro_db(self, conn: Any, *, broken: bool = False) -> None:
        if conn is None:
            return
        if broken:
            try:
                conn.close()
            except Exception:
                pass
            return
        try:
            self._db_pool.put_nowait(conn)
        except queue.Full:
            try:
                conn.close()
            except Exception:
                pass

    def lookup_master(self, pickcode: str, sha1: str) -> Optional[MasterFileRef]:
        conn = self._acquire_ro_db()
        if conn is None:
            return None
        try:
            res = lookup_master_for_gateway(conn, pickcode, sha1)
            self._release_ro_db(conn, broken=False)
            return res
        except Exception:
            self._release_ro_db(conn, broken=True)
            # 偶发只读句柄陈旧时重连一次
            db_path: Path = self.cfg.db_path
            if not db_path.is_file():
                return None
            conn2 = connect(db_path, readonly=True, check_same_thread=False)
            try:
                res = lookup_master_for_gateway(conn2, pickcode, sha1)
                self._release_ro_db(conn2, broken=False)
                return res
            except Exception:
                self._release_ro_db(conn2, broken=True)
                raise

    def resolve_direct_link(self, target: MasterFileRef, user_agent: str) -> tuple[DirectLink, bool]:
        assert self.api is not None
        ua = str(user_agent or "").strip() or "Mozilla/5.0"

        def _fetch() -> DirectLink:
            assert self.api is not None
            url_obj = self.api.get_download_url(target.pickcode, user_agent=ua, strict=True)
            url_str = str(url_obj or "").strip()
            if not url_str or not url_str.startswith(("http://", "https://")):
                raise RuntimeError(f"115 未返回有效下载直链 (pickcode={target.pickcode})")
            return DirectLink(
                url=url_str,
                headers=dict(getattr(url_obj, "headers", None) or {"user-agent": ua}),
                expires_at=time.monotonic() + float(self.cfg.gateway.link_cache_ttl),
            )

        try:
            return self.cache.get_or_fetch(self.account_key, target.pickcode, ua, _fetch)
        except BatchFatalError:
            self.cache.invalidate(self.account_key)
            raise

    def close(self) -> None:
        try:
            self.stats.close()
        except Exception:
            pass
        if self.gate is not None:
            try:
                self.gate.close()
            except Exception:
                pass
            self.gate = None
        while True:
            try:
                conn = self._db_pool.get_nowait()
            except queue.Empty:
                break
            try:
                conn.close()
            except Exception:
                pass


class _ReusableThreadingHTTPServer(http.server.ThreadingHTTPServer):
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


def _make_handler(runtime: GatewayRuntime) -> type[http.server.BaseHTTPRequestHandler]:
    class Hub115GatewayHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 30.0

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # 统一走 hub115 logger，避免打印杂乱默认 stderr 格式
            return

        def _send_json(self, code: int, payload: dict[str, Any], *, head_only: bool = False) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if not head_only:
                self.wfile.write(raw)

        def _send_text(self, code: int, msg: str, *, head_only: bool = False) -> None:
            raw = (msg + "\n").encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if not head_only:
                self.wfile.write(raw)

        def _handle(self, *, head_only: bool) -> None:
            t0 = time.monotonic()
            raw_path = self.path or ""
            path_only = raw_path.split("?", 1)[0]

            if path_only in ("/health", "/healthz"):
                payload = {
                    "status": "ok",
                    "mode": "master_temp" if runtime.allow_master_temp else "worker_pool",
                    "db_exists": runtime.cfg.db_path.is_file(),
                    "cached_links": len(runtime.cache),
                    "api_calls": runtime.gate.call_count if runtime.gate is not None else 0,
                    "started_at": int(runtime.started_at),
                    "uptime": int(time.time() - runtime.started_at),
                    "cache_ttl": runtime.cfg.gateway.link_cache_ttl,
                    "cache_max": runtime.cfg.gateway.link_cache_max,
                    "rate": runtime.cfg.gateway.rate,
                }
                self._send_json(200, payload, head_only=head_only)
                return

            if path_only == "/stats":
                client_ip = str(self.client_address[0] if self.client_address else "")
                is_lb = client_ip in ("127.0.0.1", "::1") or client_ip.startswith("::ffff:127.")
                if (not is_lb) or self.headers.get("X-Forwarded-For"):
                    self._send_text(403, "forbidden", head_only=head_only)
                    return
                self._send_json(200, runtime.stats.snapshot(recent_limit=150), head_only=head_only)
                return

            ua = self.headers.get("User-Agent") or "Mozilla/5.0"
            client_ip = str(self.client_address[0] if self.client_address else "")

            def _rec(status: int, *, hit: Optional[bool] = None, pc: str = "", name: str = "") -> None:
                try:
                    runtime.stats.record(
                        status=status,
                        hit=hit,
                        ua=ua,
                        pickcode=pc,
                        name=name,
                        ms=int((time.monotonic() - t0) * 1000),
                        route=runtime.account_key,
                        method=self.command,
                        client=client_ip,
                    )
                except Exception:
                    pass

            parsed = parse_strm_request_path(raw_path)
            if parsed is None:
                self._send_text(400, "invalid strm path (expected /d/{pickcode}/{sha1}/{filename})", head_only=head_only)
                return

            try:
                target = runtime.lookup_master(parsed.pickcode, parsed.sha1)
            except Exception as exc:
                runtime._log(f"[302-503] pc={parsed.pickcode} 索引库查询异常: {type(exc).__name__}: {exc}")
                _rec(503, pc=parsed.pickcode, name=parsed.decoded_filename)
                self._send_text(503, "index unavailable", head_only=head_only)
                return
            if target is None:
                runtime._log(
                    f"[302-404] pc={parsed.pickcode} sha1={parsed.sha1[:10]}.. name={parsed.decoded_filename!r} (不在索引库)"
                )
                _rec(404, pc=parsed.pickcode, name=parsed.decoded_filename)
                self._send_text(404, "file not found in hub115 index", head_only=head_only)
                return

            try:
                link, hit = runtime.resolve_direct_link(target, ua)
            except (BatchFatalError, BudgetExceededError) as exc:
                runtime._log(f"[302-503] pc={target.pickcode} 鉴权/预算异常: {exc}")
                _rec(503, pc=target.pickcode, name=target.name)
                self._send_text(503, f"upstream unavailable: {exc}", head_only=head_only)
                return
            except FileNotFoundError as exc:
                runtime._log(f"[302-404] pc={target.pickcode} 云端文件不存在: {exc}")
                _rec(404, pc=target.pickcode, name=target.name)
                self._send_text(404, f"remote file not found: {exc}", head_only=head_only)
                return
            except Exception as exc:
                runtime._log(f"[302-502] pc={target.pickcode} 获取直链失败: {type(exc).__name__}: {exc}")
                _rec(502, pc=target.pickcode, name=target.name)
                self._send_text(502, f"failed to resolve direct url: {type(exc).__name__}", head_only=head_only)
                return

            range_hdr = self.headers.get("Range") or ""
            if (
                not head_only
                and is_lavf_mp4_probe(target.name, ua, range_hdr)
                and not runtime.normal_mp4_cache.is_normal(target.pickcode)
            ):
                # 1) 优先命中已算好的 fMP4 修补头缓存（0 尾部拉取，省 ~1s）
                cached_patch = runtime.fmp4_patch_cache.get(target.pickcode)
                if cached_patch is not None:
                    plan = plan_from_cached_patch(cached_patch, link.url, ua, extra_headers=link.headers)
                    if plan is not None:
                        stream_fmp4_fast_probe(self, plan)
                        elapsed_ms = int((time.monotonic() - t0) * 1000)
                        _rec(200, hit=True, pc=target.pickcode, name=target.name)
                        ua_short = ua[:32] + ("..." if len(ua) > 32 else "")
                        runtime._log(
                            f"[fMP4-FAST] GET pc={target.pickcode} dur={plan.duration_sec:.1f}s "
                            f"ms={elapsed_ms} cache=HIT ua={ua_short!r} file={target.name}"
                        )
                        return
                # 2) 按 pickcode 单飞，避免并发重复拉取尾 8MB
                is_leader, fl_ev = runtime.fmp4_patch_cache.acquire_flight(target.pickcode)
                if not is_leader:
                    fl_ev.wait(timeout=9.0)
                    cp2 = runtime.fmp4_patch_cache.get(target.pickcode)
                    if cp2 is not None:
                        plan = plan_from_cached_patch(cp2, link.url, ua, extra_headers=link.headers)
                        if plan is not None:
                            stream_fmp4_fast_probe(self, plan)
                            elapsed_ms = int((time.monotonic() - t0) * 1000)
                            _rec(200, hit=True, pc=target.pickcode, name=target.name)
                            return
                else:
                    try:
                        kind, plan, up_st = prepare_fmp4_fast_probe(link.url, ua, extra_headers=link.headers)
                        if up_st in (403, 410):
                            runtime.cache.invalidate(runtime.account_key, target.pickcode)
                        if kind == "normal":
                            runtime.normal_mp4_cache.mark_normal(target.pickcode)
                        elif kind == "fallback":
                            # 10 分钟负缓存，避免无法解析的特殊 MP4 每次重复拉 20MB
                            runtime.normal_mp4_cache.mark_normal(target.pickcode, ttl=600.0)
                        elif kind == "fast" and plan is not None:
                            runtime.fmp4_patch_cache.put(
                                target.pickcode,
                                CachedFmp4Patch(
                                    patched_prefix=plan.patched_prefix,
                                    body_start=plan.body_start,
                                    total_size=plan.total_size,
                                    virtual_total=plan.virtual_total,
                                    duration_sec=plan.duration_sec,
                                ),
                            )
                            runtime.fmp4_patch_cache.release_flight(target.pickcode, fl_ev)
                            fl_ev = None
                            stream_fmp4_fast_probe(self, plan)
                            elapsed_ms = int((time.monotonic() - t0) * 1000)
                            _rec(200, hit=hit, pc=target.pickcode, name=target.name)
                            ua_short = ua[:32] + ("..." if len(ua) > 32 else "")
                            runtime._log(
                                f"[fMP4-FAST] GET pc={target.pickcode} dur={plan.duration_sec:.1f}s "
                                f"ms={elapsed_ms} ua={ua_short!r} file={target.name}"
                            )
                            return
                    finally:
                        if fl_ev is not None:
                            runtime.fmp4_patch_cache.release_flight(target.pickcode, fl_ev)

            elapsed_ms = int((time.monotonic() - t0) * 1000)
            self.send_response(302)
            self.send_header("Location", link.url)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Hub115-Cache", "HIT" if hit else "MISS")
            self.send_header("X-Hub115-Route", runtime.account_key)
            self.end_headers()
            _rec(302, hit=hit, pc=target.pickcode, name=target.name)

            if (not hit) or runtime.should_log_hit(target.pickcode, ua):
                ua_short = ua[:48] + ("..." if len(ua) > 48 else "")
                runtime._log(
                    f"[302 {'HIT ' if hit else 'MISS'}] {self.command} pc={target.pickcode} "
                    f"ms={elapsed_ms} ua={ua_short!r} file={target.name}"
                )

        def do_GET(self) -> None:
            self._handle(head_only=False)

        def do_HEAD(self) -> None:
            self._handle(head_only=True)

    return Hub115GatewayHandler


def serve_gateway(
    cfg: HubConfig,
    *,
    host: Optional[str] = None,
    port: Optional[int] = None,
    allow_master_temp: bool = False,
    logger: Optional[LogFn] = None,
) -> int:
    """启动阻塞式 302 播放与 MediaInfo 扫描网关（支持 SIGINT/SIGTERM 优雅停机）。"""
    bind_host = str(host or cfg.gateway.host or "127.0.0.1").strip()
    bind_port = int(port or cfg.gateway.port or 8098)

    runtime = GatewayRuntime(cfg, allow_master_temp=allow_master_temp, logger=logger)
    handler_cls = _make_handler(runtime)
    try:
        httpd = _ReusableThreadingHTTPServer((bind_host, bind_port), handler_cls)
    except Exception:
        runtime.close()
        raise

    def _shutdown_handler(signum, _frame):
        if logger:
            logger(f"[hub115-gw] 收到信号 {signum}，正在优雅关闭 302 网关...")
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    for sig in (getattr(signal, "SIGINT", None), getattr(signal, "SIGTERM", None)):
        if sig is not None:
            try:
                signal.signal(sig, _shutdown_handler)
            except Exception:
                pass

    if logger:
        logger(
            f"[hub115-gw] 302 网关已启动: http://{bind_host}:{bind_port} | "
            f"mode=master_temp({runtime.account_key}) | db={cfg.db_path} | "
            f"ttl={cfg.gateway.link_cache_ttl}s | rate<={cfg.gateway.rate}/s"
        )
        if bind_host not in ("127.0.0.1", "localhost", "::1"):
            logger("[hub115-gw] 警告：当前网关监听在非回环地址，请通过内网防火墙或反代做好访问控制。")

    try:
        httpd.serve_forever(poll_interval=0.5)
    finally:
        httpd.server_close()
        runtime.close()
        if logger:
            logger("[hub115-gw] 302 网关已停止")
    return 0


__all__ = ["GatewayRuntime", "serve_gateway"]
