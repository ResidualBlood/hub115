# -*- coding: utf-8 -*-
"""
用户自助中心（挂载于 8116 的 /hub/ 与 /hub/invite/{token}）：
  - 使用已有 Emby 账号密码登录并自动关联 emby_users；
  - 兑换一次性/多次邀请 Token，通过 115 扫码（或粘贴 Cookie）绑定自有 115；
  - 严格用户密封加密（KEK + Emby 密码 + 设备令牌），服务器日志与管理端绝不接触明文 Cookie；
  - 用户可自行查看绑定状态（UID 尾号/空间/额度）、重新扫码、修改秒存文件夹与上限、扫描秒存目录、查看/熔断会话、一键解绑销毁密钥。
"""

from __future__ import annotations

import json
import secrets
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Optional

from ..core.config import HubConfig
from ..core.db import connect, transaction, utc_now_iso
from ..playback.accounts import AccountManager
from ..playback.scheduler import SessionTracker
from ..vault import Vault
from .emby import EmbyBridge

PORTAL_COOKIE = "hub115_portal"
STATIC_DIR = Path(__file__).resolve().parent / "static"


class PortalService:
    def __init__(
        self,
        cfg: HubConfig,
        vault: Vault,
        accounts: AccountManager,
        sessions: SessionTracker,
        emby: EmbyBridge,
        *,
        logger: Optional[Callable[[str], None]] = None,
    ):
        self.cfg = cfg
        self.vault = vault
        self.accounts = accounts
        self.sessions = sessions
        self.emby = emby
        self.logger = logger
        self._lock = threading.Lock()
        # sid -> {emby_user_id, emby_user_name, emby_token, invite_id, exp}
        self._web_sessions: dict[str, dict[str, Any]] = {}
        # ip -> (fail_count, lock_until)
        self._fails: dict[str, tuple[int, float]] = {}

    def _log(self, msg: str) -> None:
        if self.logger:
            self.logger(msg)

    # ---------------------------------------------------------------- 会话管理
    def _prune_sessions_locked(self) -> None:
        now = time.time()
        for k in [k for k, v in self._web_sessions.items() if v["exp"] <= now]:
            self._web_sessions.pop(k, None)

    def get_session(self, cookie_header: str) -> Optional[dict[str, Any]]:
        sid = ""
        for part in str(cookie_header or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == PORTAL_COOKIE:
                sid = v.strip()
                break
        if not sid:
            return None
        now = time.time()
        with self._lock:
            self._prune_sessions_locked()
            s = self._web_sessions.get(sid)
            if s is None or s["exp"] <= now:
                return None
            return dict(s, sid=sid)

    def create_session(self, *, emby_user_id: str, emby_user_name: str, emby_token: str, invite_id: Optional[int]) -> str:
        sid = secrets.token_urlsafe(24)
        with self._lock:
            self._prune_sessions_locked()
            self._web_sessions[sid] = {
                "emby_user_id": emby_user_id,
                "emby_user_name": emby_user_name,
                "emby_token": emby_token,
                "invite_id": invite_id,
                "exp": time.time() + 12 * 3600,
            }
        return sid

    def destroy_session(self, sid: str) -> None:
        with self._lock:
            self._web_sessions.pop(sid, None)

    def _check_throttle(self, *keys: str) -> float:
        now = time.time()
        with self._lock:
            if len(self._fails) > 5000:
                self._fails = {k: v for k, v in self._fails.items() if v[1] > now}
            worst = 0.0
            for k in keys:
                if not k:
                    continue
                _cnt, until = self._fails.get(k, (0, 0.0))
                rem = until - now
                if rem > worst:
                    worst = rem
            return worst

    def _record_login_result(self, keys: tuple[str, ...], ok: bool) -> None:
        now = time.time()
        with self._lock:
            for k in keys:
                if not k:
                    continue
                if ok:
                    self._fails.pop(k, None)
                else:
                    cnt, _ = self._fails.get(k, (0, 0.0))
                    cnt += 1
                    until = now + 180.0 if cnt >= 5 else 0.0
                    self._fails[k] = (0 if until else cnt, until)

    # ---------------------------------------------------------------- 邀请校验
    def validate_invite(self, token: str, *, emby_user_id: str = "") -> dict[str, Any]:
        tok = str(token or "").strip()
        if not tok:
            raise ValueError("缺少邀请码")
        th = self.vault.hash_lookup(tok)
        conn = connect(self.cfg.db_path, readonly=True)
        try:
            row = conn.execute("SELECT * FROM invites WHERE token_hash = ? LIMIT 1", (th,)).fetchone()
        finally:
            conn.close()
        if row is None:
            raise ValueError("邀请链接无效")
        if int(row["revoked"]):
            raise ValueError("该邀请链接已被管理员撤销")
        if row["expires_at"] and str(row["expires_at"]) < utc_now_iso():
            raise ValueError("该邀请链接已过期")
        if int(row["max_uses"]) > 0 and int(row["used"]) >= int(row["max_uses"]):
            raise ValueError("该邀请链接使用次数已用完")
        bind_uid = str(row["bind_emby_user_id"] or "").strip()
        if emby_user_id and bind_uid and bind_uid != str(emby_user_id):
            raise ValueError("该邀请链接已指定专用 Emby 账号，当前登录账号不匹配")
        return {
            "id": int(row["id"]),
            "bind_emby_user_id": bind_uid,
            "bind_emby_name": str(row["bind_emby_name"] or ""),
            "max_uses": int(row["max_uses"]),
            "used": int(row["used"]),
            "expires_at": row["expires_at"],
            "note": str(row["note"] or ""),
        }

    def _reserve_invite(self, invite_id: int, emby_user_id: str, emby_user_name: str) -> None:
        """在绑定前原子校验并预占一次邀请计数，杜绝并发复用单次邀请码或已撤销邀请码。"""
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            with transaction(conn):
                row = conn.execute("SELECT * FROM invites WHERE id = ?", (int(invite_id),)).fetchone()
                if row is None or int(row["revoked"]):
                    raise ValueError("邀请链接已失效或已被撤销")
                exp_s = str(row["expires_at"] or "").strip()
                if exp_s:
                    if len(exp_s) == 10 and exp_s[4] == "-" and exp_s[7] == "-":
                        exp_s = exp_s + "T23:59:59Z"
                    if exp_s < utc_now_iso():
                        raise ValueError("邀请链接已过期")
                if int(row["max_uses"]) > 0 and int(row["used"]) >= int(row["max_uses"]):
                    raise ValueError("邀请链接次数已用尽")
                bind_uid = str(row["bind_emby_user_id"] or "").strip()
                if bind_uid and bind_uid != str(emby_user_id):
                    raise ValueError("该邀请链接已指定其他 Emby 账号")
                try:
                    hist = json.loads(row["used_by_json"] or "[]")
                except Exception:
                    hist = []
                hist.append({"uid": emby_user_id, "name": emby_user_name, "at": utc_now_iso()})
                conn.execute(
                    "UPDATE invites SET used = used + 1, used_by_json = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(hist[-50:], ensure_ascii=False), utc_now_iso(), int(invite_id)),
                )
        finally:
            conn.close()

    def _rollback_invite(self, invite_id: int, emby_user_id: str) -> None:
        """绑定失败时回滚先前预占的邀请计数。"""
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            with transaction(conn):
                row = conn.execute("SELECT used, used_by_json FROM invites WHERE id = ?", (int(invite_id),)).fetchone()
                if row is None:
                    return
                new_used = max(0, int(row["used"] or 0) - 1)
                try:
                    hist = json.loads(row["used_by_json"] or "[]")
                except Exception:
                    hist = []
                for idx in range(len(hist) - 1, -1, -1):
                    if isinstance(hist[idx], dict) and hist[idx].get("uid") == emby_user_id:
                        hist.pop(idx)
                        break
                conn.execute(
                    "UPDATE invites SET used = ?, used_by_json = ?, updated_at = ? WHERE id = ?",
                    (new_used, json.dumps(hist[-50:], ensure_ascii=False), utc_now_iso(), int(invite_id)),
                )
        except Exception:
            pass
        finally:
            conn.close()

    # ---------------------------------------------------------------- 路由分发（返回 status, ctype, bytes, extra_headers）
    def handle(
        self,
        *,
        method: str,
        path: str,
        query: dict[str, list[str]],
        headers: dict[str, str],
        body_bytes: bytes,
        client_ip: str,
    ) -> tuple[int, str, bytes, dict[str, str]]:
        def _json(code: int, obj: Any, extra: Optional[dict[str, str]] = None) -> tuple[int, str, bytes, dict[str, str]]:
            return code, "application/json; charset=utf-8", json.dumps(obj, ensure_ascii=False).encode("utf-8"), (extra or {})

        def _err(code: int, msg: str) -> tuple[int, str, bytes, dict[str, str]]:
            return _json(code, {"ok": False, "error": msg})

        if not self.cfg.proxy.portal_enabled:
            return _err(404, "用户自助中心未启用")

        # 页面入口：/hub、/hub/、/hub/invite/{token}
        if method in ("GET", "HEAD") and (path in ("/hub", "/hub/") or path.startswith("/hub/invite/")):
            html_p = STATIC_DIR / "portal.html"
            if not html_p.is_file():
                return _err(500, "缺少 portal.html")
            return 200, "text/html; charset=utf-8", html_p.read_bytes(), {"Cache-Control": "no-cache"}

        sess = self.get_session(headers.get("Cookie") or headers.get("cookie") or "")

        # 公开信息（含邀请状态预检）
        if method == "GET" and path == "/hub/api/info":
            inv_tok = (query.get("invite") or [""])[0].strip()
            inv_info = None
            inv_err = ""
            if inv_tok:
                try:
                    inv_info = self.validate_invite(inv_tok)
                except ValueError as exc:
                    inv_err = str(exc)
            return _json(
                200,
                {
                    "ok": True,
                    "logged_in": sess is not None,
                    "external_emby_url": self.cfg.proxy.external_emby_url,
                    "notice": self.cfg.proxy.notice,
                    "default_cache_dir": self.cfg.proxy.default_cache_dir,
                    "default_cache_quota_gb": self.cfg.proxy.default_cache_quota_gb,
                    "invite": inv_info,
                    "invite_error": inv_err,
                },
            )

        def _parse_json_obj() -> Optional[dict[str, Any]]:
            if not body_bytes:
                return {}
            try:
                obj = json.loads(body_bytes.decode("utf-8"))
                return obj if isinstance(obj, dict) else None
            except Exception:
                return None

        is_https = (headers.get("X-Forwarded-Proto") or headers.get("x-forwarded-proto") or "").lower() == "https"
        sec_attr = "; Secure" if is_https else ""

        # 登录（使用已有 Emby 账号密码）
        if method == "POST" and path == "/hub/api/login":
            body = _parse_json_obj()
            if body is None:
                return _err(400, "请求格式错误")
            username = str(body.get("username") or "").strip()
            password = str(body.get("password") or "")
            inv_tok = str(body.get("invite_token") or "").strip()
            if not username or not password:
                return _err(400, "请输入您的 Emby 用户名与密码")
            ukey = f"user:{username.lower()}"
            rem = self._check_throttle(client_ip, ukey)
            if rem > 0:
                return _err(429, f"登录失败次数过多，请 {int(rem) + 1} 秒后再试")
            try:
                uid, uname, tok = self.emby.authenticate_by_name(username, password)
            except PermissionError as exc:
                self._record_login_result((client_ip, ukey), False)
                return _err(401, str(exc))
            except Exception as exc:
                return _err(502, str(exc))
            self._record_login_result((client_ip, ukey), True)

            inv_id: Optional[int] = None
            if inv_tok:
                try:
                    inv = self.validate_invite(inv_tok, emby_user_id=uid)
                    inv_id = int(inv["id"])
                except ValueError as exc:
                    return _err(403, str(exc))

            # 若该用户已绑定自有 115，用刚验证通过的密码立即解锁 DEK 并为当前 Token 签发设备封装
            acc = self.accounts.get_user_account(uid)
            if acc is not None and acc.secret_id:
                conn = connect(self.cfg.db_path, readonly=False)
                try:
                    self.vault.add_token_wrap_with_password(conn, acc.secret_id, password, tok)
                except Exception:
                    pass
                finally:
                    conn.close()

            sid = self.create_session(emby_user_id=uid, emby_user_name=uname, emby_token=tok, invite_id=inv_id)
            cookie_hdr = f"{PORTAL_COOKIE}={sid}; Path=/hub; Max-Age=43200; HttpOnly; SameSite=Strict{sec_attr}"
            self._log(f"[portal] Emby 用户登录成功 user={uname}({uid[:8]}) invite={inv_id or '-'}")
            return _json(200, {"ok": True, "user": {"id": uid, "name": uname}}, {"Set-Cookie": cookie_hdr})

        if method == "POST" and path == "/hub/api/logout":
            if sess is not None:
                self.destroy_session(sess["sid"])
            return _json(200, {"ok": True}, {"Set-Cookie": f"{PORTAL_COOKIE}=; Path=/hub; Max-Age=0; HttpOnly; SameSite=Strict{sec_attr}"})

        # 以下接口均需登录
        if sess is None:
            return _err(401, "请先使用您的 Emby 账号登录")
        if method == "POST" and (headers.get("X-Hub115") or headers.get("x-hub115")) != "1":
            return _err(403, "缺少安全请求头")

        uid = sess["emby_user_id"]
        uname = sess["emby_user_name"]
        scope = f"user:{uid}"

        # 我的信息
        if method == "GET" and path == "/hub/api/me":
            return _json(200, self._build_me(sess))

        # 扫码流程
        if method == "POST" and path == "/hub/api/qr/start":
            body = _parse_json_obj()
            if body is None:
                return _err(400, "请求格式错误")
            app = str(body.get("app") or "alipaymini").strip()
            try:
                res = self.accounts.qr.start(app=app, owner_scope=scope)
                return _json(200, {"ok": True, **res})
            except Exception as exc:
                return _err(502, f"生成二维码失败: {exc}")

        if method == "GET" and path.startswith("/hub/api/qr/image/"):
            qsid = path.rsplit("/", 1)[-1]
            try:
                png = self.accounts.qr.fetch_qr_png(qsid, owner_scope=scope)
                return 200, "image/png", png, {"Cache-Control": "no-store"}
            except Exception as exc:
                return _err(404, str(exc))

        if method == "GET" and path.startswith("/hub/api/qr/poll/"):
            qsid = path.rsplit("/", 1)[-1]
            try:
                return _json(200, {"ok": True, **self.accounts.qr.poll(qsid, owner_scope=scope)})
            except Exception as exc:
                return _err(502, str(exc))

        # 绑定 / 更新自有 115（强制用户密封，绝不落明文 Cookie）
        if method == "POST" and path == "/hub/api/bind":
            body = _parse_json_obj()
            if body is None:
                return _err(400, "请求格式错误")
            password = str(body.get("password") or "")
            if not password:
                return _err(400, "为确保您的 Cookie 严格由个人密钥加密，请再次输入您的 Emby 密码")
            # 二次核验 Emby 密码，确保存入 Vault 的密码封装 100% 准确
            try:
                v_uid, v_name, fresh_tok = self.emby.authenticate_by_name(uname, password)
                if v_uid != uid:
                    return _err(403, "身份校验不匹配")
            except PermissionError:
                return _err(401, "Emby 密码校验失败")
            except Exception as exc:
                return _err(502, str(exc))

            # 先查管理员是否已禁封当前 Emby 用户（防止重新绑定绕过 deny/停用）
            conn0 = connect(self.cfg.db_path, readonly=True)
            try:
                urow = conn0.execute("SELECT mode, enabled FROM emby_users WHERE emby_user_id = ?", (uid,)).fetchone()
            finally:
                conn0.close()
            if urow is not None and (not int(urow["enabled"]) or str(urow["mode"]) == "deny"):
                return _err(403, "您的账号已被管理员禁止绑定或播放 115 媒体库")

            # 校验是否有权绑定（已有绑定 / 管理员已设 mode='own' / 携带有效邀请码）
            existing_acc = self.accounts.get_user_account(uid)
            need_consume_invite: Optional[int] = None
            if existing_acc is None:
                inv_id = sess.get("invite_id")
                inv_tok = str(body.get("invite_token") or "").strip()
                if inv_tok:
                    try:
                        inv_id = int(self.validate_invite(inv_tok, emby_user_id=uid)["id"])
                    except ValueError as exc:
                        return _err(403, str(exc))
                is_own_allowed = urow is not None and str(urow["mode"]) == "own"
                if inv_id is None and not is_own_allowed:
                    return _err(403, "绑定自有 115 需要管理员签发的邀请链接")
                need_consume_invite = inv_id

            qsid = str(body.get("session_id") or "").strip()
            raw_cookie = str(body.get("cookie") or "").strip()
            login_app = ""
            if qsid:
                try:
                    raw_cookie, login_app = self.accounts.qr.consume_cookie(qsid, owner_scope=scope)
                except Exception as exc:
                    return _err(400, str(exc))
            if not raw_cookie:
                return _err(400, "请先完成扫码确认或粘贴有效 115 Cookie")

            cache_dir = str(body.get("cache_dir_path") or self.cfg.proxy.default_cache_dir).strip()
            try:
                quota_gb = int(body.get("cache_quota_gb") or self.cfg.proxy.default_cache_quota_gb)
            except (TypeError, ValueError):
                return _err(400, "配额参数必须为整数")
            old_ck = str(body.get("old_cookie") or "").strip()

            # 在执行绑定前原子预占邀请次数，彻底杜绝并发复用或使用已撤销邀请
            if need_consume_invite is not None:
                try:
                    self._reserve_invite(need_consume_invite, uid, v_name)
                except ValueError as exc:
                    return _err(403, str(exc))

            try:
                res = self.accounts.bind_user_account(
                    emby_user_id=uid,
                    emby_user_name=v_name,
                    cookie_str=raw_cookie,
                    emby_password=password,
                    emby_token=fresh_tok,
                    login_app=login_app,
                    cache_dir_path=cache_dir,
                    cache_quota_gb=quota_gb,
                    old_cookie_str=old_ck,
                )
            except Exception as exc:
                if need_consume_invite is not None:
                    self._rollback_invite(need_consume_invite, uid)
                return _err(400, f"绑定失败: {exc}")

            if need_consume_invite is not None:
                with self._lock:
                    if sess["sid"] in self._web_sessions:
                        self._web_sessions[sess["sid"]]["invite_id"] = None

            self._log(f"[portal] 用户 {v_name} 成功绑定自有 115 ({res['uid_masked']})，已用户密封加密")
            return _json(200, {"ok": True, "bound": res})

        # 更新秒存目录与限额
        if method == "POST" and path == "/hub/api/prefs":
            body = _parse_json_obj()
            if body is None:
                return _err(400, "请求格式错误")
            try:
                qgb = int(body.get("cache_quota_gb") or self.cfg.proxy.default_cache_quota_gb)
                res = self.accounts.update_user_account_prefs(
                    uid,
                    cache_dir_path=str(body.get("cache_dir_path") or self.cfg.proxy.default_cache_dir),
                    cache_quota_gb=qgb,
                    token=sess["emby_token"],
                )
                return _json(200, {"ok": True, **res})
            except Exception as exc:
                return _err(400, str(exc))

        # 扫描用户自己的秒存目录
        if method == "POST" and path == "/hub/api/scan":
            acc = self.accounts.get_user_account(uid)
            if acc is None:
                return _err(400, "尚未绑定自有 115")
            try:
                res = self.accounts.scan_cache_dir(acc.id, token=sess["emby_token"])
                return _json(200, {"ok": True, **res})
            except Exception as exc:
                return _err(400, str(exc))

        # 熔断自己的某个会话
        if method == "POST" and path == "/hub/api/sessions/kill":
            body = _parse_json_obj()
            if body is None:
                return _err(400, "请求格式错误")
            skey = str(body.get("session_key") or "").strip()
            if not skey.startswith(uid + ":"):
                return _err(403, "只能熔断本人播放会话")
            killed = self.sessions.kill_session(skey)
            return _json(200, {"ok": killed is not None})

        # 一键解绑（立即销毁密钥，不可恢复）
        if method == "POST" and path == "/hub/api/unbind":
            ok = self.accounts.unbind_user_account(uid)
            self._log(f"[portal] 用户 {uname} 已解除自有 115 绑定并销毁密钥")
            return _json(200, {"ok": ok})

        return _err(404, "not found")

    def _build_me(self, sess: dict[str, Any]) -> dict[str, Any]:
        uid = sess["emby_user_id"]
        uname = sess["emby_user_name"]
        conn = connect(self.cfg.db_path, readonly=True)
        try:
            urow = conn.execute("SELECT * FROM emby_users WHERE emby_user_id = ?", (uid,)).fetchone()
            arow = conn.execute(
                "SELECT a.*, "
                "(SELECT COUNT(*) FROM account_files f WHERE f.account_id = a.id AND f.state = 'ready') AS cached_files, "
                "(SELECT COALESCE(SUM(f.size), 0) FROM account_files f WHERE f.account_id = a.id AND f.state = 'ready') AS cached_bytes "
                "FROM accounts a WHERE a.kind = 'user' AND a.owner_emby_user_id = ? LIMIT 1",
                (uid,),
            ).fetchone()
            since = int(time.time()) - 86400
            today_xfer = int(
                conn.execute(
                    "SELECT COUNT(*) FROM play_events WHERE emby_user_id = ? AND ts >= ? "
                    "AND tier IN ('O2T','R2T','O2R+R2T') AND status = 302",
                    (uid, since),
                ).fetchone()[0]
            )
            recent = [
                dict(r)
                for r in conn.execute(
                    "SELECT ts, tier, name, client_type, status, ms, detail FROM play_events "
                    "WHERE emby_user_id = ? ORDER BY id DESC LIMIT 20",
                    (uid,),
                ).fetchall()
            ]
        finally:
            conn.close()

        bound = None
        if arow is not None:
            bound = {
                "uid_masked": str(arow["uid_masked"]),
                "login_app": str(arow["login_app"]),
                "state": str(arow["state"]),
                "last_error": str(arow["last_error"] or ""),
                "cache_dir_path": str(arow["cache_dir_path"]),
                "cache_quota_bytes": int(arow["cache_quota_bytes"]),
                "space_total": int(arow["space_total"]),
                "space_used": int(arow["space_used"]),
                "cached_files": int(arow["cached_files"]),
                "cached_bytes": int(arow["cached_bytes"]),
                "unlocked": self.vault.is_unlocked(str(arow["secret_id"])),
                "updated_at": str(arow["updated_at"]),
            }

        mode = str(urow["mode"]) if urow is not None else self.cfg.proxy.default_user_mode
        can_bind = (bound is not None) or (mode == "own") or (sess.get("invite_id") is not None)
        return {
            "ok": True,
            "user": {
                "id": uid,
                "name": uname,
                "mode": mode,
                "max_streams": int(urow["max_streams"]) if urow else 3,
                "daily_transfer_limit": int(urow["daily_transfer_limit"]) if urow else self.cfg.proxy.daily_transfer_limit,
                "today_transfers": today_xfer,
                "expires_at": urow["expires_at"] if urow else None,
            },
            "can_bind": can_bind,
            "has_invite": sess.get("invite_id") is not None,
            "bound": bound,
            "sessions": self.sessions.list_active(emby_user_id=uid),
            "recent": recent,
            "external_emby_url": self.cfg.proxy.external_emby_url,
            "notice": self.cfg.proxy.notice,
            "default_cache_dir": self.cfg.proxy.default_cache_dir,
            "default_cache_quota_gb": self.cfg.proxy.default_cache_quota_gb,
        }


__all__ = ["PORTAL_COOKIE", "PortalService"]
