# -*- coding: utf-8 -*-
"""
Phase 2 115 账号管理（pool 负载均衡池 / relay 中转护盾 / user 用户自备）：
  - 全部凭据经 Vault 加密密封，管理接口永远只返回 UID 尾号与状态，绝不暴露明文 Cookie；
  - 从内存解封 Cookie 构建独立 P115ApiClient（每账号独立 <= rate 次/秒限速，零明文文件落盘）；
  - 支持 115 扫码登录会话（服务端代收 Cookie 并直接密封，浏览器全程不接触 Cookie）；
  - 支持一键扫描小号已有秒存目录（如 /最近接收）导入 account_files，以及按配额 LRU 自动清理。
"""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from api115 import (
    BatchFatalError,
    NativeCookieClient,
    P115ApiClient,
    P115Gate,
    PartialBatchError,
    create_cookie_client,
    default_cookie_path,
    fetch_qrcode_image,
    parse_cookie_meta,
)
from api115.login import APPS as LOGIN_APPS

from ..core.config import HubConfig
from ..core.db import connect, transaction, utc_now_iso
from ..vault import Vault, VaultDecryptError, VaultLockedError

LogFn = Callable[[str], None]


def mask_uid(uid: str | int) -> str:
    s = str(uid or "").strip()
    if len(s) <= 4:
        return "****" + s
    return "****" + s[-4:]


def normalize_cache_dir(path: str) -> str:
    s = str(path or "").strip().replace("\\", "/")
    parts = [p for p in s.split("/") if p]
    return "/" + "/".join(parts) if parts else "/hub115_cache"


@dataclass(frozen=True, slots=True)
class AccountInfo:
    id: int
    kind: str  # 'pool' | 'relay' | 'user'
    name: str
    owner_emby_user_id: Optional[str]
    uid_masked: str
    uid_hash: str
    login_app: str
    secret_id: str
    cache_dir_path: str
    cache_dir_cid: str
    cache_quota_bytes: int
    max_concurrent: int
    weight: int
    rate: float
    enabled: bool
    state: str
    space_total: int
    space_used: int
    fail_streak: int
    last_error: str
    total_dispatches: int
    cooldown_until: str = ""


def _row_to_account(r: sqlite3.Row) -> AccountInfo:
    keys = r.keys() if hasattr(r, "keys") else ()
    cd = str(r["cooldown_until"] or "") if "cooldown_until" in keys else ""
    return AccountInfo(
        id=int(r["id"]),
        kind=str(r["kind"]),
        name=str(r["name"]),
        owner_emby_user_id=str(r["owner_emby_user_id"]) if r["owner_emby_user_id"] else None,
        uid_masked=str(r["uid_masked"] or ""),
        uid_hash=str(r["uid_hash"] or ""),
        login_app=str(r["login_app"] or ""),
        secret_id=str(r["secret_id"] or ""),
        cache_dir_path=str(r["cache_dir_path"] or "/hub115_cache"),
        cache_dir_cid=str(r["cache_dir_cid"] or ""),
        cache_quota_bytes=int(r["cache_quota_bytes"] or 0),
        max_concurrent=int(r["max_concurrent"] or 5),
        weight=int(r["weight"] or 100),
        rate=float(r["rate"] or 2.5),
        enabled=bool(r["enabled"]),
        state=str(r["state"] or "active"),
        space_total=int(r["space_total"] or 0),
        space_used=int(r["space_used"] or 0),
        fail_streak=int(r["fail_streak"] or 0),
        last_error=str(r["last_error"] or ""),
        total_dispatches=int(r["total_dispatches"] or 0),
        cooldown_until=cd,
    )


