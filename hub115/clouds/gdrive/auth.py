# -*- coding: utf-8 -*-
"""
Google Drive OAuth2 认证管理（100% 纯标准库）：
  - OAuthTokenManager：单飞锁 + 进程内 access_token 缓存（到期前 300s 提前续期）；
    自动处理 refresh_token 轮转回写，识别 invalid_grant 并触发盘失效回调；
  - OAuthPKCEStore：网页授权码（PKCE S256）流程管理，适配 NAS 远程访问（用户复制回跳 URL 即可换取 refresh_token）。
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
import urllib.parse
from collections.abc import Callable
from typing import Any, Optional

from ..net.pool import ProxiedPool
from ..net.proxy import ProxyError, ProxySpec

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
DEFAULT_REDIRECT_URI = "http://127.0.0.1:53682/"
DEFAULT_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
TOKEN_REFRESH_MARGIN = 300.0  # 提前 5 分钟续期


class GDriveAuthError(RuntimeError):
    """Google OAuth2 令牌获取/刷新失败。"""

    def __init__(self, msg: str, *, invalid_grant: bool = False, stage: str = "oauth"):
        super().__init__(msg)
        self.invalid_grant = bool(invalid_grant)
        self.stage = str(stage or "oauth")


def _parse_oauth_error(body: bytes, status: int) -> tuple[str, str]:
    err_code = ""
    err_desc = ""
    try:
        obj = json.loads(body.decode("utf-8", errors="replace"))
        if isinstance(obj, dict):
            err_code = str(obj.get("error") or "").strip()
            err_desc = str(obj.get("error_description") or "").strip()
    except Exception:
        pass
    if err_code == "invalid_grant":
        msg = (
            "Google OAuth 授权已失效或被撤销 (invalid_grant)，请重新授权；"
            "若 GCP 同意屏幕仍处于 Testing 状态，refresh_token 将在 7 天后过期，建议发布至 In production。"
        )
        return err_code, msg
    if err_code == "invalid_client":
        return err_code, "Google OAuth client_id 或 client_secret 不正确 (invalid_client)"
    if err_code == "unauthorized_client":
        return err_code, "该 OAuth 客户端未获授权执行此类型请求 (unauthorized_client)"
    detail = f"{err_code}: {err_desc}".strip(": ") if (err_code or err_desc) else f"HTTP {status}"
    return err_code, f"Google OAuth 令牌交换失败 ({detail})"


class OAuthTokenManager:
    """线程安全单飞 OAuth2 access_token 管理器（绝不在异常或日志中泄露明文凭据）。"""

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        pool: ProxiedPool,
        on_refresh_token_rotated: Optional[Callable[[str], None]] = None,
        on_auth_expired: Optional[Callable[[str], None]] = None,
    ):
        self._client_id = str(client_id or "").strip()
        self._client_secret = str(client_secret or "").strip()
        self._refresh_token = str(refresh_token or "").strip()
        self._pool = pool
        self._on_rotated = on_refresh_token_rotated
        self._on_expired = on_auth_expired
        self._lock = threading.Lock()
        self._access_token = ""
        self._expires_monotonic = 0.0

    def get_token(
        self,
        *,
        force_refresh: bool = False,
        fresh_conn: bool = False,
        timing_sink: Optional[dict[str, float]] = None,
    ) -> str:
        now = time.monotonic()
        if not force_refresh and self._access_token and (self._expires_monotonic - now) > TOKEN_REFRESH_MARGIN:
            return self._access_token

        with self._lock:
            now = time.monotonic()
            if not force_refresh and self._access_token and (self._expires_monotonic - now) > TOKEN_REFRESH_MARGIN:
                return self._access_token
            if not self._client_id or not self._client_secret or not self._refresh_token:
                raise GDriveAuthError("Google Drive OAuth 凭据不完整（缺少 client_id / client_secret / refresh_token）")

            form = urllib.parse.urlencode(
                {
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                    "refresh_token": self._refresh_token,
                    "grant_type": "refresh_token",
                }
            ).encode("utf-8")

            t0 = time.monotonic()
            try:
                resp = self._pool.request(
                    "POST",
                    GOOGLE_TOKEN_URL,
                    headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
                    body=form,
                    follow_redirects=False,
                    fresh_conn=fresh_conn,
                )
            except ProxyError:
                raise
            oauth_ms = round((time.monotonic() - t0) * 1000.0, 1)
            if timing_sink is not None:
                for k in ("proxy_ms", "tls_ms"):
                    if k in resp.timing and k not in timing_sink:
                        timing_sink[k] = resp.timing[k]
                timing_sink["oauth_ms"] = oauth_ms

            if resp.status != 200:
                err_code, msg = _parse_oauth_error(resp.body, resp.status)
                is_ig = err_code == "invalid_grant"
                if is_ig:
                    self._access_token = ""
                    self._expires_monotonic = 0.0
                    if self._on_expired:
                        try:
                            self._on_expired(msg)
                        except Exception:
                            pass
                raise GDriveAuthError(msg, invalid_grant=is_ig)

            try:
                data = json.loads(resp.body.decode("utf-8"))
            except Exception as exc:
                raise GDriveAuthError("Google OAuth 返回非 JSON 响应") from exc

            access_tok = str(data.get("access_token") or "").strip()
            if not access_tok:
                raise GDriveAuthError("Google OAuth 响应缺少 access_token")
            expires_in = max(60, int(data.get("expires_in") or 3599))
            self._access_token = access_tok
            self._expires_monotonic = time.monotonic() + float(expires_in)

            new_rt = str(data.get("refresh_token") or "").strip()
            if new_rt and new_rt != self._refresh_token:
                self._refresh_token = new_rt
                if self._on_rotated:
                    try:
                        self._on_rotated(new_rt)
                    except Exception:
                        pass
            return access_tok

    def invalidate(self) -> None:
        with self._lock:
            self._access_token = ""
            self._expires_monotonic = 0.0


class OAuthPKCEStore:
    """网页 PKCE 授权会话临时存储（内存保存 15 分钟，一次性消费）。"""

    def __init__(self, *, ttl_seconds: float = 900.0, max_sessions: int = 64):
        self._ttl = max(60.0, float(ttl_seconds))
        self._max = max(8, int(max_sessions))
        self._lock = threading.Lock()
        self._sessions: dict[str, dict[str, Any]] = {}
        self._tickets: dict[str, dict[str, Any]] = {}

    def _prune_locked(self) -> None:
        now = time.monotonic()
        for store in (self._sessions, self._tickets):
            expired = [k for k, v in store.items() if (now - float(v["ts"])) > self._ttl]
            for k in expired:
                store.pop(k, None)
            while len(store) > self._max:
                oldest = next(iter(store))
                store.pop(oldest, None)

    def store_ticket(self, cred: dict[str, str]) -> str:
        tid = secrets.token_urlsafe(24)
        with self._lock:
            self._prune_locked()
            self._tickets[tid] = {
                "client_id": str(cred.get("client_id") or ""),
                "client_secret": str(cred.get("client_secret") or ""),
                "refresh_token": str(cred.get("refresh_token") or ""),
                "ts": time.monotonic(),
            }
        return tid

    def peek_ticket(self, ticket: str) -> Optional[dict[str, str]]:
        tid = str(ticket or "").strip()
        if not tid:
            return None
        with self._lock:
            self._prune_locked()
            v = self._tickets.get(tid)
            if v is None:
                return None
            return {
                "client_id": str(v["client_id"]),
                "client_secret": str(v["client_secret"]),
                "refresh_token": str(v["refresh_token"]),
            }

    def consume_ticket(self, ticket: str) -> Optional[dict[str, str]]:
        tid = str(ticket or "").strip()
        if not tid:
            return None
        with self._lock:
            self._prune_locked()
            v = self._tickets.pop(tid, None)
            if v is None:
                return None
            return {
                "client_id": str(v["client_id"]),
                "client_secret": str(v["client_secret"]),
                "refresh_token": str(v["refresh_token"]),
            }

    def start(
        self,
        *,
        client_id: str,
        client_secret: str,
        scope: str = DEFAULT_SCOPE,
        redirect_uri: str = DEFAULT_REDIRECT_URI,
    ) -> dict[str, str]:
        cid = str(client_id or "").strip()
        csec = str(client_secret or "").strip()
        if not cid or not csec:
            raise GDriveAuthError("请先填写您的 Google OAuth client_id 与 client_secret")
        verifier = secrets.token_urlsafe(48)
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
        state = secrets.token_urlsafe(24)

        params = {
            "client_id": cid,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": scope or DEFAULT_SCOPE,
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        auth_url = f"{GOOGLE_AUTH_URL}?{urllib.parse.urlencode(params)}"
        with self._lock:
            self._prune_locked()
            self._sessions[state] = {
                "client_id": cid,
                "client_secret": csec,
                "verifier": verifier,
                "redirect_uri": redirect_uri,
                "ts": time.monotonic(),
            }
        return {
            "auth_url": auth_url,
            "state": state,
            "redirect_uri": redirect_uri,
            "scope": scope or DEFAULT_SCOPE,
        }

    def finish(
        self,
        *,
        state: str,
        redirected_url: str,
        proxy: ProxySpec,
    ) -> dict[str, str]:
        st = str(state or "").strip()
        raw_input = str(redirected_url or "").strip()
        if not st or not raw_input:
            raise GDriveAuthError("缺少授权会话 state 或回跳地址")

        with self._lock:
            self._prune_locked()
            sess = self._sessions.get(st)
        if sess is None:
            raise GDriveAuthError("授权会话已过期（超过 15 分钟）或不存在，请重新点击「生成授权链接」")

        code = ""
        if raw_input.startswith(("http://", "https://")) or ("code=" in raw_input):
            parsed = urllib.parse.urlsplit(raw_input if "://" in raw_input else f"http://localhost/?{raw_input.lstrip('?')}")
            qs = urllib.parse.parse_qs(parsed.query)
            if qs.get("error"):
                raise GDriveAuthError(f"Google 授权被拒绝或取消: {qs['error'][0]}")
            url_state = (qs.get("state") or [""])[0].strip()
            if url_state and url_state != st:
                raise GDriveAuthError("回跳 URL 的 state 参数与当前授权会话不匹配，请使用本次生成的链接")
            code = (qs.get("code") or [""])[0].strip()
        else:
            code = raw_input

        if not code:
            raise GDriveAuthError("未能从粘贴内容中提取授权 code，请完整复制浏览器地址栏 URL")

        pool = ProxiedPool(proxy, timeout=25.0)
        try:
            form = urllib.parse.urlencode(
                {
                    "client_id": sess["client_id"],
                    "client_secret": sess["client_secret"],
                    "code": code,
                    "code_verifier": sess["verifier"],
                    "redirect_uri": sess["redirect_uri"],
                    "grant_type": "authorization_code",
                }
            ).encode("utf-8")
            resp = pool.request(
                "POST",
                GOOGLE_TOKEN_URL,
                headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
                body=form,
                follow_redirects=False,
            )
        finally:
            pool.close()

        if resp.status != 200:
            _, msg = _parse_oauth_error(resp.body, resp.status)
            raise GDriveAuthError(msg)

        try:
            data = json.loads(resp.body.decode("utf-8"))
        except Exception as exc:
            raise GDriveAuthError("Google OAuth 令牌接口返回异常数据") from exc

        rtok = str(data.get("refresh_token") or "").strip()
        if not rtok:
            raise GDriveAuthError(
                "Google 未返回 refresh_token（通常因之前已授权过该应用）。"
                "请在 Google 账号安全页移除该应用后重试，或直接粘贴 rclone.conf。"
            )
        with self._lock:
            self._sessions.pop(st, None)
        return {
            "client_id": str(sess["client_id"]),
            "client_secret": str(sess["client_secret"]),
            "refresh_token": rtok,
            "access_token": str(data.get("access_token") or ""),
        }


__all__ = [
    "GOOGLE_AUTH_URL",
    "GOOGLE_TOKEN_URL",
    "DEFAULT_REDIRECT_URI",
    "DEFAULT_SCOPE",
    "GDriveAuthError",
    "OAuthTokenManager",
    "OAuthPKCEStore",
]
