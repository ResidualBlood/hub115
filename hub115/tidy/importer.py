# -*- coding: utf-8 -*-
"""
在线离线元数据库安全导入器（importer.py）：
  - 防 SSRF：仅允许 http/https、禁止 user:pass@、解析全部 A/AAAA 拒绝私网/回环/链路本地/组播/保留地址
    （除非管理员手工在 config.json 开启 tidy.metadb.allow_private_urls）、IP 钉扎连接防 DNS rebinding、
    手动跟随重定向最多 5 跳且逐跳重检（禁 https -> http 降级）；
  - 磁盘空间预检 + 边下载边计算 SHA-256 + 下载/解压双体积上限；
  - 魔数自动识别（SQLite / gzip / zip / xz）；zip 严格防 zip-slip（仅限单一 .sqlite/.db 成员且永不按成员名落盘）
    与防 zip-bomb（解压比上限 200:1 + 解压体积硬上限）；
  - 导入后执行 PRAGMA quick_check + 核心表与无触发器安全白名单校验 + 可选本地沉淀迁移 + 原子切换。
"""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import lzma
import os
import shutil
import socket
import ssl
import time
import urllib.parse
import zipfile
import zlib
from pathlib import Path
from typing import Any, Callable, Optional

from ..clouds.net.proxy import open_https_connection
from ..core.config import HubConfig
from .engine.metadb_schema_v2 import ROLE_PUBLIC_FP, ROLE_PUBLIC_META
from .guards import TidyError
from .metadb import (
    SQLITE_MAGIC,
    ensure_local_overlay_file,
    invalidate_metadb_status_cache,
    prune_old_managed_versions,
    record_manifest_version,
    verify_sqlite_file,
)
from .net import mask_url_secrets, parse_proxy_url
from .settings import get_tidy_paths

_MAX_REDIRECTS = 5
_MAX_COMPRESS_RATIO = 200.0
_MAX_ZIP_ENTRIES = 64
_MAX_DOWNLOAD_SECONDS = 7200.0
_GZIP_MAGIC = b"\x1f\x8b"
_ZIP_MAGIC = b"PK\x03\x04"
_XZ_MAGIC = b"\xfd7zXZ\x00"
_EXTRA_FORBIDDEN_V4 = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),   # CGNAT / Tailscale / 云厂商内网元数据 (如 100.100.100.200)
    ipaddress.ip_network("192.0.0.0/24"),    # IETF 协议保留
)
_EXTRA_FORBIDDEN_V6 = (
    ipaddress.ip_network("fec0::/10"),       # 历史站点本地地址
)


class ImportCancelledError(RuntimeError):
    """在线导入任务被用户取消。"""


def mask_import_url(raw_url: str) -> str:
    """脱敏记录到 manifest / 日志中的 URL（仅留 scheme + host + 端口，剥离路径 token 与全部 query）。"""
    u = urllib.parse.urlsplit(str(raw_url or "").strip())
    host = u.hostname or ""
    port_s = f":{u.port}" if u.port else ""
    return f"{u.scheme}://{host}{port_s}/..."


