# -*- coding: utf-8 -*-
"""
hub115 Emby 反向代理轻量无状态安全防护层（100% 纯 Python 标准库）。

覆盖 6 项高价值 Emby 反代/API 漏洞防护：
  1. Emby 字幕 Stream.{Format} 参数注入 / RCE（GHSA-vfxf-qh5w-fjfw）
  2. 反代头清洗防 IP 伪造（CVE-2023-33193）
  3. 登录失败用户名 & Emby Header 存储型 XSS（GHSA-7mh4-f5q4-9j8m、CVE-2025-64325）
  4. /Users/Public 缺失/空 DeviceId 防 fail-open（GHSA-vjwp-fc43-pwj2）
  5. /Connect/Exchange 空 ConnectUserId 提权（CVE-2026-144410 / GHSA-vhxj-2424-338h、GHSA-3868-fg35-3c2p）
  6. SortBy 参数 SQL 盲注（GHSA-qr2q-5c67-6r93）
"""

from __future__ import annotations

import ipaddress
import json
import posixpath
import re
import secrets
import urllib.parse
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional

STRIPPED_PROXY_HEADERS = frozenset({
    "x-forwarded-for",
    "x-real-ip",
    "x-forwarded-proto",
    "x-forwarded-host",
    "forwarded",
    "cf-connecting-ip",
})

_XSS_CHECKED_HEADERS = frozenset({
    "x-emby-client",
    "x-emby-authorization",
    "x-emby-device",
    "authorization",
})

_XSS_CHECKED_QUERY_KEYS = frozenset({
    "x-emby-client",
    "x-emby-authorization",
    "x-emby-device",
})

_TRUSTED_PROXY_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
)

_RE_STREAM_SEGMENT = re.compile(r"^stream\.([A-Za-z0-9]{1,16})$", re.IGNORECASE | re.ASCII)
_RE_DIGITS = re.compile(r"^[0-9]+$", re.ASCII)
_RE_BAD_ID_CHAR = re.compile(r'[\x00-\x1f\x7f\s"\\/]')
_RE_HEADER_XSS = re.compile(r"[<>\x00-\x08\x0a-\x1f\x7f]")
_RE_USERNAME_XSS = re.compile(r"[<>\x00-\x1f\x7f]")
_RE_AUTH_BY_NAME = re.compile(r"^(?:/emby)*/Users/AuthenticateByName/?$", re.IGNORECASE)
_RE_USERS_PUBLIC = re.compile(r"^(?:/emby)*/Users/Public/?$", re.IGNORECASE)
_RE_CONNECT_EXCHANGE = re.compile(r"^(?:/emby)*/Connect/Exchange/?$", re.IGNORECASE)
_RE_CONNECT_USER_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$", re.ASCII)
_RE_SORT_BY = re.compile(r"^[A-Za-z0-9_, \t]{1,256}$", re.ASCII)
_RE_AUTH_DEVICE_ID = re.compile(
    r'(?:^|[,\s;])DeviceId\s*=\s*(?:"([^"]*)"|([^,\s;"]+))',
    re.IGNORECASE,
)
_RE_LOG_SECRET = re.compile(r"(?i)(api_key|x-emby-token|token|pw|password)=[^&\s]+")
_RE_LOG_CTRL = re.compile(r"[\x00-\x1f\x7f]+")


@dataclass(frozen=True)
class SecurityDecision:
    blocked: bool = False
    status: int = 400
    rule: str = ""
    reason: str = ""
    rewritten_target: Optional[str] = None
    strip_blank_device_id_header: bool = False
    check_login_body: bool = False


def sanitize_log_value(value: str, max_len: int = 160) -> str:
    """脱敏并清除控制字符、截断长度，防止日志注入与凭据泄露。"""
    s = _RE_LOG_SECRET.sub(r"\1=***", str(value or ""))
    s = _RE_LOG_CTRL.sub(" ", s)
    if len(s) > max_len:
        return s[:max_len] + "..."
    return s


def split_request_target(raw_target: str) -> tuple[str, str]:
    """安全拆分 HTTP request-target 为 (raw_path, raw_query)，规避 urlsplit 将 //path 误判为 netloc。"""
    target = str(raw_target or "/")
    if "#" in target:
        target = target.split("#", 1)[0]
    if "?" in target:
        raw_path, raw_query = target.split("?", 1)
    else:
        raw_path, raw_query = target, ""
    if raw_path.startswith(("http://", "https://")):
        u = urllib.parse.urlsplit(raw_path)
        raw_path = u.path or "/"
    return raw_path or "/", raw_query


