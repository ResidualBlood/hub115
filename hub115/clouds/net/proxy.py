# -*- coding: utf-8 -*-
"""
纯 Python 标准库隔离代理连接器（直连 / HTTP CONNECT / SOCKS5 RFC 1928+1929）。

硬性边界：
  1. 绝不读写 os.environ["HTTP_PROXY"/"HTTPS_PROXY"]，绝不调用 urllib.request.getproxies()；
  2. SOCKS5 强制使用 ATYP=0x03（域名交由远端代理节点解析），杜绝本地 DNS 污染与泄露；
  3. 对代理类型、主机名/IP、端口与认证凭据执行严格白名单格式校验，拒绝注入字符；
  4. 分阶段记录 proxy_ms 与 tls_ms，供「测试连接」精确诊断故障环节。
"""

from __future__ import annotations

import base64
import http.client
import ipaddress
import re
import socket
import ssl
import struct
import time
from dataclasses import dataclass, field
from typing import Any, Optional

_VALID_PROXY_TYPES = ("direct", "http", "https", "socks5")
_RFC1123_HOST_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)

_SOCKS5_ERR_MAP: dict[int, str] = {
    0x01: "SOCKS5 代理服务器内部错误",
    0x02: "SOCKS5 代理规则拒绝连接",
    0x03: "目标网络不可达",
    0x04: "目标主机不可达",
    0x05: "目标连接被拒绝",
    0x06: "TTL 超时",
    0x07: "SOCKS5 不支持 CONNECT 命令",
    0x08: "SOCKS5 不支持该地址类型",
}


class ProxyError(RuntimeError):
    """代理配置错误、代理握手失败或 TLS 握手失败（携带明确 stage 供诊断）。"""

    def __init__(self, msg: str, *, stage: str = "proxy"):
        super().__init__(msg)
        self.stage = str(stage or "proxy")


def _validate_host(raw: str) -> str:
    host = str(raw or "").strip()
    if not host:
        raise ProxyError("代理主机地址不能为空", stage="config")
    if "://" in host or "/" in host or any(c in host for c in (" ", "\t", "\r", "\n", "\x00")):
        raise ProxyError("代理主机只允许填写 IP 或域名（不要包含 http:// 或路径）", stage="config")
    # 支持 IPv6 去除方括号形式
    bare = host[1:-1] if (host.startswith("[") and host.endswith("]")) else host
    try:
        ipaddress.ip_address(bare)
        return bare
    except ValueError:
        pass
    if len(host) > 253 or not _RFC1123_HOST_RE.match(host):
        raise ProxyError(f"代理主机格式非法: {host!r}", stage="config")
    return host


def _validate_cred_field(raw: str, label: str) -> str:
    s = str(raw or "")
    if any(c in s for c in ("\r", "\n", "\x00")):
        raise ProxyError(f"代理{label}不能包含换行或控制字符", stage="config")
    if len(s.encode("utf-8")) > 255:
        raise ProxyError(f"代理{label}长度不能超过 255 字节", stage="config")
    return s


@dataclass(frozen=True, slots=True)
class ProxySpec:
    """单云盘独立代理配置（经 validate() 归一化校验后生效）。"""

    type: str = "direct"
    host: str = ""
    port: int = 0
    user: str = ""
    password: str = field(default="", repr=False)

    def validate(self) -> "ProxySpec":
        ptype = str(self.type or "direct").strip().lower()
        if ptype not in _VALID_PROXY_TYPES:
            raise ProxyError(f"不支持的代理类型: {ptype!r}（仅支持 direct / http / socks5）", stage="config")
        if ptype == "https":
            raise ProxyError(
                "HTTPS 代理（TLS-in-TLS）暂未启用；Clash / Mihomo / V2rayN 本地代理请选择 HTTP 或 SOCKS5",
                stage="config",
            )
        if ptype == "direct":
            return ProxySpec(type="direct", host="", port=0, user="", password="")
        host = _validate_host(self.host)
        try:
            port = int(self.port)
        except (TypeError, ValueError) as exc:
            raise ProxyError(f"代理端口必须为整数: {self.port!r}", stage="config") from exc
        if not (1 <= port <= 65535):
            raise ProxyError(f"代理端口超出合法范围 (1-65535): {port}", stage="config")
        user = _validate_cred_field(self.user, "用户名")
        password = _validate_cred_field(self.password, "密码")
        return ProxySpec(type=ptype, host=host, port=port, user=user, password=password)

    @property
    def has_auth(self) -> bool:
        return bool(self.user or self.password)

    def safe_summary(self) -> str:
        if self.type == "direct":
            return "direct"
        return f"{self.type}://{self.host}:{self.port}"


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ProxyError("代理连接在握手阶段被对端关闭", stage="proxy")
        buf.extend(chunk)
    return bytes(buf)