def _is_forbidden_ip(ip_str: str) -> bool:
    ip = ipaddress.ip_address(ip_str)
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return _is_forbidden_ip(str(ip.ipv4_mapped))
        if ip.sixtofour is not None and _is_forbidden_ip(str(ip.sixtofour)):
            return True
        if ip.teredo is not None:
            srv, cli = ip.teredo
            if _is_forbidden_ip(str(srv)) or _is_forbidden_ip(str(cli)):
                return True
        if any(ip in net for net in _EXTRA_FORBIDDEN_V6):
            return True
    elif isinstance(ip, ipaddress.IPv4Address):
        if any(ip in net for net in _EXTRA_FORBIDDEN_V4):
            return True
    if not ip.is_global:
        return True
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_import_url(raw_url: str, *, allow_private: bool = False) -> tuple[urllib.parse.SplitResult, list[str]]:
    """校验导入 URL 格式与目标 IP 安全性，返回 (SplitResult, resolved_ips)。"""
    s = str(raw_url or "").strip()
    if not s or len(s) > 2048:
        raise TidyError("请输入有效的远程下载 URL", status=400)
    u = urllib.parse.urlsplit(s)
    scheme = (u.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise TidyError("仅支持 http:// 或 https:// 协议的远程地址", status=400)
    if u.username or u.password:
        raise TidyError("出于安全考虑禁止在 URL 中嵌入用户名和密码，请改用预签名直链", status=400)
    host = (u.hostname or "").strip()
    if not host:
        raise TidyError("URL 缺少主机名", status=400)
    port = u.port or (443 if scheme == "https" else 80)
    if not (1 <= port <= 65535):
        raise TidyError("URL 端口非法", status=400)

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise TidyError(f"无法解析目标主机 {host}: {exc}", status=400) from exc

    ips: list[str] = []
    seen: set[str] = set()
    for _fam, _tp, _pr, _cn, sockaddr in infos:
        ip_s = str(sockaddr[0])
        if ip_s not in seen:
            seen.add(ip_s)
            ips.append(ip_s)
    if not ips:
        raise TidyError(f"目标主机 {host} 无可用 IP 地址", status=400)

    if not allow_private:
        for ip_s in ips:
            if _is_forbidden_ip(ip_s):
                raise TidyError(
                    f"安全拦截：禁止导入内网/私有/回环地址 ({host} -> {ip_s})。"
                    "如确需从局域网服务器导入，请在 config.json 手动开启 tidy.metadb.allow_private_urls",
                    status=403,
                )
    return u, ips


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """IP 钉扎 HTTPS 连接：直连已校验的 IP，但 TLS SNI 与证书主机校验仍使用原始域名防 DNS rebinding。"""

    def __init__(
        self,
        pinned_ip: str,
        orig_host: str,
        port: int,
        *,
        timeout: float = 30.0,
        context: Optional[ssl.SSLContext] = None,
    ):
        super().__init__(orig_host, port=port, timeout=timeout, context=context)
        self._pinned_ip = pinned_ip
        self._orig_host = orig_host

    def connect(self) -> None:
        raw_sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=self._orig_host)
        except Exception:
            try:
                raw_sock.close()
            except OSError:
                pass
            raise


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, pinned_ip: str, port: int, *, timeout: float = 30.0):
        super().__init__(pinned_ip, port=port, timeout=timeout)