def decode_path_iterative(value: str, max_rounds: int = 4) -> str:
    cur = value
    for _ in range(max_rounds):
        nxt = urllib.parse.unquote(cur)
        if nxt == cur:
            break
        cur = nxt
    return cur


def normalize_emby_path(raw_path: str) -> str:
    decoded = decode_path_iterative(raw_path).replace("\\", "/")
    collapsed = re.sub(r"/+", "/", decoded)
    if not collapsed.startswith("/"):
        collapsed = "/" + collapsed
    norm = posixpath.normpath(collapsed)
    norm = re.sub(r"/+", "/", norm)
    if not norm.startswith("/"):
        norm = "/" + norm
    return norm


def _parse_valid_ip(raw_ip: str) -> str:
    s = str(raw_ip or "").strip()
    if not s or any(ord(c) < 32 or ord(c) == 127 for c in s):
        return ""
    if s.startswith("[") and s.endswith("]"):
        s = s[1:-1]
    try:
        return str(ipaddress.ip_address(s))
    except ValueError:
        return ""


def is_trusted_proxy_peer(peer_ip: str) -> bool:
    s = str(peer_ip or "").strip()
    if s.startswith("::ffff:"):
        s = s[7:]
    try:
        addr = ipaddress.ip_address(s)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return any(addr in net for net in _TRUSTED_PROXY_NETS)


def _iter_headers(headers: Mapping[str, str] | Iterable[tuple[str, str]]) -> Iterable[tuple[str, str]]:
    if hasattr(headers, "items"):
        return headers.items()  # type: ignore[union-attr]
    return headers


def resolve_client_ip(
    peer_ip: str,
    headers: Mapping[str, str] | Iterable[tuple[str, str]],
    *,
    trusted: Optional[bool] = None,
) -> str:
    """仅当 peer 为可信反代时采信前端反代头中的客户端 IP，否则强制使用真实 peer IP。"""
    peer = str(peer_ip or "").strip()
    is_trusted = is_trusted_proxy_peer(peer) if trusted is None else bool(trusted)
    if not is_trusted:
        return peer

    cf_ip = ""
    xff = ""
    real_ip = ""
    for k, v in _iter_headers(headers):
        kl = k.lower()
        val = str(v or "").strip()
        if not val:
            continue
        if kl == "cf-connecting-ip" and not cf_ip:
            cf_ip = val
        elif kl == "x-forwarded-for" and not xff:
            xff = val
        elif kl == "x-real-ip" and not real_ip:
            real_ip = val

    for raw_candidate in (
        cf_ip,
        xff.split(",", 1)[0].strip() if xff else "",
        real_ip,
    ):
        valid = _parse_valid_ip(raw_candidate)
        if valid:
            return valid
    return peer


def _has_subtitles_and_stream(segs: list[str]) -> bool:
    sub_idx = -1
    for i, s in enumerate(segs):
        if s.lower() == "subtitles":
            sub_idx = i
            break
    if sub_idx < 0:
        return False
    return any(s.lower().startswith("stream.") for s in segs[sub_idx + 1 :])