class QRLoginManager:
    """115 扫码登录会话管理（后台单线程长轮询 + 前端毫秒只读查询，彻底杜绝阻塞浏览器连接池与并发换码）。"""

    def __init__(self, *, ttl_seconds: float = 300.0):
        self.ttl_seconds = float(ttl_seconds)
        self._lock = threading.Lock()
        self._sessions: dict[str, dict[str, Any]] = {}

    def _prune_locked(self) -> None:
        now = time.time()
        dead = [sid for sid, s in self._sessions.items() if now - s["created_at"] > self.ttl_seconds + 30]
        for sid in dead:
            self._sessions.pop(sid, None)

    def _watch_session(self, sid: str, uid: str, token: dict[str, Any], app: str, deadline: float) -> None:
        """单一后台线程执行 115 长轮询，实时更新内存状态并在确认后唯一一次换取 Cookie。"""
        while time.time() < deadline:
            with self._lock:
                sess = self._sessions.get(sid)
                if sess is None or sess["status"] in ("confirmed", "expired", "canceled", "error"):
                    return
            try:
                st_resp = NativeCookieClient.login_qrcode_scan_status(token, timeout=30.0)
            except Exception as exc:
                # 115 长轮询偶发超时/断连属于正常等待，短暂退避继续轮询
                if "timed out" in str(exc).lower() or "timeout" in str(exc).lower():
                    continue
                time.sleep(1.5)
                continue

            data = st_resp.get("data") if isinstance(st_resp, dict) else None
            if not isinstance(data, dict):
                time.sleep(1.0)
                continue
            code = int(data.get("status") or 0)
            if code == 0:
                continue
            if code == 1:
                with self._lock:
                    if sid in self._sessions and self._sessions[sid]["status"] == "waiting":
                        self._sessions[sid]["status"] = "scanned"
                continue
            if code in (-1, -2):
                with self._lock:
                    if sid in self._sessions:
                        self._sessions[sid]["status"] = "expired" if code == -1 else "canceled"
                        self._sessions[sid]["message"] = "二维码已过期，请重新生成" if code == -1 else "已在手机端取消登录"
                return
            if code == 2:
                try:
                    res = NativeCookieClient.login_qrcode_scan_result(uid, app=app, timeout=20.0)
                    cookies = (res.get("data") or {}).get("cookie") if isinstance(res, dict) else None
                    if not isinstance(cookies, dict) or not cookies:
                        msg = (res.get("error") or res.get("message") or res.get("errno") or "空响应") if isinstance(res, dict) else str(res)
                        with self._lock:
                            if sid in self._sessions:
                                self._sessions[sid]["status"] = "error"
                                self._sessions[sid]["message"] = f"115 登录换取凭据失败: {msg}"
                        return
                    ck_str = "; ".join(f"{k}={v}" for k, v in cookies.items())
                    with self._lock:
                        if sid in self._sessions:
                            self._sessions[sid]["status"] = "confirmed"
                            self._sessions[sid]["cookie"] = ck_str
                            self._sessions[sid]["message"] = ""
                    return
                except Exception as exc:
                    with self._lock:
                        if sid in self._sessions:
                            self._sessions[sid]["status"] = "error"
                            self._sessions[sid]["message"] = f"换取 115 Cookie 异常: {exc}"
                    return
        with self._lock:
            if sid in self._sessions and self._sessions[sid]["status"] in ("waiting", "scanned"):
                self._sessions[sid]["status"] = "expired"
                self._sessions[sid]["message"] = "二维码已超时，请重新生成"

    def start(self, *, app: str = "alipaymini", owner_scope: str = "admin") -> dict[str, Any]:
        eff_app = str(app or "alipaymini").strip().lower()
        if eff_app not in LOGIN_APPS:
            eff_app = "alipaymini"
        resp = NativeCookieClient.login_qrcode_token("web", timeout=15.0)
        data = resp.get("data") or {}
        uid = str(data.get("uid") or "").strip()
        if not uid:
            raise RuntimeError(f"获取 115 二维码失败: {resp}")
        sid = secrets.token_urlsafe(18)
        now = time.time()
        with self._lock:
            self._prune_locked()
            self._sessions[sid] = {
                "uid": uid,
                "token": data,
                "app": eff_app,
                "owner_scope": owner_scope,
                "status": "waiting",
                "message": "",
                "cookie": "",
                "created_at": now,
            }
        t = threading.Thread(
            target=self._watch_session,
            args=(sid, uid, dict(data), eff_app, now + self.ttl_seconds),
            name=f"qr-watch-{sid[:6]}",
            daemon=True,
        )
        t.start()
        return {
            "session_id": sid,
            "uid": uid,
            "app": eff_app,
            "app_label": LOGIN_APPS.get(eff_app, eff_app),
            "qrcode_text": str(data.get("qrcode") or f"https://115.com/scan/dg-{uid}"),
        }

    def fetch_qr_png(self, session_id: str, *, owner_scope: Optional[str] = None) -> bytes:
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess is None or (owner_scope is not None and sess["owner_scope"] != owner_scope):
                raise KeyError("扫码会话不存在或已过期")
            uid = sess["uid"]
        return fetch_qrcode_image(uid, timeout=15.0)

    def poll(self, session_id: str, *, owner_scope: Optional[str] = None) -> dict[str, Any]:
        """纯内存即时读取扫码状态（0 网络阻塞，毫秒返回）。"""
        with self._lock:
            self._prune_locked()
            sess = self._sessions.get(session_id)
            if sess is None or (owner_scope is not None and sess["owner_scope"] != owner_scope):
                return {"status": "expired", "message": "二维码已过期，请刷新重试"}
            return {
                "status": str(sess["status"]),
                "app": str(sess["app"]),
                "message": str(sess.get("message") or ""),
            }

    def peek_cookie(self, session_id: str, *, owner_scope: Optional[str] = None) -> tuple[str, str]:
        """只读取出已确认会话的 (cookie_str, app)，不立即销毁（待上层校验落盘成功后再 discard）。"""
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess is None or (owner_scope is not None and sess["owner_scope"] != owner_scope):
                raise RuntimeError("扫码会话不存在或已过期，请重新扫码")
            if sess.get("status") == "error":
                raise RuntimeError(str(sess.get("message") or "扫码登录失败，请重新扫码"))
            ck = str(sess.get("cookie") or "").strip()
            if not ck:
                raise RuntimeError("尚未完成手机确认，请先在 115 App 点击确认登录")
            return ck, str(sess.get("app") or "")

    def discard(self, session_id: str) -> None:
        if not session_id:
            return
        with self._lock:
            self._sessions.pop(session_id, None)

    def consume_cookie(self, session_id: str, *, owner_scope: Optional[str] = None) -> tuple[str, str]:
        """一次性取出并擦除已确认会话的 (cookie_str, app)（先验 owner_scope 再 pop 防跨用户误毁会话）。"""
        ck, app = self.peek_cookie(session_id, owner_scope=owner_scope)
        self.discard(session_id)
        return ck, app