def _format_host_port(host: str, port: int) -> str:
    if ":" in host and not host.startswith("["):
        return f"[{host}]:{port}"
    return f"{host}:{port}"


def _record_timing(sink: Optional[dict[str, Any]], key: str, ms: float) -> None:
    if sink is not None and key not in sink:
        sink[key] = round(max(0.0, ms), 1)


class DirectHTTPSConnection(http.client.HTTPSConnection):
    """直连 HTTPS（记录连接与 TLS 分阶段耗时，绝不读系统代理）。"""

    def __init__(
        self,
        host: str,
        port: int = 443,
        *,
        timeout: float = 20.0,
        context: Optional[ssl.SSLContext] = None,
        timing_sink: Optional[dict[str, Any]] = None,
    ):
        super().__init__(host, port=port, timeout=timeout, context=context)
        self._timing_sink = timing_sink

    def connect(self) -> None:
        raw_sock: Optional[socket.socket] = None
        t0 = time.monotonic()
        try:
            raw_sock = socket.create_connection((self.host, self.port), self.timeout)
            raw_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            _record_timing(self._timing_sink, "proxy_ms", (time.monotonic() - t0) * 1000.0)
        except OSError as exc:
            if raw_sock is not None:
                try:
                    raw_sock.close()
                except OSError:
                    pass
            raise ProxyError(f"直连目标 {self.host}:{self.port} 失败: {exc}", stage="proxy") from exc

        t1 = time.monotonic()
        try:
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)
            _record_timing(self._timing_sink, "tls_ms", (time.monotonic() - t1) * 1000.0)
        except Exception as exc:
            try:
                raw_sock.close()
            except OSError:
                pass
            raise ProxyError(f"与 {self.host} 建立 TLS 失败: {exc}", stage="tls") from exc


