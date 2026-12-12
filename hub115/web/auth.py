# -*- coding: utf-8 -*-
"""
管理面板单管理员认证（100% 纯标准库）：
  - 密码以 PBKDF2-HMAC-SHA256（20 万轮 + 随机盐）存于 data/web_auth.json（权限 0600）；
  - 会话令牌为 HMAC-SHA256 签名的无状态 Token（含过期时间与密码版本号，改密即全部失效）；
  - 登录失败按来源 IP 限流（连续 5 次失败锁定 60 秒）。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Optional

_PBKDF2_ROUNDS = 200_000
COOKIE_NAME = "hub115_session"


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(s: str) -> bytes:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + pad)


def hash_password(password: str, *, salt: Optional[bytes] = None, rounds: int = _PBKDF2_ROUNDS) -> str:
    salt_b = salt or secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt_b, rounds)
    return f"pbkdf2_sha256${rounds}${_b64e(salt_b)}${_b64e(dk)}"


def verify_password_hash(password: str, encoded: str) -> bool:
    try:
        algo, rounds_s, salt_s, hash_s = encoded.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), _b64d(salt_s), int(rounds_s))
        return hmac.compare_digest(dk, _b64d(hash_s))
    except Exception:
        return False


def random_password(length: int = 14) -> str:
    alphabet = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(max(8, length)))


class AuthStore:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self._kdf_sem = threading.BoundedSemaphore(2)
        self._data: dict = {}
        self._file_mtime_ns: int = 0
        self._fails: dict[str, tuple[int, float]] = {}

    # ------------------------------------------------------------ 持久化与热重载
    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        raw = json.dumps(self._data, ensure_ascii=False, indent=2).encode("utf-8")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, raw)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, self.path)
        try:
            self._file_mtime_ns = self.path.stat().st_mtime_ns
        except OSError:
            pass

    def _reload_if_changed_locked(self) -> None:
        """检测 CLI --reset-password 等外部进程改写 web_auth.json，立即热生效并作废旧会话。"""
        try:
            st = self.path.stat()
        except OSError:
            return
        if st.st_mtime_ns != self._file_mtime_ns:
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and loaded.get("secret"):
                    self._data = loaded
                    self._file_mtime_ns = st.st_mtime_ns
            except Exception:
                pass

    def load_or_init(self) -> Optional[str]:
        """加载认证文件；首次启动时生成随机初始密码并返回（仅此一次明文可见）。"""
        with self._lock:
            if self.path.is_file():
                try:
                    self._data = json.loads(self.path.read_text(encoding="utf-8"))
                    self._file_mtime_ns = self.path.stat().st_mtime_ns
                except Exception:
                    self._data = {}
            init_pwd: Optional[str] = None
            changed = False
            if not self._data.get("secret"):
                self._data["secret"] = secrets.token_hex(32)
                changed = True
            if not self._data.get("password_hash"):
                init_pwd = random_password()
                self._data["password_hash"] = hash_password(init_pwd)
                self._data["pwd_version"] = int(self._data.get("pwd_version") or 0) + 1
                changed = True
            if changed:
                self._save()
            return init_pwd

    def set_password(self, new_password: str) -> None:
        with self._lock:
            self._reload_if_changed_locked()
            self._data["password_hash"] = hash_password(new_password)
            self._data["pwd_version"] = int(self._data.get("pwd_version") or 0) + 1
            self._save()

    def reset_random(self) -> str:
        pwd = random_password()
        if not self._data:
            self.load_or_init()
        self.set_password(pwd)
        return pwd

    # ------------------------------------------------------------ 校验（原子预占 + 并发闸门防暴力破解）
    def check_throttle(self, ip: str) -> float:
        now = time.time()
        with self._lock:
            if len(self._fails) > 4096:
                self._fails = {k: v for k, v in self._fails.items() if v[1] > now}
            cnt, until = self._fails.get(ip, (0, 0.0))
            remain = until - now
            return remain if remain > 0 else 0.0

    def verify_login(self, ip: str, password: str) -> bool:
        now = time.time()
        with self._lock:
            self._reload_if_changed_locked()
            if len(self._fails) > 4096:
                self._fails = {k: v for k, v in self._fails.items() if v[1] > now}
            cnt, until = self._fails.get(ip, (0, 0.0))
            if until > now:
                return False
            # 在锁内先行原子预占一次失败计数，杜绝 N 并发绕过 5 次/分钟限制
            cnt += 1
            new_until = (now + 60.0) if cnt >= 5 else 0.0
            self._fails[ip] = (0 if new_until else cnt, new_until)
            pwd_hash = str(self._data.get("password_hash") or "")

        with self._kdf_sem:
            ok = verify_password_hash(password or "", pwd_hash)

        if ok:
            with self._lock:
                self._fails.pop(ip, None)
        return ok

    def verify_password(self, password: str) -> bool:
        with self._lock:
            self._reload_if_changed_locked()
            pwd_hash = str(self._data.get("password_hash") or "")
        with self._kdf_sem:
            return verify_password_hash(password or "", pwd_hash)

    def _sign(self, payload: str) -> str:
        key = str(self._data.get("secret") or "").encode("ascii")
        return _b64e(hmac.new(key, payload.encode("ascii"), hashlib.sha256).digest())

    def issue_token(self, hours: int) -> str:
        with self._lock:
            self._reload_if_changed_locked()
            body = _b64e(
                json.dumps(
                    {"v": int(self._data.get("pwd_version") or 1), "exp": int(time.time() + hours * 3600)},
                    separators=(",", ":"),
                ).encode("utf-8")
            )
            return f"{body}.{self._sign(body)}"

    def verify_token(self, token: str) -> bool:
        try:
            with self._lock:
                self._reload_if_changed_locked()
                body, sig = str(token or "").split(".", 1)
                if not hmac.compare_digest(sig, self._sign(body)):
                    return False
                data = json.loads(_b64d(body))
                if int(data.get("exp", 0)) < time.time():
                    return False
                return int(data.get("v", -1)) == int(self._data.get("pwd_version") or 1)
        except Exception:
            return False


__all__ = ["COOKIE_NAME", "AuthStore", "hash_password", "verify_password_hash", "random_password"]
