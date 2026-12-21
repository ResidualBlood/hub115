# -*- coding: utf-8 -*-
"""
统一只读 Range 上游抽象（RangeSource）：
  - P115RangeSource   : 内部固定 UA + 15 分钟直链 LRU 缓存 + 闭区间 HTTP Range（直连 CDN、自动跟随 302、403 自动刷新一次）
  - GDriveRangeSource : 复用 GDriveClient.open_stream（天然继承该盘直连/HTTP/SOCKS5 代理、OAuth 自动续期与域名白名单），
                        顺序读复用同一连接、发生 Seek 立即 abort() 防多余流量。
"""

from __future__ import annotations

import http.client
import ssl
import threading
import time
import urllib.parse
from collections import OrderedDict
from typing import Any, Optional, Protocol

from ..clouds.gdrive.api import GDriveClient
from ..drive.service import DriveService

_PROBE_115_UA = "hub115-mediainfo-probe/1.0"
_LINK_CACHE_TTL = 900.0  # 15 分钟
_LINK_CACHE_MAX = 128

_LINK_LOCK = threading.Lock()
_P115_LINK_CACHE: OrderedDict[str, tuple[str, dict[str, str], float]] = OrderedDict()


class RangeSourceError(RuntimeError):
    pass


class RangeSource(Protocol):
    size: int

    def read_range(self, offset: int, length: int) -> bytes: ...

    def close(self) -> None: ...


def _get_cached_115_link(pickcode: str) -> Optional[tuple[str, dict[str, str]]]:
    now = time.monotonic()
    with _LINK_LOCK:
        hit = _P115_LINK_CACHE.get(pickcode)
        if hit is None:
            return None
        if now >= hit[2]:
            _P115_LINK_CACHE.pop(pickcode, None)
            return None
        _P115_LINK_CACHE.move_to_end(pickcode)
        return hit[0], dict(hit[1])


def _put_cached_115_link(pickcode: str, url: str, headers: dict[str, str]) -> None:
    exp = time.monotonic() + _LINK_CACHE_TTL
    with _LINK_LOCK:
        _P115_LINK_CACHE[pickcode] = (url, dict(headers), exp)
        _P115_LINK_CACHE.move_to_end(pickcode)
        while len(_P115_LINK_CACHE) > _LINK_CACHE_MAX:
            _P115_LINK_CACHE.popitem(last=False)


def _evict_cached_115_link(pickcode: str) -> None:
    with _LINK_LOCK:
        _P115_LINK_CACHE.pop(pickcode, None)


def _http_range_get_direct(
    url: str,
    start: int,
    end: int,
    *,
    headers: dict[str, str],
    timeout: float = 20.0,
    max_redirects: int = 5,
) -> tuple[int, bytes]:
    """直连（不走系统代理）发闭区间 HTTP Range GET，手动跟随 302/307 保留 Range 与 UA（跨主机重定向剥离 Cookie/Authorization）。"""
    cur_url = url
    orig_host = (urllib.parse.urlsplit(url).hostname or "").lower()
    ssl_ctx = ssl.create_default_context()
    for _ in range(max_redirects + 1):
        u = urllib.parse.urlsplit(cur_url)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise RangeSourceError("115 CDN 链接协议非法")
        same_host = (u.hostname.lower() == orig_host)
        port = u.port or (443 if u.scheme == "https" else 80)
        path_q = (u.path or "/") + (f"?{u.query}" if u.query else "")
        conn: http.client.HTTPConnection
        if u.scheme == "https":
            conn = http.client.HTTPSConnection(u.hostname, port, timeout=timeout, context=ssl_ctx)
        else:
            conn = http.client.HTTPConnection(u.hostname, port, timeout=timeout)
        try:
            req_hdrs: dict[str, str] = {}
            for k, v in headers.items():
                if not same_host and k.lower() in ("cookie", "authorization"):
                    continue
                req_hdrs[k] = v
            req_hdrs["Range"] = f"bytes={start}-{end}"
            req_hdrs["Accept-Encoding"] = "identity"
            req_hdrs["Connection"] = "close"
            conn.request("GET", path_q, headers=req_hdrs)
            resp = conn.getresponse()
            st = int(resp.status)
            if st in (301, 302, 303, 307, 308):
                loc = resp.getheader("Location") or ""
                resp.read()
                if not loc:
                    raise RangeSourceError(f"115 CDN 重定向缺少 Location ({st})")
                cur_url = urllib.parse.urljoin(cur_url, loc)
                continue
            if st in (200, 206):
                want = max(0, end - start + 1)
                if st == 200 and start > 0:
                    # 极少数不支持 Range 的源兜底：跳过前 start 字节（仅限小偏移）
                    if start > 8 * 1024 * 1024:
                        raise RangeSourceError("上游不支持 HTTP Range 请求")
                    skip = start
                    while skip > 0:
                        ck = resp.read(min(65536, skip))
                        if not ck:
                            break
                        skip -= len(ck)
                buf = bytearray()
                while len(buf) < want:
                    ck = resp.read(min(262144, want - len(buf)))
                    if not ck:
                        break
                    buf.extend(ck)
                return st, bytes(buf)
            resp.read()
            return st, b""
        finally:
            try:
                conn.close()
            except Exception:
                pass
    raise RangeSourceError("115 CDN 重定向次数过多")