class AccountManager:
    """统一账号池 + 用户自有账号生命周期管理器（线程安全）。"""

    def __init__(self, cfg: HubConfig, vault: Vault, *, logger: Optional[LogFn] = None):
        self.cfg = cfg
        self.vault = vault
        self.logger = logger
        self._client_lock = threading.Lock()
        self._init_locks: dict[int, threading.Lock] = {}
        self._cache_lock = threading.Lock()
        self._acc_cache_at: float = 0.0
        self._acc_cache: list[AccountInfo] = []
        self._wrapped_tokens: set[tuple[str, str]] = set()
        # account_id -> (P115ApiClient, P115Gate, secret_id)
        self._clients: dict[int, tuple[P115ApiClient, P115Gate, str]] = {}
        self.qr = QRLoginManager()

    def _log(self, msg: str) -> None:
        if self.logger:
            self.logger(msg)

    def _open_db(self, *, readonly: bool = False) -> sqlite3.Connection:
        return connect(self.cfg.db_path, readonly=readonly)

    def invalidate_account_cache(self) -> None:
        with self._cache_lock:
            self._acc_cache_at = 0.0

    def _load_all_cached(self) -> list[AccountInfo]:
        now = time.monotonic()
        with self._cache_lock:
            if (now - self._acc_cache_at) < 5.0 and self._acc_cache_at > 0.0:
                return list(self._acc_cache)
        if not self.cfg.db_path.is_file():
            return []
        conn = self._open_db(readonly=True)
        try:
            rows = conn.execute("SELECT * FROM accounts ORDER BY id").fetchall()
            items = [_row_to_account(r) for r in rows]
        finally:
            conn.close()
        with self._cache_lock:
            self._acc_cache = items
            self._acc_cache_at = time.monotonic()
        return list(items)

    def _check_uid_isolation(
        self,
        conn: sqlite3.Connection,
        uid: str,
        uid_hash: str,
        *,
        exclude_account_id: Optional[int] = None,
    ) -> None:
        """强制大号与小号 UID 隔离，并阻止同一 115 账号重复入库建出双闸门。"""
        try:
            cp = (
                Path(self.cfg.account.cookie_path).expanduser()
                if str(self.cfg.account.cookie_path or "").strip()
                else default_cookie_path()
            )
            if cp.is_file():
                master_uid = parse_cookie_meta(cp.read_text(encoding="utf-8").strip())[0] or ""
                if master_uid and str(uid).strip() == master_uid:
                    raise ValueError("安全拦截：禁止将大号（冷库主账号）添加为播放小号、中转号或用户自备账号")
        except ValueError:
            raise
        except Exception:
            pass
        if exclude_account_id is not None:
            dup = conn.execute(
                "SELECT id, name, kind FROM accounts WHERE uid_hash = ? AND id <> ? LIMIT 1",
                (uid_hash, int(exclude_account_id)),
            ).fetchone()
        else:
            dup = conn.execute(
                "SELECT id, name, kind FROM accounts WHERE uid_hash = ? LIMIT 1",
                (uid_hash,),
            ).fetchone()
        if dup is not None:
            raise ValueError(f"该 115 账号已被绑定为「{dup['name']}」({dup['kind']} #{dup['id']})，禁止重复添加")

    # ---------------------------------------------------------------- 查询（只读 + 5s 内存热缓存）
    def get_account(self, account_id: int) -> Optional[AccountInfo]:
        aid = int(account_id)
        for a in self._load_all_cached():
            if a.id == aid:
                return a
        return None

    def get_user_account(self, emby_user_id: str) -> Optional[AccountInfo]:
        uid = str(emby_user_id)
        for a in self._load_all_cached():
            if a.kind == "user" and a.owner_emby_user_id == uid:
                return a
        return None

    def list_accounts(self, *, kinds: Optional[tuple[str, ...]] = None) -> list[AccountInfo]:
        items = self._load_all_cached()
        if not kinds:
            return items
        kset = set(kinds)
        return [a for a in items if a.kind in kset]

    def public_account_list(self, *, kinds: tuple[str, ...] = ("pool", "relay")) -> list[dict[str, Any]]:
        conn = self._open_db()
        try:
            ph = ",".join("?" for _ in kinds)
            rows = conn.execute(
                f"SELECT a.*, "
                f"(SELECT COUNT(*) FROM account_files f WHERE f.account_id = a.id AND f.state = 'ready') AS cached_files, "
                f"(SELECT COALESCE(SUM(f.size), 0) FROM account_files f WHERE f.account_id = a.id AND f.state = 'ready') AS cached_bytes "
                f"FROM accounts a WHERE a.kind IN ({ph}) ORDER BY a.kind DESC, a.id",
                list(kinds),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                out.append(
                    {
                        "id": int(r["id"]),
                        "kind": str(r["kind"]),
                        "name": str(r["name"]),
                        "uid_masked": str(r["uid_masked"]),
                        "login_app": str(r["login_app"]),
                        "cache_dir_path": str(r["cache_dir_path"]),
                        "cache_dir_cid": str(r["cache_dir_cid"]),
                        "cache_quota_bytes": int(r["cache_quota_bytes"]),
                        "max_concurrent": int(r["max_concurrent"]),
                        "weight": int(r["weight"]),
                        "rate": float(r["rate"]),
                        "enabled": bool(r["enabled"]),
                        "state": str(r["state"]),
                        "space_total": int(r["space_total"]),
                        "space_used": int(r["space_used"]),
                        "space_checked_at": r["space_checked_at"],
                        "fail_streak": int(r["fail_streak"]),
                        "cooldown_until": str(r["cooldown_until"] or "") if "cooldown_until" in r.keys() else "",
                        "last_error": str(r["last_error"] or ""),
                        "total_dispatches": int(r["total_dispatches"]),
                        "cached_files": int(r["cached_files"]),
                        "cached_bytes": int(r["cached_bytes"]),
                        "updated_at": str(r["updated_at"]),
                    }
                )
            return out
        finally:
            conn.close()

    # ---------------------------------------------------------------- 校验 Cookie 并准备目录/空间
    def _probe_cookie(self, cookie_str: str, cache_dir_path: str, rate: float) -> dict[str, Any]:
        ck = str(cookie_str or "").strip()
        if not ck or "UID=" not in ck or "CID=" not in ck or "SEID=" not in ck:
            raise ValueError("Cookie 格式不完整，必须包含 UID / CID / SEID")
        api, gate = create_cookie_client(ck, rate=rate, logger=self._log)
        try:
            uid_int, _uk = api.cookie_client.verify_cookie_live()
            uid_s = str(uid_int)
            meta_uid, ssoent, _ = parse_cookie_meta(ck)
            sp = {"total": 0, "used": 0}
            try:
                sp = api.get_space_info()
            except Exception as exc:
                self._log(f"[accounts] 查询空间信息失败（已忽略，继续绑定）: {exc}")
            norm_dir = normalize_cache_dir(cache_dir_path)
            rel_dir = norm_dir.lstrip("/")
            cid = api.ensure_dir(rel_dir, pid="0") if rel_dir else "0"
            return {
                "uid": uid_s or (meta_uid or ""),
                "ssoent": ssoent or "",
                "space_total": int(sp.get("total") or 0),
                "space_used": int(sp.get("used") or 0),
                "cache_dir_path": norm_dir,
                "cache_dir_cid": str(cid),
            }
        finally:
            gate.close()

    # ---------------------------------------------------------------- 创建 / 更新服务端密封账号（pool / relay）
    def upsert_server_account(
        self,
        *,
        account_id: Optional[int] = None,
        kind: str = "pool",
        name: str = "",
        cookie_str: str = "",
        login_app: str = "",
        cache_dir_path: str = "",
        cache_quota_gb: Optional[int] = None,
        max_concurrent: Optional[int] = None,
        weight: int = 100,
        rate: Optional[float] = None,
        enabled: bool = True,
    ) -> dict[str, Any]:
        if kind not in ("pool", "relay"):
            raise ValueError(f"非法账号角色: {kind!r}（仅支持 pool / relay）")
        eff_rate = min(3.0, max(0.5, float(rate if rate is not None else self.cfg.proxy.rate)))
        eff_dir = normalize_cache_dir(cache_dir_path or self.cfg.proxy.default_cache_dir)
        eff_quota = int(max(1, int(cache_quota_gb if cache_quota_gb is not None else self.cfg.proxy.default_cache_quota_gb)) * (1024**3))
        eff_conc = max(1, int(max_concurrent if max_concurrent is not None else self.cfg.proxy.account_max_concurrent))
        eff_weight = max(1, int(weight or 100))

        now = utc_now_iso()
        conn = self._open_db()
        try:
            if account_id is not None:
                cur = conn.execute("SELECT * FROM accounts WHERE id = ? AND kind IN ('pool','relay')", (int(account_id),)).fetchone()
                if cur is None:
                    raise ValueError(f"未找到账号 #{account_id}")
                sec_id = str(cur["secret_id"])
                uid_masked = str(cur["uid_masked"])
                uid_hash = str(cur["uid_hash"])
                cid = str(cur["cache_dir_cid"])
                sp_total = int(cur["space_total"])
                sp_used = int(cur["space_used"])
                app_s = login_app or str(cur["login_app"])
                state = str(cur["state"])
                last_err = str(cur["last_error"] or "")

                old_sec_to_shred = ""
                if cookie_str.strip():
                    meta = self._probe_cookie(cookie_str, eff_dir, eff_rate)
                    uid_masked = mask_uid(meta["uid"])
                    uid_hash = self.vault.hash_lookup(meta["uid"])
                    self._check_uid_isolation(conn, meta["uid"], uid_hash, exclude_account_id=int(account_id))
                    cid = meta["cache_dir_cid"]
                    sp_total = meta["space_total"]
                    sp_used = meta["space_used"]
                    app_s = login_app or meta["ssoent"] or app_s
                    aad = f"server:{kind}:{uid_hash}"
                    # 始终分配新 secret_id，确保 Proxy 进程立刻感知凭据轮换、不复用旧 DEK 缓存
                    old_sec_to_shred = sec_id
                    sec_id = self.vault.seal_server(conn, cookie_str.strip(), aad=aad, secret_id=None)
                    state = "active"
                    last_err = ""
                    self.evict_client(int(account_id))
                elif eff_dir != str(cur["cache_dir_path"]):
                    # 仅更改了秒存目录：用现有客户端解析新目录 CID
                    api = self.get_client(int(account_id))
                    cid = api.ensure_dir(eff_dir.lstrip("/"), pid="0") if eff_dir.lstrip("/") else "0"

                with transaction(conn):
                    conn.execute(
                        "UPDATE accounts SET kind=?, name=?, uid_masked=?, uid_hash=?, login_app=?, secret_id=?, "
                        "cache_dir_path=?, cache_dir_cid=?, cache_quota_bytes=?, max_concurrent=?, weight=?, rate=?, "
                        "enabled=?, state=?, space_total=?, space_used=?, space_checked_at=?, fail_streak=0, "
                        "cooldown_until=NULL, last_error=?, updated_at=? WHERE id=?",
                        (
                            kind,
                            (name or str(cur["name"])).strip(),
                            uid_masked,
                            uid_hash,
                            app_s,
                            sec_id,
                            eff_dir,
                            cid,
                            eff_quota,
                            eff_conc,
                            eff_weight,
                            eff_rate,
                            1 if enabled else 0,
                            state if enabled else "disabled",
                            sp_total,
                            sp_used,
                            now,
                            last_err,
                            now,
                            int(account_id),
                        ),
                    )
                if old_sec_to_shred and old_sec_to_shred != sec_id:
                    try:
                        self.vault.shred(conn, old_sec_to_shred)
                    except Exception:
                        pass
                if not enabled:
                    self.evict_client(int(account_id))
                self.invalidate_account_cache()
                return {"id": int(account_id), "uid_masked": uid_masked, "cache_dir_cid": cid}

            # 新建账号必须提供 Cookie
            if not cookie_str.strip():
                raise ValueError("新增账号必须扫码或填写 Cookie")
            meta = self._probe_cookie(cookie_str, eff_dir, eff_rate)
            uid_masked = mask_uid(meta["uid"])
            uid_hash = self.vault.hash_lookup(meta["uid"])
            self._check_uid_isolation(conn, meta["uid"], uid_hash)
            app_s = login_app or meta["ssoent"]
            aad = f"server:{kind}:{uid_hash}"
            sec_id = self.vault.seal_server(conn, cookie_str.strip(), aad=aad)
            eff_name = name.strip() or (f"中转号-{meta['uid'][-4:]}" if kind == "relay" else f"小号-{meta['uid'][-4:]}")
            try:
                with transaction(conn):
                    cur = conn.execute(
                        "INSERT INTO accounts("
                        "kind, name, uid_masked, uid_hash, login_app, secret_id, cache_dir_path, cache_dir_cid, "
                        "cache_quota_bytes, max_concurrent, weight, rate, enabled, state, space_total, space_used, "
                        "space_checked_at, created_at, updated_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            kind,
                            eff_name,
                            uid_masked,
                            uid_hash,
                            app_s,
                            sec_id,
                            meta["cache_dir_path"],
                            meta["cache_dir_cid"],
                            eff_quota,
                            eff_conc,
                            eff_weight,
                            eff_rate,
                            1 if enabled else 0,
                            "active" if enabled else "disabled",
                            meta["space_total"],
                            meta["space_used"],
                            now,
                            now,
                            now,
                        ),
                    )
                    new_id = int(cur.lastrowid)
            except Exception:
                try:
                    self.vault.shred(conn, sec_id)
                except Exception:
                    pass
                raise
            self.invalidate_account_cache()
            return {
                "id": new_id,
                "name": eff_name,
                "uid_masked": uid_masked,
                "cache_dir_path": meta["cache_dir_path"],
                "cache_dir_cid": meta["cache_dir_cid"],
                "space_total": meta["space_total"],
                "space_used": meta["space_used"],
            }
        finally:
            conn.close()

    # ---------------------------------------------------------------- 用户自备账号（用户密封）
    def bind_user_account(
        self,
        *,
        emby_user_id: str,
        emby_user_name: str,
        cookie_str: str,
        emby_password: str,
        emby_token: str = "",
        login_app: str = "",
        cache_dir_path: str = "",
        cache_quota_gb: Optional[int] = None,
        old_cookie_str: str = "",
    ) -> dict[str, Any]:
        """用户自助绑定/更新自有 115（严格用户密封，管理员无法解密）。"""
        eff_dir = normalize_cache_dir(cache_dir_path or self.cfg.proxy.default_cache_dir)
        eff_quota = int(max(10, int(cache_quota_gb if cache_quota_gb is not None else self.cfg.proxy.default_cache_quota_gb)) * (1024**3))
        eff_rate = min(3.0, max(0.5, float(self.cfg.proxy.rate)))
        meta = self._probe_cookie(cookie_str, eff_dir, eff_rate)
        uid_masked = mask_uid(meta["uid"])
        uid_hash = self.vault.hash_lookup(meta["uid"])
        now = utc_now_iso()

        conn = self._open_db()
        try:
            existing = conn.execute(
                "SELECT * FROM accounts WHERE kind = 'user' AND owner_emby_user_id = ? LIMIT 1",
                (str(emby_user_id),),
            ).fetchone()
            if existing is not None:
                # 防盗号校验：若切换为不同 115 UID，必须已通过 Emby 密码验证（调用方已校验）或提供同 UID 旧 Cookie
                prev_hash = str(existing["uid_hash"] or "")
                if prev_hash and prev_hash != uid_hash and not emby_password:
                    old_uid = parse_cookie_meta(old_cookie_str)[0] or ""
                    if not old_uid or self.vault.hash_lookup(old_uid) != prev_hash:
                        raise ValueError("更换为其他 115 账号时必须提供原账号 Cookie 或重新验证 Emby 密码")
                acc_id = int(existing["id"])
                self._check_uid_isolation(conn, meta["uid"], uid_hash, exclude_account_id=acc_id)
                old_sec = str(existing["secret_id"] or "")
                aad = f"user:{emby_user_id}:{uid_hash}"
                sec_id = self.vault.seal_user(
                    conn,
                    cookie_str.strip(),
                    aad=aad,
                    password=emby_password,
                    token=emby_token,
                    secret_id=None,
                )
                self.evict_client(acc_id)
                with transaction(conn):
                    conn.execute(
                        "UPDATE accounts SET name=?, uid_masked=?, uid_hash=?, login_app=?, secret_id=?, "
                        "cache_dir_path=?, cache_dir_cid=?, cache_quota_bytes=?, enabled=1, state='active', "
                        "space_total=?, space_used=?, space_checked_at=?, fail_streak=0, cooldown_until=NULL, last_error='', updated_at=? "
                        "WHERE id=?",
                        (
                            f"{emby_user_name} 自备",
                            uid_masked,
                            uid_hash,
                            login_app or meta["ssoent"],
                            sec_id,
                            meta["cache_dir_path"],
                            meta["cache_dir_cid"],
                            eff_quota,
                            meta["space_total"],
                            meta["space_used"],
                            now,
                            now,
                            acc_id,
                        ),
                    )
                    if prev_hash and prev_hash != uid_hash:
                        conn.execute("DELETE FROM account_files WHERE account_id = ?", (acc_id,))
                    self._ensure_emby_user_own_locked(conn, emby_user_id, emby_user_name, now)
                if old_sec and old_sec != sec_id:
                    try:
                        self.vault.shred(conn, old_sec)
                    except Exception:
                        pass
                self.invalidate_account_cache()
                return {
                    "account_id": acc_id,
                    "uid_masked": uid_masked,
                    "cache_dir_path": meta["cache_dir_path"],
                    "cache_quota_bytes": eff_quota,
                    "space_total": meta["space_total"],
                    "space_used": meta["space_used"],
                }

            self._check_uid_isolation(conn, meta["uid"], uid_hash)
            aad = f"user:{emby_user_id}:{uid_hash}"
            sec_id = self.vault.seal_user(
                conn,
                cookie_str.strip(),
                aad=aad,
                password=emby_password,
                token=emby_token,
            )
            try:
                with transaction(conn):
                    cur = conn.execute(
                        "INSERT INTO accounts("
                        "kind, name, owner_emby_user_id, uid_masked, uid_hash, login_app, secret_id, "
                        "cache_dir_path, cache_dir_cid, cache_quota_bytes, max_concurrent, weight, rate, "
                        "enabled, state, space_total, space_used, space_checked_at, created_at, updated_at"
                        ") VALUES ('user', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 100, ?, 1, 'active', ?, ?, ?, ?, ?)",
                        (
                            f"{emby_user_name} 自备",
                            str(emby_user_id),
                            uid_masked,
                            uid_hash,
                            login_app or meta["ssoent"],
                            sec_id,
                            meta["cache_dir_path"],
                            meta["cache_dir_cid"],
                            eff_quota,
                            self.cfg.proxy.account_max_concurrent,
                            eff_rate,
                            meta["space_total"],
                            meta["space_used"],
                            now,
                            now,
                            now,
                        ),
                    )
                    acc_id = int(cur.lastrowid)
                    self._ensure_emby_user_own_locked(conn, emby_user_id, emby_user_name, now)
            except Exception:
                try:
                    self.vault.shred(conn, sec_id)
                except Exception:
                    pass
                raise
            self.invalidate_account_cache()
            return {
                "account_id": acc_id,
                "uid_masked": uid_masked,
                "cache_dir_path": meta["cache_dir_path"],
                "cache_quota_bytes": eff_quota,
                "space_total": meta["space_total"],
                "space_used": meta["space_used"],
            }
        finally:
            conn.close()

    def _ensure_emby_user_own_locked(self, conn: sqlite3.Connection, uid: str, name: str, now: str) -> None:
        row = conn.execute("SELECT emby_user_id, mode FROM emby_users WHERE emby_user_id = ?", (str(uid),)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO emby_users(emby_user_id, name, mode, max_streams, daily_transfer_limit, "
                "allow_transcode, enabled, created_at, updated_at) VALUES (?, ?, 'own', 3, ?, 0, 1, ?, ?)",
                (str(uid), str(name), self.cfg.proxy.daily_transfer_limit, now, now),
            )
        else:
            # 绝不覆写管理员显式设置的 deny / local / master / assigned 模式
            cur_mode = str(row["mode"] or "")
            if cur_mode in ("deny", "local", "master", "assigned"):
                conn.execute(
                    "UPDATE emby_users SET name = COALESCE(NULLIF(?, ''), name), updated_at = ? WHERE emby_user_id = ?",
                    (str(name), now, str(uid)),
                )
            else:
                conn.execute(
                    "UPDATE emby_users SET name = COALESCE(NULLIF(?, ''), name), mode = 'own', updated_at = ? WHERE emby_user_id = ?",
                    (str(name), now, str(uid)),
                )

    def update_user_account_prefs(
        self,
        emby_user_id: str,
        *,
        cache_dir_path: str,
        cache_quota_gb: int,
        token: str = "",
        password: str = "",
    ) -> dict[str, Any]:
        acc = self.get_user_account(emby_user_id)
        if acc is None:
            raise ValueError("尚未绑定自有 115 账号")
        eff_dir = normalize_cache_dir(cache_dir_path)
        eff_quota = int(max(10, int(cache_quota_gb)) * (1024**3))
        cid = acc.cache_dir_cid
        if eff_dir != acc.cache_dir_path:
            api = self.get_client(acc.id, token=token, password=password)
            cid = api.ensure_dir(eff_dir.lstrip("/"), pid="0") if eff_dir.lstrip("/") else "0"
        now = utc_now_iso()
        conn = self._open_db()
        try:
            with transaction(conn):
                conn.execute(
                    "UPDATE accounts SET cache_dir_path=?, cache_dir_cid=?, cache_quota_bytes=?, updated_at=? WHERE id=?",
                    (eff_dir, str(cid), eff_quota, now, acc.id),
                )
        finally:
            conn.close()
        self.invalidate_account_cache()
        return {"cache_dir_path": eff_dir, "cache_dir_cid": str(cid), "cache_quota_bytes": eff_quota}

    def unbind_user_account(self, emby_user_id: str) -> bool:
        """用户解除绑定：立即密码学销毁 Cookie 密文与全部封装，不可恢复。"""
        acc = self.get_user_account(emby_user_id)
        if acc is None:
            return False
        self.evict_client(acc.id, secret_id=acc.secret_id)
        conn = self._open_db()
        try:
            self.vault.shred(conn, acc.secret_id)
            with transaction(conn):
                conn.execute("DELETE FROM accounts WHERE id = ?", (acc.id,))
                conn.execute(
                    "UPDATE emby_users SET mode = 'deny', updated_at = ? WHERE emby_user_id = ? AND mode = 'own'",
                    (utc_now_iso(), str(emby_user_id)),
                )
            self.invalidate_account_cache()
            return True
        finally:
            conn.close()

    def delete_account(self, account_id: int) -> bool:
        acc = self.get_account(account_id)
        if acc is None:
            return False
        self.evict_client(acc.id, secret_id=acc.secret_id)
        conn = self._open_db()
        try:
            self.vault.shred(conn, acc.secret_id)
            with transaction(conn):
                conn.execute("DELETE FROM accounts WHERE id = ?", (acc.id,))
            self.invalidate_account_cache()
            return True
        finally:
            conn.close()

    # ---------------------------------------------------------------- 客户端池（内存解封，绝不落明文文件）
    def evict_client(self, account_id: int, *, secret_id: str = "") -> None:
        aid = int(account_id)
        with self._client_lock:
            item = self._clients.pop(aid, None)
            if item is not None and not secret_id:
                secret_id = item[2]
            if secret_id:
                self._wrapped_tokens = {pair for pair in self._wrapped_tokens if pair[0] != secret_id}
        if secret_id and hasattr(self.vault, "evict_dek"):
            try:
                self.vault.evict_dek(secret_id)
            except Exception:
                pass
        if item is not None:
            try:
                item[1].close()
            except Exception:
                pass
        self.invalidate_account_cache()

    def close_all(self) -> None:
        with self._client_lock:
            items = list(self._clients.values())
            self._clients.clear()
            self._wrapped_tokens.clear()
        for _api, gate, _sid in items:
            try:
                gate.close()
            except Exception:
                pass

    def _get_init_lock(self, account_id: int) -> threading.Lock:
        with self._client_lock:
            lk = self._init_locks.get(account_id)
            if lk is None:
                lk = threading.Lock()
                self._init_locks[account_id] = lk
            return lk

    def get_client(
        self,
        account_id: int,
        *,
        token: str = "",
        password: str = "",
    ) -> P115ApiClient:
        acc = self.get_account(account_id)
        if acc is None:
            raise RuntimeError(f"账号 #{account_id} 不存在")
        if not acc.enabled or acc.state == "disabled":
            raise RuntimeError(f"账号 {acc.name} 已停用")
        if acc.state == "auth_failed":
            raise BatchFatalError(f"账号 {acc.name}（{acc.uid_masked}）Cookie 已失效，请重新扫码")

        with self._client_lock:
            cached = self._clients.get(acc.id)
            if cached is not None and cached[2] == acc.secret_id:
                need_wrap = False
                if acc.kind == "user" and token:
                    th = hashlib.sha256(token.encode("utf-8", errors="ignore")).hexdigest()[:16]
                    if (acc.secret_id, th) not in self._wrapped_tokens:
                        need_wrap = True
                        self._wrapped_tokens.add((acc.secret_id, th))
                api_cached = cached[0]
            else:
                api_cached = None
                need_wrap = False

        if api_cached is not None:
            if need_wrap:
                try:
                    conn = self._open_db()
                    try:
                        self.vault.unseal_user(conn, acc.secret_id, token=token, password=password, auto_wrap_token=True)
                    finally:
                        conn.close()
                except Exception:
                    pass
            return api_cached

        # 按账号串行双检锁：防止冷启动或 evict 后并发为同一账号建出多个独立 P115Gate
        init_lock = self._get_init_lock(acc.id)
        with init_lock:
            with self._client_lock:
                cached2 = self._clients.get(acc.id)
                if cached2 is not None and cached2[2] == acc.secret_id:
                    return cached2[0]

            expected_aad = (
                f"user:{acc.owner_emby_user_id}:{acc.uid_hash}"
                if acc.kind == "user"
                else f"server:{acc.kind}:{acc.uid_hash}"
            )
            conn = self._open_db(readonly=(acc.kind != "user" or not token))
            try:
                if acc.kind == "user":
                    cookie_str = self.vault.unseal_user(
                        conn, acc.secret_id, token=token, password=password, expected_aad=expected_aad
                    )
                else:
                    cookie_str = self.vault.unseal_server(conn, acc.secret_id, expected_aad=expected_aad)
            finally:
                conn.close()

            api, gate = create_cookie_client(
                cookie_str,
                rate=acc.rate,
                timeout=10.0,
                call_log_path=str(self.cfg.log_dir / "proxy_api_calls.jsonl"),
                logger=self._log,
            )
            with self._client_lock:
                old = self._clients.get(acc.id)
                self._clients[acc.id] = (api, gate, acc.secret_id)
                if acc.kind == "user" and token:
                    th = hashlib.sha256(token.encode("utf-8", errors="ignore")).hexdigest()[:16]
                    self._wrapped_tokens.add((acc.secret_id, th))
            if old is not None:
                try:
                    old[1].close()
                except Exception:
                    pass
            # 后台预取 user_key，将首次 upload_info 移出 L3 秒传关键路径
            def _prefetch_uk(c: P115ApiClient) -> None:
                try:
                    _ = c.cookie_client.user_key
                except Exception:
                    pass

            threading.Thread(target=_prefetch_uk, args=(api,), daemon=True).start()
            return api

    # ---------------------------------------------------------------- 状态维护 / 空间刷新 / 目录扫描 / LRU 清理
    def mark_auth_failed(self, account_id: int, reason: str) -> None:
        self.evict_client(account_id)
        conn = self._open_db()
        try:
            with transaction(conn):
                conn.execute(
                    "UPDATE accounts SET state='auth_failed', fail_streak=fail_streak+1, last_error=?, updated_at=? WHERE id=?",
                    (str(reason)[:300], utc_now_iso(), int(account_id)),
                )
        finally:
            conn.close()
        self.invalidate_account_cache()

    def mark_failure(self, account_id: int, reason: str) -> None:
        conn = self._open_db()
        try:
            with transaction(conn):
                row = conn.execute("SELECT fail_streak FROM accounts WHERE id=?", (int(account_id),)).fetchone()
                streak = (int(row["fail_streak"] or 0) if row is not None else 0) + 1
                # 连续失败指数冷却（60s -> 120s -> 240s ... 上限 1800s），避免坏号吸走全池流量
                cd_sec = min(60 * (2 ** max(0, streak - 1)), 1800) if streak >= 2 else 0
                cd_until = (
                    (datetime.now(timezone.utc) + timedelta(seconds=cd_sec)).strftime("%Y-%m-%dT%H:%M:%SZ")
                    if cd_sec > 0
                    else None
                )
                conn.execute(
                    "UPDATE accounts SET fail_streak=?, cooldown_until=?, last_error=?, updated_at=? WHERE id=?",
                    (streak, cd_until, str(reason)[:300], utc_now_iso(), int(account_id)),
                )
        finally:
            conn.close()
        self.invalidate_account_cache()

    def mark_ok(self, account_id: int, *, dispatched: bool = False) -> None:
        conn = self._open_db()
        try:
            with transaction(conn):
                if dispatched:
                    conn.execute(
                        "UPDATE accounts SET fail_streak=0, cooldown_until=NULL, last_error='', "
                        "total_dispatches=total_dispatches+1, updated_at=? WHERE id=?",
                        (utc_now_iso(), int(account_id)),
                    )
                else:
                    conn.execute(
                        "UPDATE accounts SET fail_streak=0, cooldown_until=NULL, last_error='', updated_at=? WHERE id=?",
                        (utc_now_iso(), int(account_id)),
                    )
        finally:
            conn.close()
        self.invalidate_account_cache()

    def refresh_space(self, account_id: int) -> dict[str, Any]:
        api = self.get_client(account_id)
        sp = api.get_space_info()
        total = int(sp.get("total") or 0)
        used = int(sp.get("used") or 0)
        now = utc_now_iso()
        new_state = None
        if total > 0:
            remain = max(0, total - used)
            if remain < 10 * (1024**3) or (used / total) >= 0.96:
                new_state = "full"
        conn = self._open_db()
        try:
            with transaction(conn):
                if new_state == "full":
                    conn.execute(
                        "UPDATE accounts SET space_total=?, space_used=?, space_checked_at=?, state='full', updated_at=? WHERE id=?",
                        (total, used, now, now, int(account_id)),
                    )
                else:
                    conn.execute(
                        "UPDATE accounts SET space_total=?, space_used=?, space_checked_at=?, "
                        "state = CASE WHEN state='full' THEN 'active' ELSE state END, updated_at=? WHERE id=?",
                        (total, used, now, now, int(account_id)),
                    )
        finally:
            conn.close()
        self.invalidate_account_cache()
        return {"total": total, "used": used, "remain": max(0, total - used)}

    def scan_cache_dir(self, account_id: int, *, token: str = "", password: str = "") -> dict[str, Any]:
        """平铺扫描小号的秒存目录（如 /最近接收），将已有文件全部导入 account_files 以实现零秒传首播 HIT。"""
        acc = self.get_account(account_id)
        if acc is None:
            raise ValueError(f"账号 #{account_id} 不存在")
        api = self.get_client(account_id, token=token, password=password)
        cid = acc.cache_dir_cid
        if not cid:
            rel = acc.cache_dir_path.lstrip("/")
            cid = api.ensure_dir(rel, pid="0") if rel else "0"
            conn0 = self._open_db()
            try:
                with transaction(conn0):
                    conn0.execute("UPDATE accounts SET cache_dir_cid=?, updated_at=? WHERE id=?", (str(cid), utc_now_iso(), acc.id))
            finally:
                conn0.close()
        files, _anc, reported = api.list_files_flat(str(cid))
        now = utc_now_iso()
        rows: list[tuple[Any, ...]] = []
        total_bytes = 0
        for f in files:
            sha1 = str(f.get("sha1") or "").strip().upper()
            pc = str(f.get("pickcode") or "").strip()
            fid = str(f.get("id") or "").strip()
            sz = int(f.get("size") or 0)
            nm = str(f.get("name") or "")
            if len(sha1) != 40 or not pc or not fid:
                continue
            total_bytes += sz
            rows.append((acc.id, sha1, fid, pc, sz, nm, "scan", "ready", now, now))

        conn = self._open_db()
        try:
            with transaction(conn):
                conn.executemany(
                    "INSERT INTO account_files("
                    "account_id, sha1, file_id, pickcode, size, name, source_kind, state, created_at, last_used_at, hit_count"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0) "
                    "ON CONFLICT(account_id, sha1) DO UPDATE SET "
                    "file_id=excluded.file_id, pickcode=excluded.pickcode, size=excluded.size, "
                    "name=excluded.name, state='ready', last_used_at=excluded.last_used_at",
                    rows,
                )
        finally:
            conn.close()
        self._log(f"[accounts] 扫描账号 #{acc.id}({acc.name}) 目录 {acc.cache_dir_path}：导入 {len(rows)} 个文件（共 {total_bytes / (1024**3):.2f} GB）")
        return {"account_id": acc.id, "imported": len(rows), "reported": reported, "bytes": total_bytes}

    def evict_quota_if_needed(self, account_id: int, api: P115ApiClient) -> int:
        """若本账号由 hub115 主动秒存的副本总体积超过 cache_quota_bytes，按 LRU 仅清理秒存副本（绝不删 probe/scan 自有存量文件）。"""
        acc = self.get_account(account_id)
        if acc is None or acc.cache_quota_bytes <= 0:
            return 0
        conn = self._open_db()
        try:
            total = int(
                conn.execute(
                    "SELECT COALESCE(SUM(size), 0) FROM account_files "
                    "WHERE account_id = ? AND state = 'ready' AND source_kind IN ('master', 'relay')",
                    (acc.id,),
                ).fetchone()[0]
            )
            if total <= acc.cache_quota_bytes:
                return 0
            target_total = int(acc.cache_quota_bytes * 0.85)
            victims = conn.execute(
                "SELECT sha1, file_id, size FROM account_files "
                "WHERE account_id = ? AND state = 'ready' AND source_kind IN ('master', 'relay') "
                "ORDER BY last_used_at ASC LIMIT 200",
                (acc.id,),
            ).fetchall()
        finally:
            conn.close()

        to_del_fids: list[str] = []
        freed = 0
        for v in victims:
            if total - freed <= target_total:
                break
            to_del_fids.append(str(v["file_id"]))
            freed += int(v["size"] or 0)
        if not to_del_fids:
            return 0
        deleted_fids: list[str] = []
        try:
            api.batch_delete(to_del_fids)
            deleted_fids = list(to_del_fids)
        except PartialBatchError as exc:
            pr = exc.partial_result if isinstance(exc.partial_result, dict) else {}
            deleted_fids = [str(x) for x in (pr.get("deleted_fids") or []) if x]
            self._log(f"[accounts] LRU 清理账号 #{acc.id}({acc.name}) 部分完成 ({len(deleted_fids)}/{len(to_del_fids)}): {exc}")
        except Exception as exc:
            self._log(f"[accounts] LRU 清理账号 #{acc.id}({acc.name}) 失败: {exc}")
            return 0
        if not deleted_fids:
            return 0
        conn2 = self._open_db()
        try:
            with transaction(conn2):
                ph = ",".join("?" for _ in deleted_fids)
                # 按 file_id 精确删除，避免并发新秒传写入的新 file_id 被按 sha1 误删
                conn2.execute(f"DELETE FROM account_files WHERE account_id = ? AND file_id IN ({ph})", [acc.id, *deleted_fids])
        finally:
            conn2.close()
        self._log(f"[accounts] LRU 清理账号 #{acc.id}({acc.name})：移除 {len(deleted_fids)} 个最旧秒存文件，释放 {freed / (1024**3):.2f} GB")
        return len(deleted_fids)


__all__ = [
    "AccountInfo",
    "AccountManager",
    "QRLoginManager",
    "mask_uid",
    "normalize_cache_dir",
]