def _check_subtitle_stream(raw_path: str) -> Optional[SecurityDecision]:
    raw_segs = [s for s in raw_path.split("/") if s]
    seg_decoded = [decode_path_iterative(s) for s in raw_segs]
    full_decoded = decode_path_iterative(raw_path).replace("\\", "/")
    full_segs = [s for s in full_decoded.split("/") if s]

    if not (_has_subtitles_and_stream(seg_decoded) or _has_subtitles_and_stream(full_segs)):
        return None

    # 任何段解码后包含斜杠/反斜杠均视为编码路径绕过或参数注入
    for dec in seg_decoded:
        if "/" in dec or "\\" in dec:
            return SecurityDecision(
                blocked=True,
                rule="subtitle_rce",
                reason="encoded path separator in subtitle stream route",
            )

    pairs = list(zip(raw_segs, seg_decoded))
    # 剥离 0 次或多次 /emby 前缀
    while pairs and pairs[0][1].lower() == "emby":
        pairs.pop(0)

    sub_idx = -1
    for i, (_, dec) in enumerate(pairs):
        if dec.lower() == "subtitles":
            sub_idx = i
            break
    if sub_idx < 0 or sub_idx >= len(pairs) - 1:
        return SecurityDecision(
            blocked=True,
            rule="subtitle_rce",
            reason="malformed subtitle stream route",
        )

    # 末段必须是合法 Stream.{Format}，且原始与解码段均严格满足 ^[A-Za-z0-9]{1,16}$
    raw_stream, dec_stream = pairs[-1]
    if not (_RE_STREAM_SEGMENT.fullmatch(raw_stream) and _RE_STREAM_SEGMENT.fullmatch(dec_stream)):
        return SecurityDecision(
            blocked=True,
            rule="subtitle_rce",
            reason="invalid subtitle stream format",
        )

    # Subtitles 与 Stream.{Format} 之间仅允许 {Index} 或 {Index}/{StartPositionTicks}
    mid_pairs = pairs[sub_idx + 1 : -1]
    if len(mid_pairs) not in (1, 2):
        return SecurityDecision(
            blocked=True,
            rule="subtitle_rce",
            reason="invalid subtitle index or start position segment count",
        )
    for raw_num, dec_num in mid_pairs:
        if not (_RE_DIGITS.fullmatch(raw_num) and _RE_DIGITS.fullmatch(dec_num)):
            return SecurityDecision(
                blocked=True,
                rule="subtitle_rce",
                reason="non-numeric subtitle index or start position ticks",
            )

    # 校验前置段（{Id}、{MediaSourceId} 等）禁止反斜杠、双引号、空白及控制字符
    prefix_pairs = pairs[:sub_idx]
    if not prefix_pairs:
        return SecurityDecision(
            blocked=True,
            rule="subtitle_rce",
            reason="missing item/media source segments in subtitle route",
        )
    if prefix_pairs[0][1].lower() in ("videos", "items") and len(prefix_pairs) != 3:
        return SecurityDecision(
            blocked=True,
            rule="subtitle_rce",
            reason="invalid subtitle item/media source segment count",
        )
    for raw_seg, dec_seg in prefix_pairs:
        if _RE_BAD_ID_CHAR.search(raw_seg) or _RE_BAD_ID_CHAR.search(dec_seg):
            return SecurityDecision(
                blocked=True,
                rule="subtitle_rce",
                reason="forbidden characters in subtitle route identifier",
            )

    return None


def _check_headers_xss(
    headers: Mapping[str, str] | Iterable[tuple[str, str]],
    query_pairs: list[tuple[str, str]],
) -> Optional[SecurityDecision]:
    for k, v in _iter_headers(headers):
        if k.lower() in _XSS_CHECKED_HEADERS:
            if _RE_HEADER_XSS.search(str(v or "")):
                return SecurityDecision(
                    blocked=True,
                    rule="header_xss",
                    reason=f"forbidden characters in header {k.lower()}",
                )
    for k, v in query_pairs:
        if k.lower() in _XSS_CHECKED_QUERY_KEYS:
            if _RE_HEADER_XSS.search(v):
                return SecurityDecision(
                    blocked=True,
                    rule="header_xss",
                    reason=f"forbidden characters in query {k.lower()}",
                )
    return None


def _has_non_empty_device_id(
    headers: Mapping[str, str] | Iterable[tuple[str, str]],
    query_pairs: list[tuple[str, str]],
) -> bool:
    for k, v in _iter_headers(headers):
        kl = k.lower()
        val = str(v or "")
        if kl == "x-emby-device-id" and val.strip():
            return True
        if kl in ("x-emby-authorization", "authorization") and val:
            for m in _RE_AUTH_DEVICE_ID.finditer(val):
                dev = m.group(1) if m.group(1) is not None else (m.group(2) or "")
                if dev.strip():
                    return True
    for k, v in query_pairs:
        if k.lower() == "x-emby-device-id" and v.strip():
            return True
    return False


def _inject_public_device_id(
    raw_path: str,
    raw_query: str,
    query_pairs: list[tuple[str, str]],
) -> str:
    placeholder = f"hub115-anon-{secrets.token_hex(8)}"
    has_blank_dev_param = any(k.lower() == "x-emby-device-id" for k, _ in query_pairs)
    if has_blank_dev_param:
        filtered = [(k, v) for k, v in query_pairs if k.lower() != "x-emby-device-id"]
        filtered.append(("X-Emby-Device-Id", placeholder))
        return f"{raw_path}?{urllib.parse.urlencode(filtered)}"
    if raw_query:
        return f"{raw_path}?{raw_query}&X-Emby-Device-Id={placeholder}"
    return f"{raw_path}?X-Emby-Device-Id={placeholder}"


def _contains_bad_username(val: Any) -> bool:
    if isinstance(val, str):
        return bool(_RE_USERNAME_XSS.search(val))
    if isinstance(val, list):
        return any(_contains_bad_username(item) for item in val)
    if val is None:
        return False
    return bool(_RE_USERNAME_XSS.search(str(val)))


