# -*- coding: utf-8 -*-
"""
115 阿里云 OSS 纯 Python 标准库分片上传器（零第三方依赖）：
  - 严格独立直连 HTTPSConnection（绝不读系统环境变量代理，绝不占用 P115Gate 锁）；
  - 域名白名单强制限制为 *.aliyuncs.com + HTTPS 443，防止 SSRF；
  - 实现 Aliyun OSS V1 HMAC-SHA1 签名（含 x-oss-security-token / x-oss-callback / x-oss-callback-var 与时钟偏移自校准）；
  - 支持小文件单次 PUT、大文件动态分片 Multipart（>=16 MiB，115 GB 单文件约 7,200 片远低于 10,000 上限）、
    ListParts 断点续传对账、CompleteMultipartUpload（含 203 CallbackFailed 识别）与 AbortMultipartUpload 清理。
"""

from __future__ import annotations

import base64
import email.utils
import hashlib
import hmac
import http.client
import json
import math
import random
import socket
import ssl
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

DEFAULT_OSS_ENDPOINT = "oss-cn-shenzhen.aliyuncs.com"
MIN_PART_SIZE = 16 * 1024 * 1024       # 16 MiB
MAX_OSS_PARTS = 9500                   # 留足安全余量（OSS 上限 10,000）
SIMPLE_PUT_THRESHOLD = 4 * 1024 * 1024 # < 4 MiB 单次 PUT + callback，省去 Initiate/Complete

# Aliyun OSS V1 规范子资源白名单（注意 max-parts / part-number-marker 不参与 V1 签名）
_OSS_SIGNED_SUBRESOURCES = frozenset(
    {
        "acl",
        "callback",
        "callback-var",
        "cors",
        "delete",
        "lifecycle",
        "location",
        "logging",
        "notification",
        "partNumber",
        "policy",
        "referer",
        "requestPayment",
        "response-cache-control",
        "response-content-disposition",
        "response-content-encoding",
        "response-content-language",
        "response-content-type",
        "response-expires",
        "restore",
        "security-token",
        "sequential",
        "tagging",
        "torrent",
        "uploadId",
        "uploads",
        "versionId",
        "versioning",
        "versions",
        "website",
        "withHashContext",
        "x-oss-enable-md5",
        "x-oss-enable-sha1",
        "x-oss-enable-sha256",
    }
)


class OssError(RuntimeError):
    """阿里云 OSS 请求或签名/回调错误。"""

    def __init__(
        self,
        msg: str,
        *,
        status_code: int = 0,
        oss_code: str = "",
        retryable: bool = False,
    ):
        super().__init__(msg)
        self.status_code = int(status_code)
        self.oss_code = str(oss_code or "")
        self.retryable = bool(retryable)


class OssCancelledError(OssError):
    """调用方通过 stop_check 主动中止了在途 OSS 上传请求。"""

    def __init__(self, msg: str = "OSS 上传已取消"):
        super().__init__(msg, status_code=0, oss_code="Cancelled", retryable=False)


_SEND_CHUNK_BYTES = 256 * 1024            # 256 KiB 分块发送，兼顾高速吞吐与低速链路秒级取消检查
_MAX_CONN_AGE_SEC = 600.0                 # 单条 OSS Keep-Alive 连接最长复用 10 分钟后主动轮换
_MAX_CONN_REQS = 64                       # 单条 OSS Keep-Alive 连接最多复用 64 次请求后主动轮换
_SLOW_CONN_RECYCLE_MIN_BYTES = 4 * 1024 * 1024
_SLOW_CONN_RECYCLE_MIN_SEC = 45.0
_SLOW_CONN_RECYCLE_BPS = 512 * 1024       # 大分片耗时 >=45s 且均速 <512 KiB/s 时，片尾丢弃连接下片重连（0 配额损耗）


@dataclass(frozen=True, slots=True)
class OssToken:
    """115 颁发的阿里云 OSS STS 临时凭据（敏感字段 repr=False 防止意外打印）。"""

    access_key_id: str
    access_key_secret: str = field(repr=False)
    security_token: str = field(repr=False)
    endpoint: str = DEFAULT_OSS_ENDPOINT
    expires_at: float = 0.0

    def is_expiring(self, margin_seconds: float = 300.0) -> bool:
        if self.expires_at <= 0:
            return False
        return (self.expires_at - time.time()) <= float(margin_seconds)


