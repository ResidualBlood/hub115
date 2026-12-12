# -*- coding: utf-8 -*-
"""
fMP4（无 mehd/mfra 分片 MP4）极速 MediaInfo 探测加速器（100% 纯 Python 标准库）。

核心防护与优化：
  - 仅作用于 :8098 MediaInfo 网关的 ffprobe/Lavf 偏移 0 请求，绝不修改云盘文件、不影响 :8097 实际播放；
  - 严格校验上游 206 状态码与 Content-Range 起始偏移 + 读长上限，防止异常响应 OOM 或死循环；
  - 全局 8 秒硬 deadline，超时立刻回退标准 302 绝不拖死 Emby 35s 探测上限；
  - 32 MB 流式转发硬上限，防止转码/抽图等长流误走非 seekable 通道；
  - 内存 LRU 缓存已算好的 fMP4 修补头（30 分钟，256 条）+ 普通 MP4 24 小时缓存 + 10 分钟 fallback 负缓存 + 单飞去重 + 4 路并发拉尾信号量。
"""

from __future__ import annotations

import http.client
import re
import struct
import threading
import time
import urllib.parse
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Iterator, Optional

_MP4_EXTS = frozenset({".mp4", ".m4v", ".mov"})
_HEAD_PEEK_BYTES = 32 * 1024
_MAX_MOOV_BYTES = 256 * 1024
_TAIL_FIRST_BYTES = 8 * 1024 * 1024
_TAIL_RETRY_BYTES = 20 * 1024 * 1024
_STREAM_WINDOW_BYTES = 8 * 1024 * 1024
_MAX_PROBE_STREAM_BYTES = 32 * 1024 * 1024
_PREPARE_DEADLINE_SEC = 8.0
_CR_RE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", re.I)

# 限制并发拉尾（最多 4 路同时读尾 8MB，将峰值内存牢牢控制在 ~32~64 MB）
_TAIL_SEMAPHORE = threading.BoundedSemaphore(4)


def is_lavf_mp4_probe(filename: str, user_agent: str, range_header: str) -> bool:
    """仅对 ffprobe/Lavf 发起的、从偏移 0 开始的 MP4 探测请求启用极速检测。"""
    ua_l = (user_agent or "").lower()
    if "lavf/" not in ua_l and "ffprobe" not in ua_l and "ffmpeg" not in ua_l:
        return False
    fn_l = (filename or "").lower()
    if not any(fn_l.endswith(ext) for ext in _MP4_EXTS):
        return False
    rg = (range_header or "").strip().lower()
    if rg and not rg.startswith("bytes=0-"):
        return False
    return True