class P115RangeSource:
    """115 闭区间有界 Range 读取源（自动缓存直链 15m，403/401 仅刷新重取一次）。"""

    def __init__(self, drive_service: DriveService, *, pickcode: str, size: int):
        self._svc = drive_service
        self._pc = str(pickcode)
        self.size = max(0, int(size))
        self._url = ""
        self._hdrs: dict[str, str] = {}
        self._lock = threading.Lock()

    def _ensure_link(self, *, force_refresh: bool = False) -> tuple[str, dict[str, str]]:
        if not force_refresh and self._url:
            return self._url, self._hdrs
        if not force_refresh:
            hit = _get_cached_115_link(self._pc)
            if hit is not None:
                self._url, self._hdrs = hit
                return self._url, self._hdrs
        if force_refresh:
            _evict_cached_115_link(self._pc)
        dl = self._svc.probe_download_url(self._pc, user_agent=_PROBE_115_UA)
        url = str(dl["url"])
        hdrs = dict(dl.get("headers") or {})
        if not any(k.lower() == "user-agent" for k in hdrs):
            hdrs["User-Agent"] = _PROBE_115_UA
        _put_cached_115_link(self._pc, url, hdrs)
        self._url, self._hdrs = url, hdrs
        return url, hdrs

    def read_range(self, offset: int, length: int) -> bytes:
        if self.size <= 0 or offset >= self.size or length <= 0:
            return b""
        end = min(self.size - 1, offset + length - 1)
        with self._lock:
            url, hdrs = self._ensure_link(force_refresh=False)
            st, data = _http_range_get_direct(url, offset, end, headers=hdrs)
            if st in (401, 403, 410):
                url, hdrs = self._ensure_link(force_refresh=True)
                st, data = _http_range_get_direct(url, offset, end, headers=hdrs)
            if st not in (200, 206):
                raise RangeSourceError(f"115 CDN Range 读取失败 (HTTP {st})")
            return data

    def close(self) -> None:
        pass


