# -*- coding: utf-8 -*-
"""
hub115 回收站本地 6 位安全密码（RecyclePinStore / PinGrant / RecyclePinError）：
  - 与 115 官方回收站密码完全独立，仅用于本工具调用 OpenAPI 彻底删除/清空回收站前的二次防误删校验；
  - 独立持久化于 <data_dir>/recycle_pin.json（0600 权限 + 原子写 + mtime 热重载），无需升级 SQLite Schema；
  - 哈希：HMAC-SHA256(vault.pepper, domain + pin) -> PBKDF2-HMAC-SHA256(200,000 轮, 随机 16B 盐)，常量时间比对；
  - 一次性能力凭据 PinGrant：绑定 action (rb_delete|rb_clear) 与 scope (provider)，30 秒过期且仅可消费一次；
  - 全局持久化防爆破（先占后验 + BoundedSemaphore(1) 串行 KDF）：连续 5 次输错锁定 5/10/20/40/60 分钟，重启不解除。

威胁模型说明：
  本密码旨在防止误点击操作与 Web 会话 Cookie 被盗后的毁灭性删除，不防宿主机已被完全攻破（可读取本地数据目录的场景）。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional

PIN_RE = re.compile(r"^[0-9]{6}$")
PIN_HASH_ITER = 200_000
MAX_FAILS_BEFORE_LOCK = 5
BASE_LOCK_SECONDS = 300
MAX_LOCK_SECONDS = 3600
LOCK_LEVEL_DECAY_SECONDS = 86400
GRANT_TTL_SECONDS = 30.0
VALID_GRANT_ACTIONS = frozenset({"rb_delete", "rb_clear"})

_WEAK_PINS: frozenset[str] = frozenset(
    {d * 6 for d in "0123456789"}
    | {"012345", "123456", "234567", "345678", "456789"}
    | {"987654", "876543", "765432", "654321", "543210"}
)


class RecyclePinError(RuntimeError):
    """回收站本地安全密码校验与管理错误（严禁使用 HTTP 401，避免前端误跳登录页）。"""

    def __init__(self, msg: str, *, status: int = 400, code: str = "PIN_ERROR", extra: Optional[dict[str, Any]] = None):
        super().__init__(msg)
        self.status = int(status)
        self.code = str(code or "PIN_ERROR")
        self.extra = dict(extra or {})

    def to_payload(self) -> dict[str, Any]:
        return {"ok": False, "error": str(self), "code": self.code, **self.extra}


class PinGrant:
    """一次性回收站写操作授权凭据，仅由 RecyclePinStore.verify() 签发。"""

    def __init__(
        self,
        *,
        action: str,
        scope: str,
        expires_at: float,
        now_fn: Callable[[], float] = time.time,
        _issuer_token: object = None,
    ):
        if _issuer_token is not _GRANT_ISSUER_SENTINEL:
            raise RecyclePinError("禁止直接构造 PinGrant 授权凭据", status=403, code="PIN_GRANT_INVALID")
        self._action = str(action)
        self._scope = str(scope)
        self._expires_at = float(expires_at)
        self._now_fn = now_fn
        self._used = False
        self._lock = threading.Lock()

    @property
    def action(self) -> str:
        return self._action

    @property
    def scope(self) -> str:
        return self._scope

    def consume(self, expected_action: str, expected_scope: str) -> None:
        with self._lock:
            if self._used:
                raise RecyclePinError("安全验证凭据已被使用，请重新输入安全密码", status=403, code="PIN_GRANT_USED")
            if float(self._now_fn()) > self._expires_at:
                raise RecyclePinError("安全验证凭据已过期，请重新输入安全密码", status=403, code="PIN_GRANT_EXPIRED")
            if self._action != str(expected_action) or self._scope != str(expected_scope):
                raise RecyclePinError("安全验证凭据与当前操作不匹配", status=403, code="PIN_GRANT_SCOPE_MISMATCH")
            self._used = True


_GRANT_ISSUER_SENTINEL = object()


def _validate_pin_format(pin: Any, *, check_weak: bool = False) -> str:
    if pin is None or isinstance(pin, bool) or not isinstance(pin, str):
        raise RecyclePinError("请输入 6 位数字安全密码", status=400, code="PIN_FORMAT")
    if not PIN_RE.fullmatch(pin):
        raise RecyclePinError("安全密码必须是 6 位纯数字", status=400, code="PIN_FORMAT")
    if check_weak and pin in _WEAK_PINS:
        raise RecyclePinError("安全密码过于简单（不可为全同数字或连续顺/倒序），请更换组合", status=400, code="PIN_WEAK")
    return pin


def _pepper_fp(pepper: bytes) -> str:
    return hmac.new(pepper, b"hub115-recycle-pin-fp-v1", hashlib.sha256).hexdigest()[:8]


def _hash_pin(pin: str, pepper: bytes, *, salt: Optional[bytes] = None, iterations: int = PIN_HASH_ITER) -> str:
    salt_b = salt if salt is not None else secrets.token_bytes(16)
    pre = hmac.new(pepper, b"hub115-recycle-pin-v1\x00" + pin.encode("ascii"), hashlib.sha256).digest()
    dk = hashlib.pbkdf2_hmac("sha256", pre, salt_b, int(iterations))
    return (
        f"pbkdf2_sha256${int(iterations)}$"
        f"{base64.b64encode(salt_b).decode('ascii')}$"
        f"{base64.b64encode(dk).decode('ascii')}"
    )


def _verify_pin_hash(pin: str, stored: str, pepper: bytes) -> bool:
    try:
        alg, it_s, salt_b64, dk_b64 = str(stored or "").split("$", 3)
        if alg != "pbkdf2_sha256":
            return False
        iters = int(it_s)
        if iters < 50_000 or iters > 2_000_000:
            return False
        salt_b = base64.b64decode(salt_b64.encode("ascii"))
        want_dk = base64.b64decode(dk_b64.encode("ascii"))
    except Exception:
        return False
    pre = hmac.new(pepper, b"hub115-recycle-pin-v1\x00" + pin.encode("ascii"), hashlib.sha256).digest()
    got_dk = hashlib.pbkdf2_hmac("sha256", pre, salt_b, iters)
    return hmac.compare_digest(got_dk, want_dk)


def _default_state() -> dict[str, Any]:
    return {
        "version": 1,
        "hash": "",
        "pepper_fp": "",
        "pin_version": 0,
        "created_at": 0,
        "updated_at": 0,
        "fail_count": 0,
        "lock_level": 0,
        "locked_until": 0,
        "last_fail_at": 0,
    }


class RecyclePinStore:
    """回收站本地 6 位安全密码管理器（独立 JSON 持久化 + 0600 权限 + mtime 热重载 + 并发安全防爆破）。"""

    def __init__(
        self,
        path: Path,
        *,
        pepper_fn: Callable[[], bytes],
        now_fn: Callable[[], float] = time.time,
    ):
        self.path = Path(path)
        self._pepper_fn = pepper_fn
        self._now_fn = now_fn
        self._lock = threading.Lock()
        self._kdf_sem = threading.BoundedSemaphore(1)
        self._file_sig: Optional[tuple[int, int, int]] = None
        self._state: dict[str, Any] = _default_state()

    def _now(self) -> float:
        return float(self._now_fn())

    @staticmethod
    def _stat_sig(st: os.stat_result) -> tuple[int, int, int]:
        return (
            int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))),
            int(st.st_size),
            int(getattr(st, "st_ino", 0)),
        )

    def _reload_if_changed_locked(self) -> dict[str, Any]:
        try:
            st = self.path.stat()
            sig = self._stat_sig(st)
        except FileNotFoundError:
            if self._file_sig is not None:
                self._state = _default_state()
                self._file_sig = None
            return self._state
        except OSError as exc:
            raise RecyclePinError(
                f"无法读取回收站安全密码状态文件（请检查文件权限或执行 python -m hub115 recycle-pin reset）: {exc}",
                status=409,
                code="PIN_STATE_CORRUPT",
            ) from exc

        if sig != self._file_sig:
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                self._state = _default_state()
                self._file_sig = None
                return self._state
            except Exception as exc:
                raise RecyclePinError(
                    "回收站安全密码状态文件损坏或无权限读取（请执行 python -m hub115 recycle-pin reset 重置）",
                    status=409,
                    code="PIN_STATE_CORRUPT",
                ) from exc
            if not isinstance(raw, dict):
                raise RecyclePinError(
                    "回收站安全密码状态文件格式异常（请执行 python -m hub115 recycle-pin reset 重置）",
                    status=409,
                    code="PIN_STATE_CORRUPT",
                )
            merged = _default_state()
            merged.update(raw)
            now = self._now()
            # 防止系统时钟回拨造成永久锁死
            lu = int(merged.get("locked_until") or 0)
            if lu > int(now) + MAX_LOCK_SECONDS:
                merged["locked_until"] = int(now) + MAX_LOCK_SECONDS
            self._state = merged
            self._file_sig = sig
        return self._state

    def _save_locked(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        prev_owner: Optional[tuple[int, int]] = None
        if hasattr(os, "chown"):
            try:
                ost = self.path.stat()
                prev_owner = (int(ost.st_uid), int(ost.st_gid))
            except OSError:
                prev_owner = None
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        payload = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        fd = os.open(str(tmp), flags, 0o600)
        try:
            os.write(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        if prev_owner is not None and hasattr(os, "chown"):
            try:
                os.chown(tmp, prev_owner[0], prev_owner[1])
            except OSError:
                pass
        os.replace(tmp, self.path)
        self._state = dict(data)
        try:
            self._file_sig = self._stat_sig(self.path.stat())
        except OSError:
            self._file_sig = None

    def _get_pepper(self) -> bytes:
        p = self._pepper_fn()
        if not isinstance(p, (bytes, bytearray)) or len(p) < 16:
            raise RuntimeError("Vault pepper 不可用")
        return bytes(p)

    def _needs_reset(self, st: dict[str, Any], pepper: Optional[bytes]) -> bool:
        if not st.get("hash"):
            return False
        fp_stored = str(st.get("pepper_fp") or "").strip()
        if not fp_stored or pepper is None:
            return False
        return not hmac.compare_digest(fp_stored, _pepper_fp(pepper))

    def _clamp_lock_state_locked(self, st: dict[str, Any], now: float) -> tuple[bool, int]:
        lu = int(st.get("locked_until") or 0)
        if lu > int(now) + MAX_LOCK_SECONDS:
            lu = int(now) + MAX_LOCK_SECONDS
            st["locked_until"] = lu
        retry = max(0, int(lu - now))
        if retry > 0:
            return True, retry
        # 距上次失败超过 24 小时自动归零锁定档位
        last_f = int(st.get("last_fail_at") or 0)
        if last_f > 0 and (now - last_f) >= LOCK_LEVEL_DECAY_SECONDS:
            st["lock_level"] = 0
            st["fail_count"] = 0
        return False, 0

    def status(self, *, check_pepper: bool = True) -> dict[str, Any]:
        pepper: Optional[bytes] = None
        if check_pepper:
            try:
                pepper = self._get_pepper()
            except Exception:
                pepper = None
        with self._lock:
            try:
                st = self._reload_if_changed_locked()
            except RecyclePinError as exc:
                if exc.code == "PIN_STATE_CORRUPT":
                    return {
                        "set": True,
                        "locked": False,
                        "retry_after": 0,
                        "remaining_attempts": 0,
                        "needs_reset": True,
                        "corrupt": True,
                        "updated_at": 0,
                    }
                raise
            now = self._now()
            is_set = bool(st.get("hash"))
            locked, retry_after = self._clamp_lock_state_locked(st, now)
            fails = int(st.get("fail_count") or 0)
            rem = 0 if locked else max(0, MAX_FAILS_BEFORE_LOCK - fails)
            needs_reset = self._needs_reset(st, pepper) if is_set else False
            return {
                "set": is_set,
                "locked": locked,
                "retry_after": retry_after,
                "remaining_attempts": rem,
                "needs_reset": needs_reset,
                "updated_at": int(st.get("updated_at") or 0),
            }

    def setup(self, pin: Any, pin2: Any) -> dict[str, Any]:
        p1 = _validate_pin_format(pin, check_weak=True)
        p2 = _validate_pin_format(pin2, check_weak=False)
        if not hmac.compare_digest(p1, p2):
            raise RecyclePinError("两次输入的 6 位安全密码不一致", status=400, code="PIN_MISMATCH")
        pepper = self._get_pepper()
        with self._kdf_sem:
            hashed = _hash_pin(p1, pepper)
        fp = _pepper_fp(pepper)
        now_i = int(self._now())
        with self._lock:
            st = self._reload_if_changed_locked()
            if st.get("hash"):
                raise RecyclePinError("安全密码已设置，如需修改请使用修改密码功能", status=409, code="PIN_ALREADY_SET")
            new_st = {
                "version": 1,
                "hash": hashed,
                "pepper_fp": fp,
                "pin_version": int(st.get("pin_version") or 0) + 1,
                "created_at": now_i,
                "updated_at": now_i,
                "fail_count": 0,
                "lock_level": 0,
                "locked_until": 0,
                "last_fail_at": 0,
            }
            self._save_locked(new_st)
        return self.status()

    def _verify_internal(self, pin: Any) -> int:
        """
        核心校验（先占后验 + 串行 KDF + 全局持久化防爆破），成功返回当前 pin_version。
        """
        p = _validate_pin_format(pin, check_weak=False)
        pepper = self._get_pepper()

        # 1) 锁内先检查状态并预占 1 次失败计数（防止 N 个并发请求绕过 5 次阈值）
        with self._lock:
            try:
                st = self._reload_if_changed_locked()
            except RecyclePinError as exc:
                if exc.code == "PIN_STATE_CORRUPT":
                    return {
                        "set": True,
                        "locked": False,
                        "retry_after": 0,
                        "remaining_attempts": 0,
                        "needs_reset": True,
                        "corrupt": True,
                        "updated_at": 0,
                    }
                raise
            now = self._now()
            if not st.get("hash"):
                raise RecyclePinError("请先设置 hub115 本地 6 位回收站安全密码", status=428, code="PIN_NOT_SET")
            if self._needs_reset(st, pepper):
                raise RecyclePinError(
                    "检测到本地加密主密钥变更，安全密码需要重置（请执行 python -m hub115 recycle-pin reset）",
                    status=409,
                    code="PIN_RESET_REQUIRED",
                )
            locked, retry_after = self._clamp_lock_state_locked(st, now)
            if locked:
                raise RecyclePinError(
                    f"安全密码输错次数过多，已暂时锁定（请 {retry_after} 秒后再试，或使用 CLI 解锁）",
                    status=429,
                    code="PIN_LOCKED",
                    extra={"retry_after": retry_after},
                )
            stored_hash = str(st["hash"])
            pin_ver = int(st.get("pin_version") or 1)
            new_fails = int(st.get("fail_count") or 0) + 1
            cur_level = int(st.get("lock_level") or 0)
            st_upd = dict(st)
            st_upd["last_fail_at"] = int(now)
            if new_fails >= MAX_FAILS_BEFORE_LOCK:
                lock_sec = min(BASE_LOCK_SECONDS * (2 ** cur_level), MAX_LOCK_SECONDS)
                st_upd["fail_count"] = 0
                st_upd["lock_level"] = cur_level + 1
                st_upd["locked_until"] = int(now) + int(lock_sec)
                rem_after = 0
                triggered_lock = int(lock_sec)
            else:
                st_upd["fail_count"] = new_fails
                rem_after = MAX_FAILS_BEFORE_LOCK - new_fails
                triggered_lock = 0
            self._save_locked(st_upd)

        # 2) 在单槽信号量内做 PBKDF2，避免 CPU 洪峰
        with self._kdf_sem:
            ok = _verify_pin_hash(p, stored_hash, pepper)

        if not ok:
            if triggered_lock > 0:
                raise RecyclePinError(
                    f"安全密码错误次数达到上限，已锁定 {triggered_lock // 60} 分钟（也可通过 CLI 解锁或重置）",
                    status=429,
                    code="PIN_LOCKED",
                    extra={"retry_after": triggered_lock, "remaining_attempts": 0},
                )
            raise RecyclePinError(
                f"安全密码错误，还剩 {rem_after} 次尝试机会",
                status=403,
                code="PIN_INVALID",
                extra={"remaining_attempts": rem_after},
            )

        # 3) 校验通过：清零失败计数与锁定档位（仅在 pin_version 未被并发重置/修改时写回）
        with self._lock:
            st2 = self._reload_if_changed_locked()
            if int(st2.get("pin_version") or 0) == pin_ver and st2.get("hash"):
                st_ok = dict(st2)
                st_ok["fail_count"] = 0
                st_ok["lock_level"] = 0
                st_ok["locked_until"] = 0
                self._save_locked(st_ok)
        return pin_ver

    def verify(self, pin: Any, *, action: str, scope: str) -> PinGrant:
        act = str(action or "").strip()
        sc = str(scope or "").strip()
        if act not in VALID_GRANT_ACTIONS or not sc:
            raise RecyclePinError("无效的安全授权动作或作用域", status=400, code="PIN_GRANT_INVALID")
        self._verify_internal(pin)
        return PinGrant(
            action=act,
            scope=sc,
            expires_at=self._now() + GRANT_TTL_SECONDS,
            now_fn=self._now_fn,
            _issuer_token=_GRANT_ISSUER_SENTINEL,
        )

    def change(self, old_pin: Any, pin: Any, pin2: Any) -> dict[str, Any]:
        # 先验证新密码格式与弱密码，再校验旧密码（参数非法不消耗尝试次数）
        new_p1 = _validate_pin_format(pin, check_weak=True)
        new_p2 = _validate_pin_format(pin2, check_weak=False)
        if not hmac.compare_digest(new_p1, new_p2):
            raise RecyclePinError("两次输入的新 6 位安全密码不一致", status=400, code="PIN_MISMATCH")
        old_p = _validate_pin_format(old_pin, check_weak=False)
        self._verify_internal(old_p)
        pepper = self._get_pepper()
        with self._kdf_sem:
            hashed = _hash_pin(new_p1, pepper)
        fp = _pepper_fp(pepper)
        now_i = int(self._now())
        with self._lock:
            st = self._reload_if_changed_locked()
            new_st = {
                "version": 1,
                "hash": hashed,
                "pepper_fp": fp,
                "pin_version": int(st.get("pin_version") or 0) + 1,
                "created_at": int(st.get("created_at") or now_i),
                "updated_at": now_i,
                "fail_count": 0,
                "lock_level": 0,
                "locked_until": 0,
                "last_fail_at": 0,
            }
            self._save_locked(new_st)
        return self.status()

    def unlock(self) -> dict[str, Any]:
        """仅解除当前锁定与失败计数，保留现有密码（供 CLI 使用，无需 pepper）。"""
        with self._lock:
            st = self._reload_if_changed_locked()
            if st.get("hash") or int(st.get("locked_until") or 0) > 0 or int(st.get("fail_count") or 0) > 0:
                upd = dict(st)
                upd["fail_count"] = 0
                upd["lock_level"] = 0
                upd["locked_until"] = 0
                self._save_locked(upd)
        return self.status(check_pepper=False)

    def reset(self) -> dict[str, Any]:
        """清除已存安全密码哈希并解除锁定，回到未设置状态（供 CLI 使用，无需 pepper；文件不存在时不产生写盘副作用）。"""
        now_i = int(self._now())
        with self._lock:
            file_exists = True
            try:
                self.path.stat()
            except FileNotFoundError:
                self._state = _default_state()
                self._file_sig = None
                file_exists = False
            except OSError:
                file_exists = True
            if file_exists:
                prev_ver = 0
                try:
                    st = self._reload_if_changed_locked()
                    prev_ver = int(st.get("pin_version") or 0)
                except Exception:
                    prev_ver = 0
                new_st = _default_state()
                new_st["pin_version"] = prev_ver + 1
                new_st["updated_at"] = now_i
                self._save_locked(new_st)
        return self.status(check_pepper=False)


__all__ = [
    "PIN_RE",
    "MAX_FAILS_BEFORE_LOCK",
    "BASE_LOCK_SECONDS",
    "MAX_LOCK_SECONDS",
    "GRANT_TTL_SECONDS",
    "RecyclePinError",
    "PinGrant",
    "RecyclePinStore",
]