class NormalMp4Cache:
    """记录已确认非 fMP4 的 pickcode（默认 24 小时）与短暂 fallback 负缓存（10 分钟）。"""

    def __init__(self, *, max_entries: int = 10000, ttl_seconds: float = 86400.0):
        self._lock = threading.Lock()
        self._max = max(256, int(max_entries))
        self._ttl = max(30.0, float(ttl_seconds))
        self._items: dict[str, float] = {}

    def is_normal(self, pickcode: str) -> bool:
        now = time.monotonic()
        with self._lock:
            exp = self._items.get(pickcode)
            if exp is None:
                return False
            if exp <= now:
                self._items.pop(pickcode, None)
                return False
            return True

    def mark_normal(self, pickcode: str, *, ttl: Optional[float] = None) -> None:
        now = time.monotonic()
        eff_ttl = self._ttl if ttl is None else max(30.0, float(ttl))
        with self._lock:
            if len(self._items) >= self._max:
                self._items = {k: v for k, v in self._items.items() if v > now}
                if len(self._items) >= self._max:
                    for k in list(self._items.keys())[: self._max // 4]:
                        self._items.pop(k, None)
            self._items[pickcode] = now + eff_ttl


@dataclass(frozen=True, slots=True)
class CachedFmp4Patch:
    patched_prefix: bytes
    body_start: int
    total_size: int
    virtual_total: int
    duration_sec: float


class Fmp4PatchCache:
    """按 pickcode 缓存已算好的 fMP4 修补头（30 分钟 LRU）并提供单飞去重。"""

    def __init__(self, *, max_entries: int = 256, ttl_seconds: float = 1800.0):
        self._lock = threading.Lock()
        self._max = max(32, int(max_entries))
        self._ttl = max(60.0, float(ttl_seconds))
        self._items: OrderedDict[str, tuple[CachedFmp4Patch, float]] = OrderedDict()
        self._flights: dict[str, threading.Event] = {}

    def get(self, pickcode: str) -> Optional[CachedFmp4Patch]:
        now = time.monotonic()
        with self._lock:
            it = self._items.get(pickcode)
            if it is None:
                return None
            if it[1] <= now:
                self._items.pop(pickcode, None)
                return None
            self._items.move_to_end(pickcode)
            return it[0]

    def put(self, pickcode: str, patch: CachedFmp4Patch) -> None:
        exp = time.monotonic() + self._ttl
        with self._lock:
            self._items[pickcode] = (patch, exp)
            self._items.move_to_end(pickcode)
            while len(self._items) > self._max:
                self._items.popitem(last=False)

    def acquire_flight(self, pickcode: str) -> tuple[bool, threading.Event]:
        with self._lock:
            ev = self._flights.get(pickcode)
            if ev is not None:
                return False, ev
            ev = threading.Event()
            self._flights[pickcode] = ev
            return True, ev

    def release_flight(self, pickcode: str, ev: threading.Event) -> None:
        with self._lock:
            if self._flights.get(pickcode) is ev:
                self._flights.pop(pickcode, None)
        ev.set()


def _iter_boxes(buf: bytes | bytearray, start: int, end: int) -> Iterator[tuple[bytes, int, int]]:
    """迭代完整落于 [start, end) 内的 MP4 box，返回 (fourcc, offset, size)。"""
    p = start
    while p + 8 <= end:
        sz = struct.unpack(">I", buf[p : p + 4])[0]
        tp = bytes(buf[p + 4 : p + 8])
        if sz == 1:
            if p + 16 > end:
                break
            sz = struct.unpack(">Q", buf[p + 8 : p + 16])[0]
        if sz < 8 or p + sz > end:
            break
        yield tp, p, sz
        p += sz


def _open_conn(parsed_url: urllib.parse.ParseResult, timeout: float = 8.0) -> http.client.HTTPConnection:
    host = parsed_url.hostname or ""
    if parsed_url.scheme == "https":
        return http.client.HTTPSConnection(host, parsed_url.port or 443, timeout=timeout)
    return http.client.HTTPConnection(host, parsed_url.port or 80, timeout=timeout)


def _cdn_path_query(parsed_url: urllib.parse.ParseResult) -> str:
    return parsed_url.path + ("?" + parsed_url.query if parsed_url.query else "")


def _parse_content_range(content_range: Optional[str]) -> tuple[Optional[int], Optional[int], int]:
    if not content_range:
        return None, None, 0
    m = _CR_RE.search(content_range)
    if not m:
        return None, None, 0
    st = int(m.group(1))
    en = int(m.group(2))
    tot = int(m.group(3)) if m.group(3).isdigit() else 0
    return st, en, tot


def _parse_moof_times(
    buf: bytes | bytearray,
    tk_ts: dict[int, int],
    tk_def_dur: dict[int, int],
    *,
    want_first: bool = False,
) -> tuple[float, float, bool]:
    """
    扫描缓冲区内所有合法 moof：
      返回 (min_start_sec, max_end_sec, has_base_data_offset_flag)。
    """
    min_start = float("inf")
    max_end = 0.0
    has_bdo = False
    idx = 0
    blen = len(buf)
    while idx < blen:
        j = buf.find(b"moof", idx)
        if j < 0:
            break
        if j < 4:
            idx = j + 4
            continue
        msz = struct.unpack(">I", buf[j - 4 : j])[0]
        if 16 <= msz <= 512 * 1024 and j - 4 + msz <= blen:
            mbuf = buf[j - 4 : j - 4 + msz]
            for t1, p1, s1 in _iter_boxes(mbuf, 8, len(mbuf)):
                if t1 != b"traf":
                    continue
                tid: Optional[int] = None
                tfdt_v: Optional[int] = None
                def_dur = 0
                frag_dur = 0
                for t2, p2, s2 in _iter_boxes(mbuf, p1 + 8, p1 + s1):
                    if t2 == b"tfhd" and s2 >= 16:
                        flags = struct.unpack(">I", mbuf[p2 + 8 : p2 + 12])[0] & 0xFFFFFF
                        tid = struct.unpack(">I", mbuf[p2 + 12 : p2 + 16])[0]
                        def_dur = tk_def_dur.get(tid, 0)
                        off = p2 + 16
                        if flags & 0x01:
                            has_bdo = True
                            off += 8
                        if flags & 0x02:
                            off += 4
                        if (flags & 0x08) and off + 4 <= p2 + s2:
                            def_dur = struct.unpack(">I", mbuf[off : off + 4])[0]
                    elif t2 == b"tfdt" and s2 >= 16:
                        ver = mbuf[p2 + 8]
                        if ver == 1 and s2 >= 20:
                            tfdt_v = struct.unpack(">Q", mbuf[p2 + 12 : p2 + 20])[0]
                        elif ver == 0:
                            tfdt_v = struct.unpack(">I", mbuf[p2 + 12 : p2 + 16])[0]
                    elif t2 == b"trun" and s2 >= 16:
                        flags = struct.unpack(">I", mbuf[p2 + 8 : p2 + 12])[0] & 0xFFFFFF
                        scnt = struct.unpack(">I", mbuf[p2 + 12 : p2 + 16])[0]
                        off = p2 + 16
                        if flags & 0x01:
                            off += 4
                        if flags & 0x04:
                            off += 4
                        has_dur = bool(flags & 0x100)
                        rec_sz = (
                            (4 if has_dur else 0)
                            + (4 if (flags & 0x200) else 0)
                            + (4 if (flags & 0x400) else 0)
                            + (4 if (flags & 0x800) else 0)
                        )
                        if has_dur and rec_sz > 0:
                            end_trun = p2 + s2
                            for _ in range(scnt):
                                if off + 4 > end_trun:
                                    break
                                frag_dur += struct.unpack(">I", mbuf[off : off + 4])[0]
                                off += rec_sz
                        else:
                            frag_dur += scnt * def_dur
                if tid is not None and tid in tk_ts and tfdt_v is not None and tk_ts[tid] > 0:
                    start_s = tfdt_v / tk_ts[tid]
                    end_s = (tfdt_v + frag_dur) / tk_ts[tid]
                    if start_s < min_start:
                        min_start = start_s
                    if end_s > max_end:
                        max_end = end_s
            if want_first and max_end > 0.0:
                break
        idx = j + 4
    return (0.0 if min_start == float("inf") else min_start), max_end, has_bdo


@dataclass
class Fmp4FastPlan:
    patched_prefix: bytes
    body_start: int
    total_size: int
    virtual_total: int
    duration_sec: float
    parsed_url: urllib.parse.ParseResult
    path_query: str
    headers: dict[str, str]
    conn: Optional[http.client.HTTPConnection] = None

    def close(self) -> None:
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None


def _build_clean_headers(user_agent: str, extra_headers: Optional[dict[str, str]]) -> dict[str, str]:
    """按小写键去重构建 CDN 请求头，避免 User-Agent 与 user-agent 同时发出。"""
    hdrs: dict[str, str] = {"User-Agent": user_agent or "Lavf/61.7.100"}
    seen = {"user-agent"}
    if extra_headers:
        for k, v in extra_headers.items():
            kl = str(k).lower()
            if kl in ("host", "range", "connection", "content-length") or kl in seen:
                continue
            hdrs[str(k)] = str(v)
            seen.add(kl)
    return hdrs


def _range_get(
    conn: http.client.HTTPConnection,
    parsed_url: urllib.parse.ParseResult,
    path_query: str,
    headers: dict[str, str],
    start: int,
    end: int,
    deadline: float,
) -> tuple[http.client.HTTPConnection, int, Optional[str], bytes]:
    """
    严格校验状态码 206、Content-Range 起始偏移、读长上限与全局 deadline，绝不无界 read() 引发 OOM 或超时。
    """
    want_len = max(1, end - start + 1)
    req_headers = {**headers, "Range": f"bytes={start}-{end}", "Connection": "keep-alive"}
    for attempt in range(2):
        rem = deadline - time.monotonic()
        if rem <= 0.2:
            raise TimeoutError("fmp4 prepare deadline exceeded")
        sock_to = min(5.0, rem)
        try:
            conn.timeout = sock_to
            if conn.sock is not None:
                conn.sock.settimeout(sock_to)
            conn.request("GET", path_query, headers=req_headers)
            resp = conn.getresponse()
            status = int(resp.status)
            cr = resp.getheader("Content-Range")
            if status != 206:
                conn.close()
                return _open_conn(parsed_url, timeout=sock_to), status, cr, b""
            cr_start, _cr_end, _cr_tot = _parse_content_range(cr)
            if cr_start is not None and cr_start != start:
                conn.close()
                return _open_conn(parsed_url, timeout=sock_to), 416, cr, b""
            cl_hdr = resp.getheader("Content-Length")
            if cl_hdr and cl_hdr.isdigit() and int(cl_hdr) > want_len:
                conn.close()
                return _open_conn(parsed_url, timeout=sock_to), 502, cr, b""

            out = bytearray()
            while len(out) < want_len:
                rem2 = deadline - time.monotonic()
                if rem2 <= 0.1:
                    conn.close()
                    raise TimeoutError("fmp4 read deadline exceeded")
                if conn.sock is not None:
                    conn.sock.settimeout(min(5.0, rem2))
                blk = resp.read(min(65536, want_len - len(out)))
                if not blk:
                    break
                out.extend(blk)
            return conn, status, cr, bytes(out)
        except TimeoutError:
            try:
                conn.close()
            except Exception:
                pass
            raise
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            if attempt == 1 or (deadline - time.monotonic()) <= 0.5:
                raise
            conn = _open_conn(parsed_url, timeout=min(5.0, max(0.5, deadline - time.monotonic())))
    raise RuntimeError("unreachable")


def plan_from_cached_patch(
    patch: CachedFmp4Patch,
    cdn_url: str,
    user_agent: str,
    *,
    extra_headers: Optional[dict[str, str]] = None,
) -> Optional[Fmp4FastPlan]:
    parsed_url = urllib.parse.urlparse(cdn_url)
    if parsed_url.scheme not in ("http", "https") or not parsed_url.hostname:
        return None
    return Fmp4FastPlan(
        patched_prefix=patch.patched_prefix,
        body_start=patch.body_start,
        total_size=patch.total_size,
        virtual_total=patch.virtual_total,
        duration_sec=patch.duration_sec,
        parsed_url=parsed_url,
        path_query=_cdn_path_query(parsed_url),
        headers=_build_clean_headers(user_agent, extra_headers),
        conn=None,
    )


def prepare_fmp4_fast_probe(
    cdn_url: str,
    user_agent: str,
    *,
    extra_headers: Optional[dict[str, str]] = None,
    deadline_seconds: float = _PREPARE_DEADLINE_SEC,
) -> tuple[str, Optional[Fmp4FastPlan], int]:
    """
    探测 CDN 文件是否为无索引分片 fMP4，返回 (kind, plan, upstream_status)：
      - kind == "normal"  ：已确认非 fMP4，可长时缓存并直接 302；
      - kind == "fallback"：超时/无法解析/异常，回退标准 302（若 upstream_status in (403, 410) 可触发直链失效）；
      - kind == "fast"    ：已构造修补后的前缀与复用长连接，可直接流式 200 响应。
    """
    parsed_url = urllib.parse.urlparse(cdn_url)
    if parsed_url.scheme not in ("http", "https") or not parsed_url.hostname:
        return "fallback", None, 0
    path_query = _cdn_path_query(parsed_url)
    hdrs = _build_clean_headers(user_agent, extra_headers)
    deadline = time.monotonic() + max(2.0, float(deadline_seconds))

    conn = _open_conn(parsed_url, timeout=min(5.0, float(deadline_seconds)))
    try:
        conn, status, cr, head_bytes = _range_get(
            conn, parsed_url, path_query, hdrs, 0, _HEAD_PEEK_BYTES - 1, deadline
        )
        if status != 206 or len(head_bytes) < 32:
            conn.close()
            return "fallback", None, status
        _, _, total_size = _parse_content_range(cr)
        if total_size < 65536:
            conn.close()
            return "normal", None, status

        if head_bytes[4:8] not in (b"ftyp", b"styp"):
            conn.close()
            return "normal", None, status

        moov_off = -1
        moov_sz = 0
        pos = 0
        while pos + 8 <= len(head_bytes):
            sz = struct.unpack(">I", head_bytes[pos : pos + 4])[0]
            tp = head_bytes[pos + 4 : pos + 8]
            if tp == b"moov":
                if sz == 1:
                    conn.close()
                    return "normal", None, status
                moov_off, moov_sz = pos, sz
                break
            if tp == b"mdat":
                conn.close()
                return "normal", None, status
            if sz == 1:
                if pos + 16 > len(head_bytes):
                    break
                sz = struct.unpack(">Q", head_bytes[pos + 8 : pos + 16])[0]
            if sz < 8:
                break
            pos += sz

        if moov_off < 0 or moov_sz < 32 or moov_sz > _MAX_MOOV_BYTES:
            conn.close()
            return "normal", None, status

        need_end = min(total_size, moov_off + moov_sz + 8192)
        head = bytearray(head_bytes)
        if len(head) < need_end:
            conn, st2, _, extra = _range_get(
                conn, parsed_url, path_query, hdrs, len(head), need_end - 1, deadline
            )
            if st2 != 206 or not extra:
                conn.close()
                return "fallback", None, st2
            head.extend(extra)
        if len(head) < moov_off + moov_sz:
            conn.close()
            return "fallback", None, 206

        moov = bytearray(head[moov_off : moov_off + moov_sz])

        mvhd_ts = 0
        mvhd_pos: Optional[tuple[int, int]] = None
        mvex_pos = -1
        mvex_sz = 0
        existing_mehd_pos: Optional[tuple[int, int, int]] = None
        existing_mehd_dur = 0
        tk_ts: dict[int, int] = {}
        tk_def_dur: dict[int, int] = {}
        tk_patch: list[tuple[int, int, Optional[tuple[int, int]], Optional[tuple[int, int]]]] = []

        for tp, p, sz in _iter_boxes(moov, 8, len(moov)):
            if tp == b"mvhd" and sz >= 28:
                ver = moov[p + 8]
                if ver == 0:
                    mvhd_ts = struct.unpack(">I", moov[p + 20 : p + 24])[0]
                    mvhd_pos = (p, 0)
                elif ver == 1 and sz >= 40:
                    mvhd_ts = struct.unpack(">I", moov[p + 28 : p + 32])[0]
                    mvhd_pos = (p, 1)
            elif tp == b"mvex":
                # 64-bit mvex 罕见且尺寸字段布局不同，安全回退
                if struct.unpack(">I", moov[p : p + 4])[0] == 1:
                    conn.close()
                    return "fallback", None, 206
                mvex_pos, mvex_sz = p, sz
                for t2, p2, s2 in _iter_boxes(moov, p + 8, p + sz):
                    if t2 == b"trex" and s2 >= 32:
                        tid = struct.unpack(">I", moov[p2 + 12 : p2 + 16])[0]
                        tk_def_dur[tid] = struct.unpack(">I", moov[p2 + 20 : p2 + 24])[0]
                    elif t2 == b"mehd" and s2 >= 16:
                        ver = moov[p2 + 8]
                        existing_mehd_pos = (p2, ver, s2)
                        if ver == 1 and s2 >= 20:
                            existing_mehd_dur = struct.unpack(">Q", moov[p2 + 12 : p2 + 20])[0]
                        elif ver == 0:
                            existing_mehd_dur = struct.unpack(">I", moov[p2 + 12 : p2 + 16])[0]
            elif tp == b"trak":
                tid_t: Optional[int] = None
                mdts: Optional[int] = None
                tkhd_info: Optional[tuple[int, int]] = None
                mdhd_info: Optional[tuple[int, int]] = None
                for t2, p2, s2 in _iter_boxes(moov, p + 8, p + sz):
                    if t2 == b"tkhd" and s2 >= 32:
                        ver = moov[p2 + 8]
                        if ver == 0:
                            tid_t = struct.unpack(">I", moov[p2 + 20 : p2 + 24])[0]
                            tkhd_info = (p2, 0)
                        elif ver == 1 and s2 >= 44:
                            tid_t = struct.unpack(">I", moov[p2 + 28 : p2 + 32])[0]
                            tkhd_info = (p2, 1)
                    elif t2 == b"mdia":
                        for t3, p3, s3 in _iter_boxes(moov, p2 + 8, p2 + s2):
                            if t3 == b"mdhd" and s3 >= 28:
                                ver = moov[p3 + 8]
                                if ver == 0:
                                    mdts = struct.unpack(">I", moov[p3 + 20 : p3 + 24])[0]
                                    mdhd_info = (p3, 0)
                                elif ver == 1 and s3 >= 40:
                                    mdts = struct.unpack(">I", moov[p3 + 28 : p3 + 32])[0]
                                    mdhd_info = (p3, 1)
                if tid_t is not None and mdts and mdts > 0:
                    tk_ts[tid_t] = mdts
                    tk_patch.append((tid_t, mdts, tkhd_info, mdhd_info))

        if mvex_pos < 0 or mvhd_ts <= 0 or not tk_ts:
            conn.close()
            return "normal", None, 206

        # 手动扫描 moov 之后的 box 头（即便 sidx 跨出缓冲区尾部也能精准识别其 8 字节头并中和）
        sidx_offsets: list[int] = []
        p_after = moov_off + moov_sz
        while p_after + 8 <= len(head):
            bsz = struct.unpack(">I", head[p_after : p_after + 4])[0]
            btp = bytes(head[p_after + 4 : p_after + 8])
            if btp == b"sidx":
                sidx_offsets.append(p_after)
            elif btp == b"moof":
                break
            if bsz == 1:
                if p_after + 16 > len(head):
                    break
                bsz = struct.unpack(">Q", head[p_after + 8 : p_after + 16])[0]
            if bsz < 8:
                break
            p_after += bsz

        # 检查首片 moof：取非零 tfdt 基准与检测是否含绝对文件偏移 base-data-offset(0x01)
        first_start_sec, _, head_has_bdo = _parse_moof_times(
            head[moov_off + moov_sz :], tk_ts, tk_def_dur, want_first=True
        )
        if head_has_bdo and existing_mehd_pos is None:
            # 插入 20 字节 mehd 会令绝对偏移错位，安全回退 302
            conn.close()
            return "fallback", None, 206

        max_sec = 0.0
        if existing_mehd_dur > 0:
            cand = existing_mehd_dur / mvhd_ts
            if 30.0 <= cand <= 86400.0 * 2:
                max_sec = cand

        if max_sec <= 0.0:
            acquired = _TAIL_SEMAPHORE.acquire(timeout=max(0.2, deadline - time.monotonic()))
            if not acquired:
                conn.close()
                return "fallback", None, 206
            try:
                t1_len = min(_TAIL_FIRST_BYTES, total_size)
                t1_start = total_size - t1_len
                conn, st_t1, _, tail1 = _range_get(
                    conn, parsed_url, path_query, hdrs, t1_start, total_size - 1, deadline
                )
                tail_has_bdo = False
                if st_t1 == 206 and tail1:
                    _, max_end1, tail_has_bdo = _parse_moof_times(tail1, tk_ts, tk_def_dur)
                    if max_end1 > first_start_sec:
                        max_sec = max_end1 - first_start_sec

                if max_sec <= 0.0 and total_size > _TAIL_FIRST_BYTES and (deadline - time.monotonic()) > 2.0:
                    t2_len = min(_TAIL_RETRY_BYTES, total_size)
                    t2_start = total_size - t2_len
                    t2_end = min(total_size - 1, t1_start + 512 * 1024 - 1)
                    if t2_end > t2_start:
                        conn, st_t2, _, tail2 = _range_get(
                            conn, parsed_url, path_query, hdrs, t2_start, t2_end, deadline
                        )
                        if st_t2 == 206 and tail2:
                            _, max_end2, bdo2 = _parse_moof_times(tail2, tk_ts, tk_def_dur)
                            tail_has_bdo = tail_has_bdo or bdo2
                            if max_end2 > first_start_sec:
                                max_sec = max_end2 - first_start_sec
                if tail_has_bdo and existing_mehd_pos is None:
                    conn.close()
                    return "fallback", None, 206
            finally:
                _TAIL_SEMAPHORE.release()

        if not (1.0 <= max_sec <= 86400.0 * 2):
            conn.close()
            return "fallback", None, 206

        dur_mvhd = int(round(max_sec * mvhd_ts))
        if mvhd_pos is not None:
            mp, mv = mvhd_pos
            if mv == 0:
                moov[mp + 24 : mp + 28] = struct.pack(">I", min(dur_mvhd, 0xFFFFFFFF))
            else:
                moov[mp + 32 : mp + 40] = struct.pack(">Q", dur_mvhd)

        for _, mdts, tkhd_info, mdhd_info in tk_patch:
            if tkhd_info is not None:
                tp2, tv = tkhd_info
                if tv == 0:
                    moov[tp2 + 28 : tp2 + 32] = struct.pack(">I", min(dur_mvhd, 0xFFFFFFFF))
                else:
                    moov[tp2 + 36 : tp2 + 44] = struct.pack(">Q", dur_mvhd)
            if mdhd_info is not None:
                mp2, mv = mdhd_info
                tdur = int(round(max_sec * mdts))
                if mv == 0:
                    moov[mp2 + 24 : mp2 + 28] = struct.pack(">I", min(tdur, 0xFFFFFFFF))
                else:
                    moov[mp2 + 32 : mp2 + 40] = struct.pack(">Q", tdur)

        if existing_mehd_pos is not None:
            ep, ev, _ = existing_mehd_pos
            if ev == 0:
                moov[ep + 12 : ep + 16] = struct.pack(">I", min(dur_mvhd, 0xFFFFFFFF))
            else:
                moov[ep + 12 : ep + 20] = struct.pack(">Q", dur_mvhd)
        else:
            mehd_box = struct.pack(">I4sIQ", 20, b"mehd", 0x01000000, dur_mvhd)
            moov[mvex_pos : mvex_pos + 4] = struct.pack(">I", mvex_sz + len(mehd_box))
            moov[mvex_pos + 8 : mvex_pos + 8] = mehd_box
            moov[0:4] = struct.pack(">I", moov_sz + len(mehd_box))

        after_moov = bytearray(head[moov_off + moov_sz :])
        for sp in sidx_offsets:
            rel = sp - (moov_off + moov_sz)
            if 0 <= rel and rel + 8 <= len(after_moov):
                after_moov[rel + 4 : rel + 8] = b"free"

        patched_prefix = bytes(head[:moov_off]) + bytes(moov) + bytes(after_moov)
        body_start = len(head)
        virtual_total = len(patched_prefix) + max(0, total_size - body_start)

        return (
            "fast",
            Fmp4FastPlan(
                patched_prefix=patched_prefix,
                body_start=body_start,
                total_size=total_size,
                virtual_total=virtual_total,
                duration_sec=max_sec,
                parsed_url=parsed_url,
                path_query=path_query,
                headers=hdrs,
                conn=conn,
            ),
            206,
        )
    except Exception:
        try:
            conn.close()
        except Exception:
            pass
        return "fallback", None, 0


def stream_fmp4_fast_probe(handler: Any, plan: Fmp4FastPlan) -> None:
    """以非 seekable 的 200 OK 将修补后的 fMP4 头部与首段字节流式喂给 ffprobe（带 32MB 硬上限与防死循环）。"""
    try:
        handler.close_connection = True
        handler.send_response(200)
        handler.send_header("Content-Type", "video/mp4")
        handler.send_header("Content-Length", str(plan.virtual_total))
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Connection", "close")
        handler.send_header("X-Hub115-FastProbe", "fmp4")
        handler.end_headers()

        handler.wfile.write(plan.patched_prefix)
        handler.wfile.flush()

        pos = plan.body_start
        forwarded = 0
        conn = plan.conn or _open_conn(plan.parsed_url, timeout=10.0)
        plan.conn = conn
        while pos < plan.total_size and forwarded < _MAX_PROBE_STREAM_BYTES:
            remain_cap = _MAX_PROBE_STREAM_BYTES - forwarded
            win_len = min(_STREAM_WINDOW_BYTES, remain_cap)
            win_end = min(plan.total_size - 1, pos + win_len - 1)
            req_headers = {
                **plan.headers,
                "Range": f"bytes={pos}-{win_end}",
                "Connection": "keep-alive",
            }
            resp = None
            for attempt in range(2):
                try:
                    conn.request("GET", plan.path_query, headers=req_headers)
                    resp = conn.getresponse()
                    break
                except Exception:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    if attempt == 1:
                        return
                    conn = _open_conn(plan.parsed_url, timeout=10.0)
                    plan.conn = conn
            if resp is None or int(resp.status) != 206:
                return
            cr_start, _, _ = _parse_content_range(resp.getheader("Content-Range"))
            if cr_start is not None and cr_start != pos:
                return
            got_in_win = 0
            while got_in_win < (win_end - pos + 1):
                blk = resp.read(min(65536, (win_end - pos + 1) - got_in_win))
                if not blk:
                    break
                handler.wfile.write(blk)
                got_in_win += len(blk)
                forwarded += len(blk)
            if got_in_win <= 0:
                return
            pos += got_in_win
    except Exception:
        return
    finally:
        plan.close()


__all__ = [
    "CachedFmp4Patch",
    "Fmp4FastPlan",
    "Fmp4PatchCache",
    "NormalMp4Cache",
    "is_lavf_mp4_probe",
    "plan_from_cached_patch",
    "prepare_fmp4_fast_probe",
    "stream_fmp4_fast_probe",
]