def check_login_username(body: bytes, query_pairs: list[tuple[str, str]]) -> SecurityDecision:
    """校验 /Users/AuthenticateByName 请求中的 Username，不记录密码或原始请求体。"""
    for k, v in query_pairs:
        if k.lower() == "username" and _RE_USERNAME_XSS.search(v):
            return SecurityDecision(
                blocked=True,
                rule="login_username_xss",
                reason="forbidden characters in login Username query",
            )

    if not body:
        return SecurityDecision(blocked=False)

    text = body.decode("utf-8-sig", errors="replace")
    parsed_as_json = False
    found_bad = False

    def _pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        nonlocal found_bad
        out: dict[str, Any] = {}
        for k, v in pairs:
            if isinstance(k, str) and k.lower() == "username" and _contains_bad_username(v):
                found_bad = True
            out[k] = v
        return out

    try:
        obj = json.loads(text, object_pairs_hook=_pairs_hook)
        if isinstance(obj, dict):
            parsed_as_json = True
    except ValueError:
        pass

    if found_bad:
        return SecurityDecision(
            blocked=True,
            rule="login_username_xss",
            reason="forbidden characters in login Username",
        )

    if not parsed_as_json:
        for k, v in urllib.parse.parse_qsl(text, keep_blank_values=True):
            if k.lower() == "username" and _RE_USERNAME_XSS.search(v):
                return SecurityDecision(
                    blocked=True,
                    rule="login_username_xss",
                    reason="forbidden characters in login form Username",
                )

    return SecurityDecision(blocked=False)


def inspect_emby_request(
    method: str,
    raw_target: str,
    headers: Mapping[str, str] | Iterable[tuple[str, str]],
) -> SecurityDecision:
    """对即将转发给上游 Emby 的请求执行无状态安全检查与 /Users/Public DeviceId 补齐。"""
    raw_path, raw_query = split_request_target(raw_target)
    norm_path = normalize_emby_path(raw_path)
    query_pairs = urllib.parse.parse_qsl(raw_query, keep_blank_values=True) if raw_query else []

    # 1. Emby 字幕 Stream.{Format} RCE 防护
    sub_res = _check_subtitle_stream(raw_path)
    if sub_res is not None:
        return sub_res

    # 3b. Emby Header 存储型 XSS 防护
    hdr_res = _check_headers_xss(headers, query_pairs)
    if hdr_res is not None:
        return hdr_res

    # 5. /Connect/Exchange 空/非法 ConnectUserId 提权防护
    if _RE_CONNECT_EXCHANGE.match(norm_path):
        vals = [v for k, v in query_pairs if k.lower() == "connectuserid"]
        if not vals or any(not _RE_CONNECT_USER_ID.fullmatch(v) for v in vals):
            return SecurityDecision(
                blocked=True,
                rule="connect_exchange",
                reason="missing or invalid ConnectUserId",
            )

    # 6. SortBy SQL 盲注防护
    for k, v in query_pairs:
        if k.lower() == "sortby" and v != "":
            if not _RE_SORT_BY.fullmatch(v):
                return SecurityDecision(
                    blocked=True,
                    rule="sortby_sqli",
                    reason="invalid SortBy parameter",
                )

    # 3a. 标记 AuthenticateByName 请求需要校验请求体中的 Username
    if _RE_AUTH_BY_NAME.match(norm_path):
        for k, v in query_pairs:
            if k.lower() == "username" and _RE_USERNAME_XSS.search(v):
                return SecurityDecision(
                    blocked=True,
                    rule="login_username_xss",
                    reason="forbidden characters in login Username query",
                )
        return SecurityDecision(blocked=False, check_login_body=True)

    # 4. /Users/Public 缺失/空 DeviceId 自动补齐占位值防 fail-open
    if method.upper() in ("GET", "HEAD") and _RE_USERS_PUBLIC.match(norm_path):
        if not _has_non_empty_device_id(headers, query_pairs):
            rewritten = _inject_public_device_id(raw_path, raw_query, query_pairs)
            return SecurityDecision(
                blocked=False,
                rewritten_target=rewritten,
                strip_blank_device_id_header=True,
            )

    return SecurityDecision(blocked=False)


__all__ = [
    "STRIPPED_PROXY_HEADERS",
    "SecurityDecision",
    "check_login_username",
    "decode_path_iterative",
    "inspect_emby_request",
    "is_trusted_proxy_peer",
    "normalize_emby_path",
    "resolve_client_ip",
    "sanitize_log_value",
    "split_request_target",
]