class GDriveRangeSource:
    """Google Drive 流式 Range 读取源（复用代理配置与 OAuth，顺序读保活、Seek 立即 abort）。"""

    def __init__(self, client: GDriveClient, *, file_id: str, size: int):
        self._cli = client
        self._fid = str(file_id)
        self.size = max(0, int(size))
        self._lock = threading.Lock()
        self._stream: Any = None
        self._cur_off: int = -1

    def _abort_stream(self) -> None:
        st = self._stream
        self._stream = None
        self._cur_off = -1
        if st is not None:
            try:
                st.abort()
            except Exception:
                try:
                    st.close()
                except Exception:
                    pass

    def read_range(self, offset: int, length: int) -> bytes:
        if self.size <= 0 or offset >= self.size or length <= 0:
            return b""
        want = min(length, self.size - offset)
        with self._lock:
            if self._stream is None or self._cur_off != offset:
                self._abort_stream()
                self._stream = self._cli.open_stream(
                    self._fid,
                    offset=offset,
                    expected_size=self.size,
                    timeout=25.0,
                )
                self._cur_off = offset
            buf = bytearray()
            while len(buf) < want:
                chunk = self._stream.read(min(262144, want - len(buf)))
                if not chunk:
                    self._abort_stream()
                    break
                buf.extend(chunk)
                self._cur_off += len(chunk)
            if self._cur_off >= self.size:
                self._abort_stream()
            return bytes(buf)

    def close(self) -> None:
        with self._lock:
            self._abort_stream()


class StorageMountRangeSource:
    """本地 / SMB / SFTP 统一挂载存储只读 Range 读取源（复用 StorageDriver.open_read）。"""

    def __init__(self, driver: Any, *, rel_path: str, size: int):
        self._drv = driver
        self._rel = str(rel_path)
        self.size = max(0, int(size))
        self._lock = threading.Lock()
        self._rh: Any = None

    def read_range(self, offset: int, length: int) -> bytes:
        if self.size <= 0 or offset >= self.size or length <= 0:
            return b""
        want = min(int(length), self.size - int(offset))
        with self._lock:
            if self._rh is None:
                self._rh = self._drv.open_read(self._rel, self.size)
            out = bytearray()
            while len(out) < want:
                chunk = self._rh.read_at(int(offset) + len(out), want - len(out))
                if not chunk:
                    break
                out.extend(chunk)
            return bytes(out)

    def close(self) -> None:
        with self._lock:
            rh = self._rh
            self._rh = None
        if rh is not None:
            try:
                rh.close()
            except Exception:
                pass


class P115ClientRangeSource:
    """挂载 115 副账号闭区间有界 Range 读取源（复用该账号独立 P115ApiClient，与主账号隔离）。"""

    def __init__(self, api: Any, *, pickcode: str, size: int):
        self._api = api
        self._pc = str(pickcode)
        self.size = max(0, int(size))
        self._url = ""
        self._hdrs: dict[str, str] = {}
        self._lock = threading.Lock()

    def _ensure_link(self, *, force_refresh: bool = False) -> tuple[str, dict[str, str]]:
        if not force_refresh and self._url:
            return self._url, self._hdrs
        url_obj = self._api.get_download_url(self._pc, user_agent=_PROBE_115_UA, strict=True)
        url = str(url_obj or "").strip()
        if not url:
            raise RangeSourceError("获取 115 下载直链失败")
        hdrs = dict(getattr(url_obj, "headers", None) or {})
        if not any(k.lower() == "user-agent" for k in hdrs):
            hdrs["User-Agent"] = _PROBE_115_UA
        self._url, self._hdrs = url, hdrs
        return url, hdrs

    def read_range(self, offset: int, length: int) -> bytes:
        if self.size <= 0 or offset >= self.size or length <= 0:
            return b""
        end = min(self.size - 1, offset + length - 1)
        with self._lock:
            url, hdrs = self._ensure_link(force_refresh=False)
            st, data = _http_range_get_direct(url, offset, end, headers=hdrs)
            if st in (401, 403, 410):
                url, hdrs = self._ensure_link(force_refresh=True)
                st, data = _http_range_get_direct(url, offset, end, headers=hdrs)
            if st not in (200, 206):
                raise RangeSourceError(f"115 CDN Range 读取失败 (HTTP {st})")
            return data

    def close(self) -> None:
        pass


__all__ = ["RangeSource", "RangeSourceError", "P115RangeSource", "P115ClientRangeSource", "GDriveRangeSource", "StorageMountRangeSource"]