def normalize_oss_endpoint(raw: str) -> str:
    s = str(raw or "").strip()
    if not s:
        return DEFAULT_OSS_ENDPOINT
    if "://" in s:
        s = (urllib.parse.urlsplit(s).hostname or "").strip()
    s = s.lower().rstrip(".")
    if not s.endswith(".aliyuncs.com") or "/" in s or " " in s:
        raise OssError(f"非法的阿里云 OSS 域名（仅允许 *.aliyuncs.com）: {raw!r}", status_code=400)
    return s


def parse_oss_expiration(raw: str) -> float:
    s = str(raw or "").strip()
    if not s:
        return time.time() + 3000.0
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).astimezone(timezone.utc).timestamp()
    except Exception:
        return time.time() + 3000.0


def compute_part_size(filesize: int, preferred_mb: int = 32) -> int:
    """动态计算分片大小（向上取整到 MiB，支持 4~128 MiB，保证超大文件仍 <= 9,500 片）。"""
    sz = max(0, int(filesize or 0))
    pref = max(4, min(128, int(preferred_mb or 32))) * 1024 * 1024
    if sz <= 0:
        return pref
    min_needed = math.ceil(sz / MAX_OSS_PARTS)
    # 向上对齐到 1 MiB 整数倍
    aligned = max(pref, ((min_needed + 1024 * 1024 - 1) // (1024 * 1024)) * (1024 * 1024))
    return aligned


def ensure_b64_json(val: str) -> str:
    """将 115 callback / callback_var 的 JSON 字符串编码为 Aliyun OSS 要求的 Base64 头。"""
    s = str(val or "").strip()
    if not s:
        return ""
    if s.startswith("{") or s.startswith("["):
        return base64.b64encode(s.encode("utf-8")).decode("ascii")
    # 校验是否已是合法 base64，否则按原文本编码
    try:
        raw = base64.b64decode(s.encode("ascii"), validate=True)
        if raw.lstrip().startswith((b"{", b"[")):
            return s
    except Exception:
        pass
    return base64.b64encode(s.encode("utf-8")).decode("ascii")


def _parse_oss_xml_error(body: bytes) -> tuple[str, str]:
    if not body:
        return "", ""
    try:
        root = ET.fromstring(body)
        code = (root.findtext("Code") or "").strip()
        msg = (root.findtext("Message") or "").strip()
        return code, msg
    except Exception:
        return "", body[:200].decode("utf-8", errors="replace").strip()


def _sign_oss_v1(
    *,
    method: str,
    bucket: str,
    object_key: str,
    headers: Mapping[str, str],
    query_params: Optional[Mapping[str, Any]],
    access_key_id: str,
    access_key_secret: str,
) -> str:
    """计算 Aliyun OSS V1 Authorization 头（HMAC-SHA1）。"""
    h_low = {k.lower().strip(): str(v).strip() for k, v in headers.items()}
    c_md5 = h_low.get("content-md5", "")
    c_type = h_low.get("content-type", "")
    date_s = h_low.get("date", "")

    oss_hdrs = sorted((k, v) for k, v in h_low.items() if k.startswith("x-oss-"))
    canon_oss = "".join(f"{k}:{v}\n" for k, v in oss_hdrs)

    canon_res = f"/{bucket}/{object_key.lstrip('/')}"
    if query_params:
        sub_parts: list[str] = []
        for k in sorted(query_params.keys()):
            if k not in _OSS_SIGNED_SUBRESOURCES:
                continue
            v = query_params[k]
            if v is None or v == "":
                sub_parts.append(k)
            else:
                sub_parts.append(f"{k}={v}")
        if sub_parts:
            canon_res += "?" + "&".join(sub_parts)

    string_to_sign = f"{method.upper()}\n{c_md5}\n{c_type}\n{date_s}\n{canon_oss}{canon_res}"
    sig = base64.b64encode(
        hmac.new(access_key_secret.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha1).digest()
    ).decode("ascii")
    return f"OSS {access_key_id}:{sig}"


class OssMultipartClient:
    """
    线程安全直连阿里云 OSS 分片上传客户端：
      - 每线程复用独立直连 HTTPSConnection（绝不读系统代理，绝不经由 P115Gate）；
      - 自动处理 STS 令牌过期刷新（SecurityTokenExpired）与时钟偏移自校准（RequestTimeTooSkewed）；
      - 单片上传支持幂等指数退避重试。
    """

    def __init__(
        self,
        token_provider: Callable[[bool], OssToken],
        *,
        timeout: float = 90.0,
        callback_min_interval: float = 0.25,
    ):
        self._token_provider = token_provider
        self._timeout = max(15.0, float(timeout))
        self._cb_min_interval = max(0.0, float(callback_min_interval))
        self._cb_lock = threading.Lock()
        self._cb_next_at = 0.0
        self._ssl_ctx = ssl.create_default_context()
        try:
            self._ssl_ctx.keylog_filename = None
        except Exception:
            pass
        self._clock_lock = threading.Lock()
        self._clock_offset = 0.0
        self._local = threading.local()
        self._conns_lock = threading.Lock()
        self._all_conns: set[http.client.HTTPSConnection] = set()

    def _pace_callback(self) -> None:
        """对触发 115 callbackUrl 的提交请求做平滑节流（默认 0.25s 间隔），避免多并发小文件同毫秒扎堆打爆 115 回调接口返回 203/-1。"""
        if self._cb_min_interval <= 0.0:
            return
        with self._cb_lock:
            now = time.monotonic()
            wait_s = self._cb_next_at - now
            if wait_s > 0.0:
                self._cb_next_at += self._cb_min_interval
            else:
                self._cb_next_at = now + self._cb_min_interval
                wait_s = 0.0
        if wait_s > 0.0:
            time.sleep(wait_s)

    def interrupt_all(self) -> None:
        """强制打断当前所有在途 OSS socket（shutdown + close），使卡在 send/recv 的上传线程立刻脱困；后续可继续建新连接。"""
        with self._conns_lock:
            conns = list(self._all_conns)
            self._all_conns.clear()
        for c in conns:
            sock = getattr(c, "sock", None)
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            try:
                c.close()
            except Exception:
                pass

    def close(self) -> None:
        self.interrupt_all()

    @staticmethod
    def _tune_socket(conn: http.client.HTTPSConnection) -> None:
        sock = getattr(conn, "sock", None)
        if sock is None:
            return
        try:
            # 仅设 TCP_NODELAY；严禁手动设 SO_SNDBUF，否则在 Linux 下关闭 tcp_wmem 动态发送窗口自动调优
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        except OSError:
            pass
        tcp_user_timeout = getattr(socket, "TCP_USER_TIMEOUT", None)
        if tcp_user_timeout is not None:
            try:
                # Linux 下 30s 未收到 ACK 即断开黑洞连接，避免内核 tcp_retries2 卡死十余分钟
                sock.setsockopt(socket.IPPROTO_TCP, tcp_user_timeout, 30000)
            except OSError:
                pass

    def _get_conn(self, host: str, timeout: float) -> tuple[http.client.HTTPSConnection, bool]:
        cur: Optional[tuple[str, http.client.HTTPSConnection]] = getattr(self._local, "conn_pair", None)
        if cur is not None:
            chost, cconn = cur
            meta: Optional[tuple[float, int]] = getattr(self._local, "conn_meta", None)
            expired = bool(
                meta is not None
                and ((time.monotonic() - meta[0]) >= _MAX_CONN_AGE_SEC or meta[1] >= _MAX_CONN_REQS)
            )
            if chost == host and cconn.sock is not None and not expired:
                cconn.timeout = timeout
                try:
                    cconn.sock.settimeout(timeout)
                    if meta is not None:
                        self._local.conn_meta = (meta[0], meta[1] + 1)
                    return cconn, True
                except OSError:
                    pass
            self._drop_local_conn()
        conn = http.client.HTTPSConnection(host, port=443, timeout=timeout, context=self._ssl_ctx)
        self._local.conn_pair = (host, conn)
        self._local.conn_meta = (time.monotonic(), 1)
        with self._conns_lock:
            self._all_conns.add(conn)
        return conn, False

    def _drop_local_conn(self) -> None:
        cur: Optional[tuple[str, http.client.HTTPSConnection]] = getattr(self._local, "conn_pair", None)
        self._local.conn_pair = None
        self._local.conn_meta = None
        if cur is not None:
            _, cconn = cur
            with self._conns_lock:
                self._all_conns.discard(cconn)
            try:
                cconn.close()
            except Exception:
                pass

    def _http_date(self) -> str:
        with self._clock_lock:
            ts = time.time() + self._clock_offset
        return email.utils.formatdate(ts, usegmt=True)

    def _calibrate_clock(self, resp_date_hdr: str) -> bool:
        if not resp_date_hdr:
            return False
        try:
            srv_ts = email.utils.parsedate_to_datetime(resp_date_hdr).timestamp()
            with self._clock_lock:
                self._clock_offset = srv_ts - time.time()
            return True
        except Exception:
            return False

    def _request(
        self,
        method: str,
        bucket: str,
        object_key: str,
        *,
        query_params: Optional[Mapping[str, Any]] = None,
        headers: Optional[Mapping[str, str]] = None,
        body: Optional[bytes | memoryview] = None,
        timeout: Optional[float] = None,
        max_retries: int = 4,
        allow_203: bool = False,
        before_send: Optional[Callable[[int], None]] = None,
        on_progress: Optional[Callable[[int], None]] = None,
        on_attempt_start: Optional[Callable[[], None]] = None,
        stop_check: Optional[Callable[[], bool]] = None,
        min_speed_bps: float = 0.0,
        max_elapsed: float = 0.0,
        recycle_slow_bps: float = 0.0,
    ) -> tuple[int, dict[str, str], bytes]:
        bkt = str(bucket or "").strip()
        okey = str(object_key or "").lstrip("/")
        if not bkt or not okey:
            raise OssError("OSS 请求缺少 bucket 或 object", status_code=400)
        eff_timeout = float(timeout) if (timeout is not None and float(timeout) > 0) else self._timeout
        force_tok = False
        encoded_path = "/" + urllib.parse.quote(okey, safe="/-_.~")
        if query_params:
            q_items = []
            for k in sorted(query_params.keys()):
                v = query_params[k]
                if v is None or v == "":
                    q_items.append(urllib.parse.quote(str(k), safe=""))
                else:
                    q_items.append(f"{urllib.parse.quote(str(k), safe='')}={urllib.parse.quote(str(v), safe='')}")
            if q_items:
                encoded_path += "?" + "&".join(q_items)

        def _check_cancel() -> None:
            if stop_check is not None and stop_check():
                raise OssCancelledError("OSS 上传已取消")

        def _sleep_cancel(sec: float) -> None:
            if stop_check is None:
                time.sleep(sec)
                return
            deadline = time.monotonic() + max(0.0, float(sec))
            while True:
                _check_cancel()
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return
                time.sleep(min(0.2, rem))

        last_exc: Optional[Exception] = None
        for attempt in range(max(1, int(max_retries))):
            _check_cancel()
            tok = self._token_provider(force_tok)
            force_tok = False
            ep = normalize_oss_endpoint(tok.endpoint)
            host = f"{bkt}.{ep}"
            if not host.endswith(".aliyuncs.com"):
                raise OssError(f"目标域名不在 OSS 白名单内: {host!r}", status_code=400)

            req_hdrs: dict[str, str] = {str(k): str(v) for k, v in (headers or {}).items()}
            req_hdrs["Host"] = host
            req_hdrs["Date"] = self._http_date()
            req_hdrs["x-oss-security-token"] = tok.security_token
            req_hdrs.setdefault("Connection", "keep-alive")
            req_hdrs.setdefault("User-Agent", "aliyun-sdk-python/2.18.6")
            if body is not None:
                req_hdrs["Content-Length"] = str(len(body))
            else:
                req_hdrs.setdefault("Content-Length", "0")
            req_hdrs["Authorization"] = _sign_oss_v1(
                method=method,
                bucket=bkt,
                object_key=okey,
                headers=req_hdrs,
                query_params=query_params,
                access_key_id=tok.access_key_id,
                access_key_secret=tok.access_key_secret,
            )

            _check_cancel()
            if before_send is not None and body is not None:
                before_send(len(body))
            if on_attempt_start is not None:
                on_attempt_start()
            conn, reused = self._get_conn(host, eff_timeout)
            attempt_t0 = time.monotonic()
            chunked_send = bool(
                body is not None
                and len(body) > 0
                and (on_progress is not None or stop_check is not None or min_speed_bps > 0 or max_elapsed > 0)
            )
            try:
                if chunked_send:
                    assert body is not None
                    if conn.sock is None:
                        conn.connect()
                        self._tune_socket(conn)
                    conn.putrequest(method.upper(), encoded_path, skip_host=True, skip_accept_encoding=True)
                    for hk, hv in req_hdrs.items():
                        conn.putheader(hk, hv)
                    conn.endheaders()
                    mv_body = memoryview(body)
                    chunk_sz = _SEND_CHUNK_BYTES
                    off_b = 0
                    tot_b = len(mv_body)
                    while off_b < tot_b:
                        _check_cancel()
                        blk = mv_body[off_b : off_b + chunk_sz]
                        conn.send(blk)
                        n_sent = len(blk)
                        off_b += n_sent
                        if on_progress is not None:
                            on_progress(n_sent)
                        _check_cancel()
                        if (min_speed_bps > 0 or max_elapsed > 0) and off_b < tot_b:
                            el_s = time.monotonic() - attempt_t0
                            if max_elapsed > 0 and el_s >= max_elapsed:
                                raise TimeoutError(f"单分片上传总耗时超限 ({el_s:.0f}s >= {max_elapsed:.0f}s)")
                            if (
                                min_speed_bps > 0
                                and tot_b >= _SLOW_CONN_RECYCLE_MIN_BYTES
                                and el_s >= 90.0
                                and (off_b / el_s) < min_speed_bps
                            ):
                                raise TimeoutError(
                                    f"单分片传输持续低速 ({off_b / el_s / 1024:.1f} KiB/s，持续 {el_s:.0f}s)，断开重连"
                                )
                else:
                    if conn.sock is None:
                        conn.connect()
                        self._tune_socket(conn)
                    conn.request(method.upper(), encoded_path, body=body, headers=req_hdrs)
                raw_resp = conn.getresponse()
                status = int(raw_resp.status)
                resp_hdrs = {k.lower(): v for k, v in raw_resp.getheaders()}
                resp_body = raw_resp.read(4 * 1024 * 1024)
                req_el = time.monotonic() - attempt_t0
                slow_conn = bool(
                    recycle_slow_bps > 0
                    and body is not None
                    and len(body) >= _SLOW_CONN_RECYCLE_MIN_BYTES
                    and req_el >= _SLOW_CONN_RECYCLE_MIN_SEC
                    and (len(body) / max(0.001, req_el)) < recycle_slow_bps
                )
                if getattr(raw_resp, "will_close", True) or slow_conn:
                    self._drop_local_conn()
            except OssCancelledError:
                self._drop_local_conn()
                raise
            except (
                http.client.RemoteDisconnected,
                http.client.BadStatusLine,
                http.client.CannotSendRequest,
                http.client.HTTPException,
                BrokenPipeError,
                ConnectionResetError,
                OSError,
            ) as exc:
                self._drop_local_conn()
                if stop_check is not None and stop_check():
                    raise OssCancelledError("OSS 上传已取消") from exc
                last_exc = exc
                if attempt + 1 < max(1, int(max_retries)):
                    delay = 0.2 if (reused and attempt == 0) else (min(15.0, 0.8 * (2 ** attempt)) + random.uniform(0.05, 0.4))
                    _sleep_cancel(delay)
                    continue
                raise OssError(f"OSS {method} 网络错误 ({host}): {exc}", status_code=0, retryable=True) from exc
            except BaseException:
                self._drop_local_conn()
                raise

            if status in (200, 204) or (allow_203 and status == 203):
                return status, resp_hdrs, resp_body

            oss_code, oss_msg = _parse_oss_xml_error(resp_body)
            if oss_code == "RequestTimeTooSkewed" and attempt + 1 < max(1, int(max_retries)):
                if self._calibrate_clock(resp_hdrs.get("date", "")):
                    continue
            if (
                status == 403
                and oss_code in ("SecurityTokenExpired", "InvalidAccessKeyId", "AccessDenied")
                and attempt + 1 < max(1, int(max_retries))
            ):
                force_tok = True
                _sleep_cancel(0.4)
                continue
            retryable = status in (408, 429, 500, 502, 503, 504) or oss_code in ("InternalError", "ServiceUnavailable", "SlowDown")
            if retryable and attempt + 1 < max(1, int(max_retries)):
                _sleep_cancel(min(20.0, 1.0 * (2 ** attempt)) + random.uniform(0.1, 0.5))
                continue
            raise OssError(
                f"OSS {method} 失败 (HTTP {status} {oss_code}): {oss_msg}".strip(),
                status_code=status,
                oss_code=oss_code,
                retryable=retryable,
            )

        raise OssError(f"OSS {method} 重试次数耗尽: {last_exc}", status_code=0, retryable=True)

    def initiate(
        self,
        bucket: str,
        object_key: str,
        *,
        content_type: str = "application/octet-stream",
        enable_sha1: bool = True,
        sequential: bool = True,
    ) -> str:
        """
        发起分片上传会话，返回 uploadId。
        115 回调 completeupload.php 依赖阿里云 OSS 服务端回传 sha1=${sha1}，
        因此默认开启 sequential + x-oss-enable-sha1（开启后单文件分片须按序上传）。
        """
        qp: dict[str, str] = {"uploads": ""}
        if sequential:
            qp["sequential"] = ""
        if enable_sha1:
            qp["x-oss-enable-sha1"] = ""
        _st, _hdrs, body = self._request(
            "POST",
            bucket,
            object_key,
            query_params=qp,
            headers={"Content-Type": content_type},
            max_retries=4,
        )
        try:
            root = ET.fromstring(body)
            for elem in root.iter():
                if elem.tag.endswith("UploadId") and elem.text:
                    return elem.text.strip()
        except Exception as exc:
            raise OssError(f"解析 InitiateMultipartUpload XML 失败: {exc}", status_code=200) from exc
        raise OssError("InitiateMultipartUpload 响应缺少 UploadId", status_code=200)

    def upload_part(
        self,
        bucket: str,
        object_key: str,
        upload_id: str,
        part_no: int,
        data: bytes | memoryview,
        *,
        md5_b64: str = "",
        timeout: float = 120.0,
        before_send: Optional[Callable[[int], None]] = None,
        on_progress: Optional[Callable[[int], None]] = None,
        on_attempt_start: Optional[Callable[[], None]] = None,
        stop_check: Optional[Callable[[], bool]] = None,
        min_speed_bps: float = 0.0,
        max_elapsed: float = 0.0,
        recycle_slow_bps: float = _SLOW_CONN_RECYCLE_BPS,
    ) -> str:
        """幂等上传单个分片（携带 Content-MD5 端到端校验），每次实际发送（含重试）前均触发 before_send 记账。"""
        if not md5_b64:
            md5_b64 = base64.b64encode(hashlib.md5(data).digest()).decode("ascii")
        try:
            _st, hdrs, _body = self._request(
                "PUT",
                bucket,
                object_key,
                query_params={"partNumber": str(int(part_no)), "uploadId": str(upload_id)},
                headers={"Content-Type": "application/octet-stream", "Content-MD5": md5_b64},
                body=data,
                timeout=timeout,
                max_retries=4,
                before_send=before_send,
                on_progress=on_progress,
                on_attempt_start=on_attempt_start,
                stop_check=stop_check,
                min_speed_bps=min_speed_bps,
                max_elapsed=max_elapsed,
                recycle_slow_bps=recycle_slow_bps,
            )
        except OssError as exc:
            if exc.oss_code != "PartAlreadyExist":
                raise
            return self._confirm_stored_part(bucket, object_key, upload_id, int(part_no), data)
        etag = str(hdrs.get("etag") or "").strip()
        if not etag:
            raise OssError(f"UploadPart #{part_no} 响应缺少 ETag", status_code=200)
        return etag if etag.startswith('"') else f'"{etag}"'

    def _confirm_stored_part(
        self, bucket: str, object_key: str, upload_id: str, part_no: int, data: bytes | memoryview
    ) -> str:
        """
        sequential 会话拒绝覆盖（409 PartAlreadyExist），多为首发已落盘、响应丢失后重发：
        以 ListParts 为准，大小与 MD5 都一致才返回 ETag。ListParts 自身失败时沿用其状态码，调用方可保留会话续传。
        """
        try:
            parts = self.list_parts(bucket, object_key, upload_id)
        except OssError as exc:
            raise OssError(
                f"UploadPart #{part_no} 已存在 (409)，ListParts 对账失败: {exc}",
                status_code=exc.status_code,
                oss_code=exc.oss_code,
                retryable=exc.retryable,
            ) from exc
        md5_hex = hashlib.md5(data).hexdigest()
        for pno, etag, size in parts:
            if pno == part_no and size == len(data) and etag.strip('"').lower() == md5_hex:
                return etag
        raise OssError(
            f"UploadPart #{part_no} 已存在 (409)，对账发现 OSS 分片缺失或与本机内容不一致，放弃本次分片会话",
            status_code=409,
            oss_code="PartAlreadyExist",
        )

    def list_parts(self, bucket: str, object_key: str, upload_id: str) -> list[tuple[int, str, int]]:
        """分页列出该 uploadId 在 OSS 已落盘的所有分片 [(part_no, etag, size), ...]，用于断点续传对账。"""
        out: list[tuple[int, str, int]] = []
        marker = "0"
        while True:
            params: dict[str, str] = {"uploadId": str(upload_id), "max-parts": "1000"}
            if marker and marker != "0":
                params["part-number-marker"] = marker
            _st, _hdrs, body = self._request(
                "GET",
                bucket,
                object_key,
                query_params=params,
                max_retries=3,
            )
            try:
                root = ET.fromstring(body)
            except Exception as exc:
                raise OssError(f"解析 ListParts XML 失败: {exc}", status_code=200) from exc
            ns = ""
            if root.tag.startswith("{"):
                ns = root.tag.split("}", 1)[0] + "}"
            for part_el in root.findall(f"{ns}Part"):
                pno = int(part_el.findtext(f"{ns}PartNumber") or 0)
                etag = str(part_el.findtext(f"{ns}ETag") or "").strip()
                sz = int(part_el.findtext(f"{ns}Size") or 0)
                if pno > 0 and etag:
                    out.append((pno, etag if etag.startswith('"') else f'"{etag}"', sz))
            trunc = str(root.findtext(f"{ns}IsTruncated") or "").strip().lower() == "true"
            next_m = str(root.findtext(f"{ns}NextPartNumberMarker") or "").strip()
            if not trunc or not next_m or next_m == marker:
                break
            marker = next_m
        out.sort(key=lambda x: x[0])
        return out

    def complete(
        self,
        bucket: str,
        object_key: str,
        upload_id: str,
        parts: Sequence[tuple[int, str]],
        *,
        callback: str = "",
        callback_var: str = "",
        max_retries: int = 2,
    ) -> dict[str, Any]:
        """合并全部已上传分片并触发 115 回调注册文件；若返回 HTTP 203 CallbackFailed 明确抛出 OssError(203)。"""
        sorted_parts = sorted(((int(pno), str(et)) for pno, et in parts), key=lambda x: x[0])
        xml_lines = ["<CompleteMultipartUpload>"]
        for pno, et in sorted_parts:
            et_q = et if et.startswith('"') else f'"{et}"'
            xml_lines.append(f"<Part><PartNumber>{pno}</PartNumber><ETag>{et_q}</ETag></Part>")
        xml_lines.append("</CompleteMultipartUpload>")
        xml_body = "".join(xml_lines).encode("utf-8")

        hdrs: dict[str, str] = {"Content-Type": "application/xml"}
        cb_b64 = ensure_b64_json(callback)
        cbv_b64 = ensure_b64_json(callback_var)
        if cb_b64:
            hdrs["x-oss-callback"] = cb_b64
        if cbv_b64:
            hdrs["x-oss-callback-var"] = cbv_b64
        if cb_b64:
            self._pace_callback()

        status, _rhdrs, body = self._request(
            "POST",
            bucket,
            object_key,
            query_params={"uploadId": str(upload_id)},
            headers=hdrs,
            body=xml_body,
            timeout=120.0,
            max_retries=max_retries,
            allow_203=True,
        )
        if status == 203:
            code, msg = _parse_oss_xml_error(body)
            raise OssError(
                f"OSS 合并成功但 115 回调失败 (HTTP 203 {code}): {msg}",
                status_code=203,
                oss_code=code or "CallbackFailed",
                retryable=False,
            )
        parsed = _parse_115_callback_body(body)
        if not parsed.get("ok", True):
            raise OssError(
                f"115 上传回调返回 state=false: {str(parsed.get('raw') or '')[:160]}",
                status_code=203,
                oss_code="CallbackStateFalse",
                retryable=False,
            )
        return parsed

    def put_object_simple(
        self,
        bucket: str,
        object_key: str,
        data: bytes | memoryview,
        *,
        callback: str = "",
        callback_var: str = "",
        md5_b64: str = "",
        before_send: Optional[Callable[[int], None]] = None,
        on_progress: Optional[Callable[[int], None]] = None,
        on_attempt_start: Optional[Callable[[], None]] = None,
        stop_check: Optional[Callable[[], bool]] = None,
    ) -> dict[str, Any]:
        """小文件（<4 MiB）单次 PUT + callback 一步完成上传（每次重试发送前均触发 before_send 记账）。"""
        if not md5_b64:
            md5_b64 = base64.b64encode(hashlib.md5(data).digest()).decode("ascii")
        hdrs: dict[str, str] = {
            "Content-Type": "application/octet-stream",
            "Content-MD5": md5_b64,
        }
        cb_b64 = ensure_b64_json(callback)
        cbv_b64 = ensure_b64_json(callback_var)
        if cb_b64:
            hdrs["x-oss-callback"] = cb_b64
        if cbv_b64:
            hdrs["x-oss-callback-var"] = cbv_b64
        if cb_b64:
            self._pace_callback()
        status, _rhdrs, body = self._request(
            "PUT",
            bucket,
            object_key,
            headers=hdrs,
            body=data,
            timeout=90.0,
            max_retries=3,
            allow_203=True,
            before_send=before_send,
            on_progress=on_progress,
            on_attempt_start=on_attempt_start,
            stop_check=stop_check,
        )
        if status == 203:
            code, msg = _parse_oss_xml_error(body)
            raise OssError(
                f"OSS 小文件 PUT 成功但 115 回调失败 (HTTP 203 {code}): {msg}",
                status_code=203,
                oss_code=code or "CallbackFailed",
                retryable=False,
            )
        parsed = _parse_115_callback_body(body)
        if not parsed.get("ok", True):
            raise OssError(
                f"115 小文件上传回调返回 state=false: {str(parsed.get('raw') or '')[:160]}",
                status_code=203,
                oss_code="CallbackStateFalse",
                retryable=False,
            )
        return parsed

    def abort(self, bucket: str, object_key: str, upload_id: str) -> bool:
        """中止并清理 OSS 分片会话（NoSuchUpload 视为已清理返回 True）。"""
        if not bucket or not object_key or not upload_id:
            return True
        try:
            self._request(
                "DELETE",
                bucket,
                object_key,
                query_params={"uploadId": str(upload_id)},
                timeout=30.0,
                max_retries=2,
            )
            return True
        except OssError as exc:
            if exc.status_code == 404 or exc.oss_code == "NoSuchUpload":
                return True
            return False


def _parse_115_callback_body(body: bytes) -> dict[str, Any]:
    if not body:
        return {"ok": True, "file_id": "", "pickcode": "", "raw": {}}
    try:
        obj = json.loads(body.decode("utf-8", errors="replace"))
    except Exception:
        return {"ok": True, "file_id": "", "pickcode": "", "raw": {}}
    if not isinstance(obj, Mapping):
        return {"ok": True, "file_id": "", "pickcode": "", "raw": {}}
    data = obj.get("data") if isinstance(obj.get("data"), Mapping) else {}
    fid = str(data.get("file_id") or data.get("fid") or obj.get("file_id") or obj.get("fid") or "").strip()
    pc = str(data.get("pick_code") or data.get("pickcode") or obj.get("pick_code") or obj.get("pickcode") or "").strip()
    return {
        "ok": bool(obj.get("state", True)),
        "file_id": fid,
        "pickcode": pc,
        "raw": dict(obj),
    }


__all__ = [
    "DEFAULT_OSS_ENDPOINT",
    "MIN_PART_SIZE",
    "SIMPLE_PUT_THRESHOLD",
    "OssCancelledError",
    "OssError",
    "OssToken",
    "OssMultipartClient",
    "compute_part_size",
    "ensure_b64_json",
    "normalize_oss_endpoint",
    "parse_oss_expiration",
]