class HttpTunnelHTTPSConnection(http.client.HTTPSConnection):
    """通过 HTTP CONNECT 隧道建立 HTTPS 连接（适用于 Clash/Mihomo 7890 等 HTTP 代理）。"""

    def __init__(
        self,
        host: str,
        port: int = 443,
        *,
        proxy: ProxySpec,
        timeout: float = 20.0,
        context: Optional[ssl.SSLContext] = None,
        timing_sink: Optional[dict[str, Any]] = None,
    ):
        super().__init__(host, port=port, timeout=timeout, context=context)
        self._proxy = proxy
        self._timing_sink = timing_sink

    def connect(self) -> None:
        raw_sock: Optional[socket.socket] = None
        t0 = time.monotonic()
        try:
            raw_sock = socket.create_connection((self._proxy.host, self._proxy.port), self.timeout)
            raw_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            target = _format_host_port(self.host, self.port)
            lines = [
                f"CONNECT {target} HTTP/1.1",
                f"Host: {target}",
                "Proxy-Connection: Keep-Alive",
            ]
            if self._proxy.has_auth:
                tok = base64.b64encode(f"{self._proxy.user}:{self._proxy.password}".encode("utf-8")).decode("ascii")
                lines.append(f"Proxy-Authorization: Basic {tok}")
            req_bytes = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")
            raw_sock.sendall(req_bytes)

            # 限制代理响应头读取上限（16 KiB），防恶意或非 HTTP 代理内存耗尽
            resp_buf = bytearray()
            while b"\r\n\r\n" not in resp_buf:
                chunk = raw_sock.recv(4096)
                if not chunk:
                    raise ProxyError("HTTP 代理在 CONNECT 阶段提前断开连接", stage="proxy")
                resp_buf.extend(chunk)
                if len(resp_buf) > 16384:
                    raise ProxyError("HTTP 代理响应头过大（请检查端口是否为 HTTP 代理）", stage="proxy")

            head_end = resp_buf.index(b"\r\n\r\n")
            first_line = resp_buf[:head_end].split(b"\r\n", 1)[0].decode("latin1", errors="replace").strip()
            parts = first_line.split(" ", 2)
            if len(parts) < 2 or not parts[0].upper().startswith("HTTP/"):
                raise ProxyError("HTTP 代理返回非标准响应（请确认代理协议与端口是否正确）", stage="proxy")
            try:
                code = int(parts[1])
            except ValueError as exc:
                raise ProxyError("HTTP 代理响应状态码异常（请确认代理协议与端口是否正确）", stage="proxy") from exc
            if code == 407:
                raise ProxyError("HTTP 代理鉴权失败（HTTP 407），请检查代理用户名与密码", stage="proxy")
            if code != 200:
                raise ProxyError(f"HTTP 代理隧道建立失败 (HTTP {code})", stage="proxy")

            _record_timing(self._timing_sink, "proxy_ms", (time.monotonic() - t0) * 1000.0)
        except ProxyError:
            if raw_sock is not None:
                try:
                    raw_sock.close()
                except OSError:
                    pass
            raise
        except OSError as exc:
            if raw_sock is not None:
                try:
                    raw_sock.close()
                except OSError:
                    pass
            raise ProxyError(
                f"无法连接 HTTP 代理 {self._proxy.host}:{self._proxy.port}: {exc}",
                stage="proxy",
            ) from exc
        except BaseException:
            if raw_sock is not None:
                try:
                    raw_sock.close()
                except OSError:
                    pass
            raise

        t1 = time.monotonic()
        try:
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)
            _record_timing(self._timing_sink, "tls_ms", (time.monotonic() - t1) * 1000.0)
        except Exception as exc:
            try:
                raw_sock.close()
            except OSError:
                pass
            raise ProxyError(f"通过 HTTP 代理建立 TLS 失败 ({self.host}): {exc}", stage="tls") from exc