def _open_import_response(
    raw_url: str,
    *,
    allow_private: bool,
    proxy_url: str,
    timeout: float = 30.0,
) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse, str]:
    """防 SSRF 打开远程下载流（手动跟随最多 5 跳重定向并逐跳重检）。"""
    cur_url = raw_url
    prev_scheme = ""
    ssl_ctx = ssl.create_default_context()
    proxy_spec = parse_proxy_url(proxy_url) if str(proxy_url or "").strip() else None

    for hop in range(_MAX_REDIRECTS + 1):
        u, ips = validate_import_url(cur_url, allow_private=allow_private)
        scheme = u.scheme.lower()
        if prev_scheme == "https" and scheme == "http":
            raise TidyError("安全拦截：禁止重定向从 HTTPS 降级为 HTTP", status=403)
        prev_scheme = scheme
        host = u.hostname or ""
        port = u.port or (443 if scheme == "https" else 80)
        path_q = (u.path or "/") + (f"?{u.query}" if u.query else "")
        host_hdr = host if ((scheme == "https" and port == 443) or (scheme == "http" and port == 80)) else f"{host}:{port}"

        headers = {
            "Host": host_hdr,
            "User-Agent": "hub115-metadb-importer/1.0",
            "Accept": "*/*",
            "Accept-Encoding": "identity",
            "Connection": "close",
        }

        conn: Optional[http.client.HTTPConnection] = None
        resp: Optional[http.client.HTTPResponse] = None
        last_exc: Optional[Exception] = None
        req_target = path_q

        if proxy_spec is not None and proxy_spec.type != "direct":
            # 代理模式同样钉扎已校验 IP（HTTP CONNECT 目标写 IP，TLS SNI 与 Host 头仍为原域名防 DNS rebinding）
            pinned_ip = ips[0]
            ip_netloc = f"[{pinned_ip}]:{port}" if ":" in pinned_ip else f"{pinned_ip}:{port}"
            if scheme == "https":
                if proxy_spec.type == "http":
                    # 通过 HTTP CONNECT 隧道直连已校验 IP，再以原域名做 TLS 握手与证书主机校验
                    try:
                        raw_c = http.client.HTTPConnection(proxy_spec.host, proxy_spec.port, timeout=timeout)
                        raw_c.connect()
                        ct_hdrs: dict[str, str] = {"Host": ip_netloc}
                        if proxy_spec.has_auth:
                            import base64

                            cred = base64.b64encode(f"{proxy_spec.user}:{proxy_spec.password}".encode("utf-8")).decode("ascii")
                            ct_hdrs["Proxy-Authorization"] = f"Basic {cred}"
                        raw_c.putrequest("CONNECT", ip_netloc, skip_host=True)
                        for hk, hv in ct_hdrs.items():
                            raw_c.putheader(hk, hv)
                        raw_c.endheaders()
                        ct_resp = raw_c.getresponse()
                        if ct_resp.status != 200:
                            raw_c.close()
                            raise TidyError(f"HTTP 代理 CONNECT 失败 (HTTP {ct_resp.status})", status=502)
                        tls_sock = ssl_ctx.wrap_socket(raw_c.sock, server_hostname=host)
                        conn = http.client.HTTPSConnection(host, port=port, timeout=timeout, context=ssl_ctx)
                        conn.sock = tls_sock
                    except TidyError:
                        raise
                    except Exception as exc:
                        raise TidyError(f"经 HTTP 代理连接失败 ({mask_import_url(cur_url)}): {exc}", status=502) from exc
                else:
                    # SOCKS5 代理通过 RFC1928 IP 型地址直连已校验 IP，再以原域名做 TLS 握手防 DNS rebinding
                    try:
                        import struct as _st

                        raw_s = socket.create_connection((proxy_spec.host, proxy_spec.port), timeout=timeout)
                        try:
                            methods = b"\x00\x02" if proxy_spec.has_auth else b"\x00"
                            raw_s.sendall(b"\x05" + bytes([len(methods)]) + methods)
                            greet = raw_s.recv(2)
                            if len(greet) != 2 or greet[0] != 5 or greet[1] == 0xFF:
                                raise TidyError("SOCKS5 代理认证协商失败", status=502)
                            if greet[1] == 2:
                                ub = proxy_spec.user.encode("utf-8")
                                pb = proxy_spec.password.encode("utf-8")
                                raw_s.sendall(b"\x01" + bytes([len(ub)]) + ub + bytes([len(pb)]) + pb)
                                aresp = raw_s.recv(2)
                                if len(aresp) != 2 or aresp[1] != 0:
                                    raise TidyError("SOCKS5 代理认证失败", status=502)
                            ip_obj = ipaddress.ip_address(pinned_ip)
                            atyp = b"\x01" if ip_obj.version == 4 else b"\x04"
                            raw_s.sendall(b"\x05\x01\x00" + atyp + ip_obj.packed + _st.pack("!H", port))
                            rh = raw_s.recv(4)
                            if len(rh) != 4 or rh[1] != 0:
                                raise TidyError(f"SOCKS5 代理连接目标失败 (code={rh[1] if len(rh) > 1 else -1})", status=502)
                            if rh[3] == 1:
                                raw_s.recv(6)
                            elif rh[3] == 4:
                                raw_s.recv(18)
                            elif rh[3] == 3:
                                dlen = raw_s.recv(1)
                                raw_s.recv((dlen[0] if dlen else 0) + 2)
                            tls_sock = ssl_ctx.wrap_socket(raw_s, server_hostname=host)
                            conn = http.client.HTTPSConnection(host, port=port, timeout=timeout, context=ssl_ctx)
                            conn.sock = tls_sock
                        except Exception:
                            try:
                                raw_s.close()
                            except OSError:
                                pass
                            raise
                    except TidyError:
                        raise
                    except Exception as exc:
                        raise TidyError(f"经 SOCKS5 代理连接失败 ({mask_import_url(cur_url)}): {exc}", status=502) from exc
            elif proxy_spec.type == "http":
                conn = http.client.HTTPConnection(proxy_spec.host, proxy_spec.port, timeout=timeout)
                req_target = f"http://{ip_netloc}{path_q}"
                if proxy_spec.has_auth:
                    import base64

                    cred = base64.b64encode(f"{proxy_spec.user}:{proxy_spec.password}".encode("utf-8")).decode("ascii")
                    headers["Proxy-Authorization"] = f"Basic {cred}"
            else:
                raise TidyError("代理模式下明文 HTTP 链接不受支持，请使用 HTTPS 地址", status=400)
            try:
                conn.request("GET", req_target, headers=headers)
                resp = conn.getresponse()
            except Exception as exc:
                try:
                    conn.close()
                except Exception:
                    pass
                raise TidyError(f"经代理连接远程地址失败 ({mask_import_url(cur_url)}): {exc}", status=502) from exc
        else:
            # 直连逐个尝试全部已校验 IP（兼容双栈主机首地址 IPv6 不可达自动切 IPv4）
            for pinned_ip in ips:
                cand_conn: http.client.HTTPConnection = (
                    _PinnedHTTPSConnection(pinned_ip, host, port, timeout=timeout, context=ssl_ctx)
                    if scheme == "https"
                    else _PinnedHTTPConnection(pinned_ip, port, timeout=timeout)
                )
                try:
                    cand_conn.request("GET", req_target, headers=headers)
                    resp = cand_conn.getresponse()
                    conn = cand_conn
                    break
                except Exception as exc:
                    last_exc = exc
                    try:
                        cand_conn.close()
                    except Exception:
                        pass
            if conn is None or resp is None:
                raise TidyError(f"连接远程地址失败 ({mask_import_url(cur_url)}): {last_exc}", status=502)

        if resp.status in (301, 302, 303, 307, 308):
            loc = resp.getheader("Location") or ""
            try:
                resp.read(1024)
            except Exception:
                pass
            conn.close()
            if not loc:
                raise TidyError(f"远程重定向缺少 Location (HTTP {resp.status})", status=502)
            cur_url = urllib.parse.urljoin(cur_url, loc)
            if hop >= _MAX_REDIRECTS:
                raise TidyError("远程地址重定向次数过多（超过 5 次）", status=502)
            continue

        if resp.status != 200:
            conn.close()
            raise TidyError(f"远程下载返回异常状态码 HTTP {resp.status}", status=502)
        return conn, resp, cur_url

    raise TidyError("远程下载失败", status=502)


