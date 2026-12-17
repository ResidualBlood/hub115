# -*- coding: utf-8 -*-
"""
纯标准库 IP 归属地解析与持久化缓存（hub115/web/ipgeo.py）。

设计特点：
  - 零第三方依赖（urllib.request + ipaddress + JSON 原子落盘）；
  - 优先识别本机 / 局域网 / 内网 CGNAT（0ms）；
  - 公网 IPv4 优先走 PConline（国内 ~130ms，严格校验返回 ip == 查询 ip 防误返本机），
    失败回退百度 OpenData，再回退 ip-api.com（适配海外部署节点）；
  - 公网 IPv6 走百度 OpenData -> ip-api.com（避开 PConline 不支持 IPv6 误返本机 IPv4 的陷阱）；
  - 内存 + 磁盘双层缓存（成功 30 天、失败 10 分钟、最多 5,000 条 LRU），
    配合后台线程池并发解析与短预算等待（默认 0.8s），绝不阻塞 Web 页面打开。
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Iterable, Optional

_POS_TTL = 30 * 86400   # 成功解析缓存 30 天
_NEG_TTL = 600          # 临时失败负缓存 10 分钟
_MAX_CACHE = 5000
_SAVE_INTERVAL = 5.0
_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) hub115/1.0"

_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_MULTI_SPACE_RE = re.compile(r"\s+")
_CORP_TAIL_RE = re.compile(r"(?:通信有限公司|电信有限公司|有限责任公司|股份有限公司|有限公司|通信公司|数据中心|网络公司|公司)$")
_CN_PROV_SUFFIX_RE = re.compile(r"(?:省|市|壮族自治区|回族自治区|维吾尔自治区|自治区|特别行政区)$")
_CN_CITY_SUFFIX_RE = re.compile(r"(?:市|地区|盟|自治州)$")


def normalize_ip(raw: str) -> tuple[str, Optional[ipaddress.IPv4Address | ipaddress.IPv6Address]]:
    """规范化 IP 字符串（自动解包 IPv4-mapped IPv6 如 ::ffff:1.2.3.4）。"""
    s = str(raw or "").strip()
    if not s:
        return "", None
    # 去掉偶发端口或括号
    if s.startswith("[") and "]" in s:
        s = s[1 : s.index("]")]
    elif s.count(":") == 1 and "." in s:
        s = s.split(":", 1)[0]
    try:
        ip = ipaddress.ip_address(s)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        return str(ip), ip
    except ValueError:
        return s, None


def local_ip_label(ip: Optional[ipaddress.IPv4Address | ipaddress.IPv6Address]) -> Optional[str]:
    """若为本机/局域网/保留地址则返回中文标签，公网地址返回 None。"""
    if ip is None:
        return "未知位置"
    if ip.is_loopback:
        return "本机"
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET:
        return "内网"
    if ip.is_private or ip.is_link_local:
        return "局域网"
    if ip.is_multicast or ip.is_reserved or ip.is_unspecified:
        return "保留地址"
    return None


def _clean_cn_location(pro: str, city: str, isp: str, raw_addr: str = "") -> str:
    """将归属地精简为清晰紧凑的中文格式（如 `湖北武汉 电信`、`北京 联通`、`美国华盛顿`）。"""
    p = _CN_PROV_SUFFIX_RE.sub("", str(pro or "").strip())
    c = _CN_CITY_SUFFIX_RE.sub("", str(city or "").strip())
    isp_s = str(isp or "").strip()

    if p or c:
        if p and c and (p == c or c.startswith(p)):
            place = p
        elif p and c:
            place = f"{p}{c}"
        else:
            place = p or c
        return f"{place} {isp_s}".strip() if isp_s else place

    addr = _MULTI_SPACE_RE.sub(" ", str(raw_addr or "").strip())
    if not addr:
        return ""
    parts = addr.split(" ")
    head = parts[0]
    tail = parts[1] if len(parts) > 1 else ""
    # 处理 "湖北省武汉市 电信" 这类单串
    if "省" in head or "自治区" in head:
        head = re.sub(r"(?:省|壮族自治区|回族自治区|维吾尔自治区|自治区)", "", head)
        head = re.sub(r"市$", "", head)
    elif head.endswith("市"):
        head = head[:-1]
    # 剔除海外地址尾部冗长英文运营商（如 "美国华盛顿Cogent通信公司" -> "美国华盛顿"）
    m_cjk = re.match(r"^([\u4e00-\u9fff·\-]{2,12})[A-Za-z0-9]", head)
    if m_cjk:
        head = m_cjk.group(1)
    else:
        head = _CORP_TAIL_RE.sub("", head)
    if tail:
        tail = _CORP_TAIL_RE.sub("", tail)
    out = f"{head} {tail}".strip() if tail and len(tail) <= 8 else head.strip()
    return out[:22]


def _query_pconline(ip_s: str, timeout: float = 2.5) -> str:
    url = f"https://whois.pconline.com.cn/ipJson.jsp?ip={urllib.parse.quote(ip_s)}&json=true"
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("gb18030", errors="replace").strip()
    data = json.loads(raw)
    if not isinstance(data, dict):
        return ""
    # 严格核验回传 ip 必须等于查询 ip（防止偶发回退成服务器出口 IP）
    if str(data.get("ip") or "").strip() != ip_s:
        return ""
    pro = str(data.get("pro") or "").strip()
    city = str(data.get("city") or "").strip()
    addr = str(data.get("addr") or "").strip()
    isp = ""
    if addr:
        sp = _MULTI_SPACE_RE.split(addr.strip())
        if len(sp) >= 2 and (pro or city):
            isp = sp[-1]
    return _clean_cn_location(pro, city, isp, addr)


def _query_baidu(ip_s: str, timeout: float = 2.5) -> str:
    url = (
        f"https://opendata.baidu.com/api.php?query={urllib.parse.quote(ip_s)}"
        "&co=&resource_id=6006&oe=utf8"
    )
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace").strip()
    data = json.loads(raw)
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        return ""
    # 若百度返回了 origip，严格核验其规范化 IP 与查询 IP 一致，防错配
    orig_raw = str(items[0].get("origip") or "").strip()
    if orig_raw:
        orig_norm, _ = normalize_ip(orig_raw)
        if orig_norm and orig_norm != ip_s:
            return ""
    loc = str(items[0].get("location") or "").strip()
    return _clean_cn_location("", "", "", loc)


def _query_ip_api(ip_s: str, timeout: float = 2.5) -> str:
    url = (
        f"http://ip-api.com/json/{urllib.parse.quote(ip_s)}"
        "?lang=zh-CN&fields=status,query,country,regionName,city,isp"
    )
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    if not isinstance(data, dict) or data.get("status") != "success":
        return ""
    if str(data.get("query") or "").strip() != ip_s:
        return ""
    country = str(data.get("country") or "").strip()
    region = str(data.get("regionName") or "").strip()
    city = str(data.get("city") or "").strip()
    if country == "中国":
        return _clean_cn_location(region, city, "")
    parts = [p for p in (country, region if region != country else "", city if city not in (country, region) else "") if p]
    return " ".join(parts[:2])[:22]


def _lookup_online(ip_s: str, version: int) -> str:
    providers = (_query_pconline, _query_baidu, _query_ip_api) if version == 4 else (_query_baidu, _query_ip_api)
    for fn in providers:
        try:
            res = fn(ip_s)
            if res:
                return res
        except Exception:
            continue
    return ""


class IpGeoResolver:
    """线程安全、带磁盘持久化与非阻塞后台预热的公网 IP 归属地解析器。"""

    def __init__(self, cache_path: Path):
        self._path = Path(cache_path)
        self._lock = threading.Lock()
        # ip_str -> (label, ts, ok_bool)
        self._cache: dict[str, tuple[str, float, bool]] = {}
        self._inflight: dict[str, threading.Event] = {}
        self._dirty = False
        self._last_save = 0.0
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="hub115-ipgeo")
        self._load()

    def _load(self) -> None:
        if not self._path.is_file():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(raw, dict):
            return
        now = time.time()
        with self._lock:
            for k, v in raw.items():
                if not isinstance(v, list) or len(v) < 2:
                    continue
                try:
                    lbl = str(v[0] or "")
                    ts = float(v[1] or 0)
                except (TypeError, ValueError):
                    continue
                if lbl and (now - ts) < _POS_TTL:
                    self._cache[str(k)] = (lbl, ts, True)
            self._trim_cache_locked()

    def _trim_cache_locked(self) -> None:
        if len(self._cache) <= _MAX_CACHE:
            return
        # 优先淘汰负缓存与最旧条目，确保内存有界
        ordered = sorted(self._cache.items(), key=lambda kv: (1 if kv[1][2] else 0, kv[1][1]), reverse=True)
        self._cache = dict(ordered[:_MAX_CACHE])

    def _save_if_needed(self, *, force: bool = False) -> None:
        now = time.monotonic()
        with self._lock:
            if not self._dirty:
                return
            if not force and (now - self._last_save) < _SAVE_INTERVAL:
                return
            # 仅持久化成功的归属地并按时间保留最新 _MAX_CACHE 条
            pos_items = [(k, v[0], v[1]) for k, v in self._cache.items() if v[2] and v[0]]
            if len(pos_items) > _MAX_CACHE:
                pos_items.sort(key=lambda x: x[2], reverse=True)
                pos_items = pos_items[:_MAX_CACHE]
            dump = {k: [lbl, int(ts)] for k, lbl, ts in pos_items}
            self._dirty = False
            self._last_save = now
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_name(f".{self._path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(dump, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError:
            pass

    def _submit_one(self, ip_s: str, version: int) -> threading.Event:
        with self._lock:
            ev = self._inflight.get(ip_s)
            if ev is not None:
                return ev
            ev = threading.Event()
            self._inflight[ip_s] = ev

        def _worker() -> None:
            try:
                loc = _lookup_online(ip_s, version)
                now = time.time()
                with self._lock:
                    if loc:
                        self._cache[ip_s] = (loc, now, True)
                        self._dirty = True
                    else:
                        self._cache[ip_s] = ("", now, False)
                    self._trim_cache_locked()
            finally:
                with self._lock:
                    self._inflight.pop(ip_s, None)
                ev.set()
                self._save_if_needed()

        try:
            self._pool.submit(_worker)
        except RuntimeError:
            with self._lock:
                self._inflight.pop(ip_s, None)
            ev.set()
        return ev

    def resolve_many(self, raw_ips: Iterable[str], *, wait_budget: float = 0.8) -> dict[str, str]:
        """
        批量解析 IP 归属地：
          - 命中本地/内网/缓存立即 0ms 返回；
          - 未命中公网 IP 并发后台查询，最多等待 wait_budget 秒后立刻返回（其余继续后台完成并落缓存）。
        """
        now = time.time()
        norm_map: dict[str, str] = {}
        pending: list[tuple[str, threading.Event]] = []
        result: dict[str, str] = {}

        for raw in raw_ips:
            raw_s = str(raw or "").strip()
            if not raw_s or raw_s in norm_map:
                continue
            ip_s, ip_obj = normalize_ip(raw_s)
            norm_map[raw_s] = ip_s
            loc_lbl = local_ip_label(ip_obj)
            if loc_lbl is not None:
                result[raw_s] = loc_lbl
                continue
            assert ip_obj is not None
            with self._lock:
                hit = self._cache.get(ip_s)
            if hit is not None:
                lbl, ts, ok = hit
                ttl = _POS_TTL if ok else _NEG_TTL
                if (now - ts) < ttl:
                    result[raw_s] = lbl if (ok and lbl) else "公网"
                    continue
            ev = self._submit_one(ip_s, ip_obj.version)
            pending.append((raw_s, ev))

        if pending and wait_budget > 0:
            deadline = time.monotonic() + float(wait_budget)
            for _, ev in pending:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                ev.wait(timeout=rem)

        with self._lock:
            for raw_s, _ in pending:
                ip_s = norm_map[raw_s]
                hit = self._cache.get(ip_s)
                if hit is not None and hit[2] and hit[0]:
                    result[raw_s] = hit[0]
                else:
                    result[raw_s] = "公网"
        if pending:
            self._save_if_needed()
        return result

    def resolve(self, raw_ip: str, *, wait_budget: float = 0.8) -> str:
        s = str(raw_ip or "").strip()
        if not s:
            return "未知位置"
        return self.resolve_many((s,), wait_budget=wait_budget).get(s, "公网")

    def prewarm_ips(self, raw_ips: Iterable[str]) -> None:
        """静默后台预热（0 阻塞）。"""
        self.resolve_many(raw_ips, wait_budget=0.0)

    def shutdown(self) -> None:
        self._save_if_needed(force=True)
        try:
            self._pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass


__all__ = ["IpGeoResolver", "normalize_ip", "local_ip_label"]