class Socks5HTTPSConnection(http.client.HTTPSConnection):
    """纯标准库 SOCKS5（RFC 1928 + RFC 1929）HTTPS 连接器，强制 ATYP=0x03 远端解析域名。"""

    def __init__(
        self,
        host: str,
        port: int = 443,
        *,
        proxy: ProxySpec,
        timeout: float = 20.0,
        context: Optional[ssl.SSLContext] = None,
        timing_sink: Optional[dict[str, Any]] = None,
    ):
        super().__init__(host, port=port, timeout=timeout, context=context)
        self._proxy = proxy
        self._timing_sink = timing_sink

    def connect(self) -> None:
        raw_sock: Optional[socket.socket] = None
        t0 = time.monotonic()
        try:
            raw_sock = socket.create_connection((self._proxy.host, self._proxy.port), self.timeout)
            raw_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

            # 1) RFC 1928 方法协商
            if self._proxy.has_auth:
                raw_sock.sendall(b"\x05\x02\x00\x02")
            else:
                raw_sock.sendall(b"\x05\x01\x00")
            ver, method = _recv_exact(raw_sock, 2)
            if ver != 0x05:
                raise ProxyError(f"目标端口并非 SOCKS5 代理 (version={ver})", stage="proxy")
            if method == 0xFF:
                raise ProxyError("SOCKS5 代理拒绝认证方式（可能需要用户名与密码）", stage="proxy")

            # 2) RFC 1929 用户名/密码认证
            if method == 0x02:
                if not self._proxy.has_auth:
                    raise ProxyError("SOCKS5 代理要求用户名与密码认证", stage="proxy")
                u_b = self._proxy.user.encode("utf-8")
                p_b = self._proxy.password.encode("utf-8")
                raw_sock.sendall(b"\x01" + bytes([len(u_b)]) + u_b + bytes([len(p_b)]) + p_b)
                aver, status = _recv_exact(raw_sock, 2)
                if aver != 0x01 or status != 0x00:
                    raise ProxyError("SOCKS5 代理用户名或密码错误", stage="proxy")
            elif method != 0x00:
                raise ProxyError(f"SOCKS5 代理返回不支持的认证方式: 0x{method:02x}", stage="proxy")

            # 3) RFC 1928 CONNECT（强制 ATYP=0x03 远端解析域名，无本地 DNS 泄露）
            try:
                host_b = self.host.encode("idna")
            except UnicodeError as exc:
                raise ProxyError(f"目标域名编码非法: {self.host!r}", stage="proxy") from exc
            if len(host_b) > 255:
                raise ProxyError(f"目标域名超长: {self.host}", stage="proxy")
            req = b"\x05\x01\x00\x03" + bytes([len(host_b)]) + host_b + struct.pack("!H", self.port)
            raw_sock.sendall(req)

            rver, rep, _rsv, atyp = _recv_exact(raw_sock, 4)
            if rver != 0x05:
                raise ProxyError("SOCKS5 代理 CONNECT 响应协议异常", stage="proxy")
            if rep != 0x00:
                desc = _SOCKS5_ERR_MAP.get(rep, f"错误码 0x{rep:02x}")
                raise ProxyError(f"SOCKS5 代理转发失败: {desc}", stage="proxy")

            # 读尽绑定地址字段，确保 TLS 字节流对齐
            if atyp == 0x01:
                _recv_exact(raw_sock, 4 + 2)
            elif atyp == 0x03:
                dlen = _recv_exact(raw_sock, 1)[0]
                _recv_exact(raw_sock, dlen + 2)
            elif atyp == 0x04:
                _recv_exact(raw_sock, 16 + 2)
            else:
                raise ProxyError(f"SOCKS5 代理返回未知地址类型: 0x{atyp:02x}", stage="proxy")

            _record_timing(self._timing_sink, "proxy_ms", (time.monotonic() - t0) * 1000.0)
        except ProxyError:
            if raw_sock is not None:
                try:
                    raw_sock.close()
                except OSError:
                    pass
            raise
        except OSError as exc:
            if raw_sock is not None:
                try:
                    raw_sock.close()
                except OSError:
                    pass
            raise ProxyError(
                f"无法连接 SOCKS5 代理 {self._proxy.host}:{self._proxy.port}: {exc}",
                stage="proxy",
            ) from exc
        except BaseException:
            if raw_sock is not None:
                try:
                    raw_sock.close()
                except OSError:
                    pass
            raise

        t1 = time.monotonic()
        try:
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)
            _record_timing(self._timing_sink, "tls_ms", (time.monotonic() - t1) * 1000.0)
        except Exception as exc:
            try:
                raw_sock.close()
            except OSError:
                pass
            raise ProxyError(f"通过 SOCKS5 代理建立 TLS 失败 ({self.host}): {exc}", stage="tls") from exc


def open_https_connection(
    host: str,
    port: int,
    proxy: ProxySpec,
    *,
    timeout: float = 20.0,
    ssl_context: Optional[ssl.SSLContext] = None,
    timing_sink: Optional[dict[str, Any]] = None,
) -> http.client.HTTPSConnection:
    """按 ProxySpec 工厂创建对应的隔离 HTTPS 连接（绝不读取任何系统环境变量代理）。"""
    spec = proxy.validate()
    if ssl_context is not None:
        ctx = ssl_context
    else:
        ctx = ssl.create_default_context()
        try:
            ctx.keylog_filename = None
        except Exception:
            pass
    if spec.type == "direct":
        return DirectHTTPSConnection(host, port=port, timeout=timeout, context=ctx, timing_sink=timing_sink)
    if spec.type == "http":
        return HttpTunnelHTTPSConnection(host, port=port, proxy=spec, timeout=timeout, context=ctx, timing_sink=timing_sink)
    if spec.type == "socks5":
        return Socks5HTTPSConnection(host, port=port, proxy=spec, timeout=timeout, context=ctx, timing_sink=timing_sink)
    raise ProxyError(f"暂不支持的代理类型: {spec.type}", stage="config")


__all__ = [
    "ProxyError",
    "ProxySpec",
    "DirectHTTPSConnection",
    "HttpTunnelHTTPSConnection",
    "Socks5HTTPSConnection",
    "open_https_connection",
]