def _check_disk_space(target_dir: Path, need_bytes: int) -> None:
    try:
        free = shutil.disk_usage(str(target_dir)).free
    except OSError:
        return
    if free < need_bytes:
        need_gb = need_bytes / (1024**3)
        free_gb = free / (1024**3)
        raise TidyError(
            f"磁盘剩余空间不足（当前可用 {free_gb:.2f} GiB，预计至少需要 {need_gb:.2f} GiB）",
            status=507,
        )


def _extract_to_sqlite(
    raw_part: Path,
    sqlite_part: Path,
    *,
    max_uncompressed_bytes: int,
    progress_fn: Optional[Callable[[str, int, int, float, str], None]] = None,
    cancel_fn: Optional[Callable[[], bool]] = None,
) -> str:
    """按魔数将下载的原始文件解包/直拷为 sqlite_part，返回识别到的格式。"""
    with open(raw_part, "rb") as fp:
        magic = fp.read(16)
    compressed_size = max(1, raw_part.stat().st_size)

    def _chk_cancel() -> None:
        if cancel_fn is not None and cancel_fn():
            raise ImportCancelledError("用户取消在线导入")

    if magic == SQLITE_MAGIC:
        os.replace(raw_part, sqlite_part)
        return "sqlite"

    if magic.startswith(_GZIP_MAGIC):
        dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
        written = 0
        t0 = time.monotonic()
        last_prog = 0.0
        with open(raw_part, "rb") as fin, open(sqlite_part, "wb") as fout:
            while True:
                _chk_cancel()
                chunk = fin.read(256 * 1024)
                if not chunk:
                    break
                buf = chunk
                while buf:
                    _chk_cancel()
                    data = dec.decompress(buf, 1024 * 1024)
                    if data:
                        written += len(data)
                        if written > max_uncompressed_bytes:
                            raise TidyError(f"gzip 解压体积超过上限 ({max_uncompressed_bytes // (1024 * 1024)} MiB)", status=400)
                        if written > 64 * 1024 * 1024 and (written / compressed_size) > _MAX_COMPRESS_RATIO:
                            raise TidyError("安全拦截：gzip 压缩比异常（疑似 zip-bomb）", status=400)
                        fout.write(data)
                        now = time.monotonic()
                        if progress_fn and (now - last_prog) >= 0.8:
                            last_prog = now
                            spd = written / max(0.01, now - t0)
                            progress_fn("decompress", written, 0, spd, "正在流式解压 gzip…")
                    buf = dec.unconsumed_tail
            while True:
                tail = dec.flush(1024 * 1024)
                if not tail:
                    break
                written += len(tail)
                if written > max_uncompressed_bytes:
                    raise TidyError("gzip 解压体积超过上限", status=400)
                fout.write(tail)
            fout.flush()
            os.fsync(fout.fileno())
        return "gzip"

    if magic.startswith(_XZ_MAGIC):
        dec_xz = lzma.LZMADecompressor(memlimit=128 * 1024 * 1024)
        written = 0
        t0 = time.monotonic()
        last_prog = 0.0
        with open(raw_part, "rb") as fin, open(sqlite_part, "wb") as fout:
            while not dec_xz.eof:
                _chk_cancel()
                if dec_xz.needs_input:
                    chunk = fin.read(256 * 1024)
                    if not chunk:
                        break
                else:
                    chunk = b""
                data = dec_xz.decompress(chunk, max_length=1024 * 1024)
                if data:
                    written += len(data)
                    if written > max_uncompressed_bytes:
                        raise TidyError("xz 解压体积超过上限", status=400)
                    if written > 64 * 1024 * 1024 and (written / compressed_size) > _MAX_COMPRESS_RATIO:
                        raise TidyError("安全拦截：xz 压缩比异常", status=400)
                    fout.write(data)
                    now = time.monotonic()
                    if progress_fn and (now - last_prog) >= 0.8:
                        last_prog = now
                        spd = written / max(0.01, now - t0)
                        progress_fn("decompress", written, 0, spd, "正在流式解压 xz…")
            fout.flush()
            os.fsync(fout.fileno())
        return "xz"

    if magic.startswith(_ZIP_MAGIC):
        with zipfile.ZipFile(raw_part, "r") as zf:
            infos = zf.infolist()
            if len(infos) > _MAX_ZIP_ENTRIES:
                raise TidyError(f"安全拦截：ZIP 压缩包内成员数量过多（超过 {_MAX_ZIP_ENTRIES} 项）", status=400)
            cands: list[zipfile.ZipInfo] = []
            for info in infos:
                if info.is_dir():
                    continue
                nm = info.filename
                if nm.startswith(("/", "\\")) or ".." in Path(nm).parts:
                    raise TidyError(f"安全拦截：ZIP 包含非法路径成员 ({nm[:64]})", status=400)
                unix_mode = (info.external_attr >> 16) & 0o170000
                if unix_mode == 0o120000:
                    raise TidyError(f"安全拦截：ZIP 禁止包含符号链接 ({nm[:64]})", status=400)
                if info.flag_bits & 0x1:
                    raise TidyError("暂不支持加密 ZIP 压缩包", status=400)
                # 忽略 macOS 打包附带的 __MACOSX 资源叉元数据文件
                norm_nm = nm.replace("\\", "/")
                base_nm = norm_nm.rsplit("/", 1)[-1]
                if norm_nm.startswith("__MACOSX/") or base_nm.startswith("._"):
                    continue
                if base_nm.lower().endswith((".sqlite", ".db")):
                    cands.append(info)
            if len(cands) != 1:
                raise TidyError(f"ZIP 内必须且仅能包含 1 个 .sqlite/.db 文件（实际检测到 {len(cands)} 个）", status=400)
            target = cands[0]
            if target.file_size > max_uncompressed_bytes:
                raise TidyError(f"ZIP 内数据库体积超过上限 ({max_uncompressed_bytes // (1024 * 1024)} MiB)", status=400)
            declared = max(0, int(target.file_size))
            written = 0
            t0 = time.monotonic()
            last_prog = 0.0
            with zf.open(target, "r") as fin, open(sqlite_part, "wb") as fout:
                while True:
                    _chk_cancel()
                    data = fin.read(256 * 1024)
                    if not data:
                        break
                    written += len(data)
                    if written > max_uncompressed_bytes or (declared > 0 and written > declared):
                        raise TidyError("安全拦截：ZIP 实际解压字节超出声明值或系统上限", status=400)
                    if written > 64 * 1024 * 1024 and (written / compressed_size) > _MAX_COMPRESS_RATIO:
                        raise TidyError("安全拦截：ZIP 压缩比异常（疑似 zip-bomb）", status=400)
                    fout.write(data)
                    now = time.monotonic()
                    if progress_fn and (now - last_prog) >= 0.8:
                        last_prog = now
                        spd = written / max(0.01, now - t0)
                        progress_fn("decompress", written, declared, spd, "正在流式解压 ZIP…")
                fout.flush()
                os.fsync(fout.fileno())
        return "zip"

    raise TidyError("不支持的远程文件格式（仅支持 SQLite / .gz / .zip / .xz）", status=400)


def import_metadb_from_url(
    cfg: HubConfig,
    *,
    job_id: int,
    url: str,
    expected_sha256: str = "",
    use_proxy: bool = False,
    progress_fn: Optional[Callable[[str, int, int, float, str], None]] = None,
    cancel_fn: Optional[Callable[[], bool]] = None,
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    """
    从远程 URL 流式下载、解压、执行完整性与防泄漏审计闸门并导入为版本化托管公共包
    （自动识别 ctmdb 公共元数据包或 ctmdb_fp 公共指纹包，永不改动 ctmdb_local.sqlite）。
    返回 {"managed_file", "dataset_role", "format", "download_bytes", "sha256", "stats"}。
    """
    paths = get_tidy_paths(cfg, ensure=True)
    mdb_cfg = cfg.tidy.metadb
    max_dl_bytes = int(mdb_cfg.max_download_mb) * 1024 * 1024
    max_uncomp_bytes = int(mdb_cfg.max_uncompressed_mb) * 1024 * 1024
    exp_sha = str(expected_sha256 or "").strip().lower()
    if exp_sha and (len(exp_sha) != 64 or any(c not in "0123456789abcdef" for c in exp_sha)):
        raise TidyError("期望 SHA-256 格式非法（须为 64 位十六进制字符串）", status=400)

    proxy_str = cfg.tidy.proxy if use_proxy else ""
    masked_u = mask_import_url(url)
    log(f"[在线导入] 开始拉取远程公开数据集: {masked_u} (代理={'开' if (use_proxy and proxy_str) else '关'})")
    if progress_fn:
        progress_fn("connect", 0, 0, 0.0, "正在校验地址并建立连接…")

    raw_part = paths.downloads_dir / f"import_{int(job_id)}.raw.part"
    sqlite_part = paths.metadb_dir / f"ctmdb.import_{int(job_id)}.sqlite.part"
    final_path_holder: list[Optional[Path]] = [None]

    def _cleanup() -> None:
        targets = [raw_part, sqlite_part, Path(str(sqlite_part) + "-wal"), Path(str(sqlite_part) + "-shm")]
        fp_final = final_path_holder[0]
        if fp_final is not None:
            targets.extend([fp_final, Path(str(fp_final) + "-wal"), Path(str(fp_final) + "-shm")])
        for p in targets:
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass

    try:
        _cleanup()
        conn, resp, _final_url = _open_import_response(
            url,
            allow_private=mdb_cfg.allow_private_urls,
            proxy_url=proxy_str,
            timeout=30.0,
        )
        try:
            cl_hdr = resp.getheader("Content-Length") or ""
            total_bytes = int(cl_hdr) if cl_hdr.isdigit() else 0
            if total_bytes > max_dl_bytes:
                raise TidyError(
                    f"远程文件大小 ({total_bytes // (1024 * 1024)} MiB) 超过下载上限 ({mdb_cfg.max_download_mb} MiB)",
                    status=400,
                )
            # 预估至少需要的空闲磁盘：已知文件大小则按 2.2 倍预检（保留解压空间），未知则至少 1 GiB
            need_free = max(int(total_bytes * 2.2), 1024 * 1024 * 1024) if total_bytes > 0 else 1024 * 1024 * 1024
            _check_disk_space(paths.root, need_free)

            hasher = hashlib.sha256()
            dl_bytes = 0
            next_disk_check = 256 * 1024 * 1024
            t0 = time.monotonic()
            last_prog = 0.0

            with open(raw_part, "wb") as fout:
                while True:
                    if cancel_fn is not None and cancel_fn():
                        raise ImportCancelledError("用户取消在线导入")
                    if (time.monotonic() - t0) > _MAX_DOWNLOAD_SECONDS:
                        raise TidyError("远程下载总时长超过 2 小时上限，已自动中止", status=504)
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    dl_bytes += len(chunk)
                    if dl_bytes > max_dl_bytes:
                        raise TidyError(f"下载体积超过上限 ({mdb_cfg.max_download_mb} MiB)，已中止", status=400)
                    if dl_bytes >= next_disk_check:
                        _check_disk_space(paths.root, 512 * 1024 * 1024)
                        next_disk_check += 256 * 1024 * 1024
                    hasher.update(chunk)
                    fout.write(chunk)
                    now = time.monotonic()
                    if progress_fn and (now - last_prog) >= 0.8:
                        last_prog = now
                        spd = dl_bytes / max(0.01, now - t0)
                        progress_fn("download", dl_bytes, total_bytes, spd, "正在下载远程离线库…")
                fout.flush()
                os.fsync(fout.fileno())
        finally:
            try:
                conn.close()
            except Exception:
                pass

        actual_sha = hasher.hexdigest()
        log(f"[在线导入] 下载完成: {dl_bytes:,} 字节 | SHA-256={actual_sha[:16]}…")
        if exp_sha and actual_sha != exp_sha:
            raise TidyError(f"SHA-256 校验不匹配（期望 {exp_sha[:16]}…，实际 {actual_sha[:16]}…）", status=400)

        if progress_fn:
            progress_fn("decompress", 0, 0, 0.0, "正在识别格式并解包…")
        _check_disk_space(paths.root, max(dl_bytes * 2, 1024 * 1024 * 1024))
        fmt = _extract_to_sqlite(
            raw_part,
            sqlite_part,
            max_uncompressed_bytes=max_uncomp_bytes,
            progress_fn=progress_fn,
            cancel_fn=cancel_fn,
        )
        if raw_part.exists():
            try:
                raw_part.unlink()
            except OSError:
                pass
        log(f"[在线导入] 格式识别: {fmt}，开始 SQLite 完整性与防泄漏审计闸门 (PRAGMA quick_check + audit-public)...")
        if progress_fn:
            progress_fn("verify", 0, 1, 0.0, "正在执行 SQLite 完整性与防泄漏审计…")
        stats = verify_sqlite_file(sqlite_part, run_quick_check=True, require_no_triggers=True, run_public_audit=True)
        role = str(stats.get("role") or ROLE_PUBLIC_META)
        prefix = "ctmdb_fp" if role == ROLE_PUBLIC_FP else "ctmdb"
        final_name = f"{prefix}.{time.strftime('%Y%m%d_%H%M%S')}.sqlite"
        final_path = paths.metadb_dir / final_name
        if final_path.exists():
            final_name = f"{prefix}.{time.strftime('%Y%m%d_%H%M%S')}_{int(job_id)}.sqlite"
            final_path = paths.metadb_dir / final_name
        log(
            f"[在线导入] 审计通过 ({stats['schema']}): 作品 {stats['counts']['master']:,} | "
            f"指纹 {stats['counts']['sha1']:,}"
        )

        for suf in ("-wal", "-shm", "-journal"):
            wp = Path(str(sqlite_part) + suf)
            if wp.exists():
                try:
                    wp.unlink()
                except OSError:
                    pass
        if progress_fn:
            progress_fn("switch", 0, 1, 0.0, "正在原子切换公开数据集…")
        os.replace(sqlite_part, final_path)
        final_path_holder[0] = final_path
        ensure_local_overlay_file(paths.local_metadb_path)
        final_stats = verify_sqlite_file(final_path, run_quick_check=False, require_no_triggers=False)
        record_manifest_version(
            cfg,
            final_name,
            origin="imported",
            dataset_role=role,
            source_url_masked=masked_u,
            sha256=actual_sha,
            stats=final_stats,
        )
        keep_set = {final_name}
        if cfg.tidy.metadb.mode == "managed":
            if cfg.tidy.metadb.managed_file:
                keep_set.add(cfg.tidy.metadb.managed_file)
            if cfg.tidy.metadb.managed_fp_file:
                keep_set.add(cfg.tidy.metadb.managed_fp_file)
        prune_old_managed_versions(cfg, keep_files=keep_set, max_extra_backups=1)
        invalidate_metadb_status_cache()
        return {
            "managed_file": final_name,
            "dataset_role": role,
            "format": fmt,
            "download_bytes": dl_bytes,
            "sha256": actual_sha,
            "stats": final_stats,
        }
    except Exception:
        _cleanup()
        raise
