# -*- coding: utf-8 -*-
"""
hub115 Cookie 加密保险箱（Vault）：
  - 服务器主密钥文件 secrets/vault.key（64B 随机熵，权限 0600，独立于 SQLite 存放），
    经 HKDF 拆分为 KEK（32B 密钥加密密钥）与 Pepper（32B 单向查找盐）；
  - 服务端密封（管理员 pool / relay 小号）：随机 DEK 加密 Cookie，DEK 由 KEK 封装；
  - 用户密封（用户自备 own 小号）：随机 DEK 加密 Cookie，DEK 经双重封装：
      1) password wrap：内层用 scrypt(Emby 密码) 加密 DEK，外层再用 KEK 加密；
      2) token wrap（每设备一份）：内层用 HKDF(Emby AccessToken) 加密 DEK，外层再用 KEK 加密；
      => 仅凭 SQLite + vault.key 无法解开用户 Cookie，必须叠加用户密码或该设备的 Emby Token。
  - 进程内存仅对已解封 DEK 做短时 LRU 缓存（绝不落盘），用户解绑立即密码学销毁（shred）。
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional

from .aead import KEY_SIZE, NONCE_SIZE, VaultDecryptError, aead_decrypt, aead_encrypt
from .kdf import SCRYPT_N, SCRYPT_P, SCRYPT_R, derive_password_key, derive_token_key, hkdf_sha256, hmac_lookup

ALG_NAME = "chacha20poly1305"


def _b64e(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


def _b64d(s: str) -> bytes:
    return base64.b64decode(s.encode("ascii"))


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _wrap_bytes(key: bytes, payload: bytes, aad: bytes) -> bytes:
    nonce = secrets.token_bytes(NONCE_SIZE)
    return nonce + aead_encrypt(key, nonce, payload, aad)


def _unwrap_bytes(key: bytes, blob: bytes, aad: bytes) -> bytes:
    if len(blob) < NONCE_SIZE + 16:
        raise VaultDecryptError("封装密文截断")
    return aead_decrypt(key, blob[:NONCE_SIZE], blob[NONCE_SIZE:], aad)


@contextmanager
def _vault_tx(conn: sqlite3.Connection) -> Iterator[None]:
    """若调用方已开启外层事务，自动降级为 SAVEPOINT，避免嵌套 BEGIN IMMEDIATE 报错；否则独立起写事务。"""
    if conn.in_transaction:
        sp = f"sp_vault_{secrets.token_hex(6)}"
        conn.execute(f"SAVEPOINT {sp}")
        try:
            yield
        except BaseException:
            conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
            conn.execute(f"RELEASE SAVEPOINT {sp}")
            raise
        else:
            conn.execute(f"RELEASE SAVEPOINT {sp}")
    else:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")


class VaultLockedError(RuntimeError):
    """用户自备账号的 DEK 当前未解锁且请求未提供匹配封装，需用户在客户端重新登录或访问 /hub/ 解锁。"""


class Vault:
    def __init__(self, key_path: Path, *, dek_cache_ttl: float = 21600.0, dek_cache_max: int = 2048):
        self.key_path = Path(key_path)
        self.dek_cache_ttl = max(60.0, float(dek_cache_ttl))
        self.dek_cache_max = max(64, int(dek_cache_max))
        self._lock = threading.Lock()
        self._master: Optional[bytes] = None
        self._kek: Optional[bytes] = None
        self._pepper: Optional[bytes] = None
        self._kek_version = 1
        # secret_id -> (dek_bytes, expires_monotonic)
        self._dek_cache: OrderedDict[str, tuple[bytes, float]] = OrderedDict()

    # ---------------------------------------------------------------- 主密钥管理
    def _ensure_keys(self) -> tuple[bytes, bytes]:
        with self._lock:
            if self._kek is not None and self._pepper is not None:
                return self._kek, self._pepper
            if self.key_path.is_file():
                raw_txt = self.key_path.read_text(encoding="utf-8").strip()
                try:
                    obj = json.loads(raw_txt)
                    master = base64.b64decode(obj["master_b64"])
                    self._kek_version = int(obj.get("version") or 1)
                except Exception:
                    master = base64.b64decode(raw_txt)
                    self._kek_version = 1
                if len(master) < 32:
                    raise RuntimeError(f"vault.key 长度异常: {self.key_path}")
            else:
                master = secrets.token_bytes(64)
                self._kek_version = 1
                self.key_path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    os.chmod(self.key_path.parent, 0o700)
                except OSError:
                    pass
                tmp = self.key_path.with_name(f".{self.key_path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
                payload = json.dumps(
                    {"version": 1, "master_b64": base64.b64encode(master).decode("ascii"), "created_at": _utc_now()},
                    indent=2,
                )
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
                fd = os.open(str(tmp), flags, 0o600)
                try:
                    os.write(fd, (payload + "\n").encode("utf-8"))
                    os.fsync(fd)
                finally:
                    os.close(fd)
                # 尝试用硬链接原子抢占，避免多进程首次并发启动互相覆盖主密钥
                try:
                    os.link(str(tmp), str(self.key_path))
                    tmp.unlink(missing_ok=True)
                except FileExistsError:
                    tmp.unlink(missing_ok=True)
                    raw_txt = self.key_path.read_text(encoding="utf-8").strip()
                    obj = json.loads(raw_txt)
                    master = base64.b64decode(obj["master_b64"])
                    self._kek_version = int(obj.get("version") or 1)
                except (OSError, AttributeError):
                    os.replace(tmp, self.key_path)
            self._master = master
            self._kek = hkdf_sha256(master, info=b"hub115-vault-kek-v1", length=KEY_SIZE)
            self._pepper = hkdf_sha256(master, info=b"hub115-vault-pepper-v1", length=32)
            return self._kek, self._pepper

    def assert_key_consistent(self, conn: sqlite3.Connection) -> None:
        """若 vault.key 尚未创建但数据库已有密文记录，拒绝静默覆盖生成新密钥，避免存量密文永久报废。"""
        if not self.key_path.is_file():
            try:
                cnt = conn.execute("SELECT COUNT(*) FROM vault_secrets").fetchone()[0]
            except sqlite3.Error:
                cnt = 0
            if int(cnt or 0) > 0:
                raise RuntimeError(
                    f"严重安全拦截：数据库已有 {cnt} 条加密凭据，但主密钥文件不存在 ({self.key_path})。"
                    "已拒绝自动生成新密钥，请先恢复原 secrets/vault.key 后再启动。"
                )

    @property
    def internal_token(self) -> str:
        """由主密钥派生的跨进程内部接口共享令牌（Web <-> Proxy 内部协同鉴权）。"""
        return self.derive_subkey(b"hub115-internal-api-v1", length=32).hex()

    def derive_subkey(self, info: bytes, *, length: int = 32) -> bytes:
        """从服务器主密钥安全派生独立子密钥（用于本机快照加密等场景，避免与 KEK/Pepper 混用）。"""
        self._ensure_keys()
        assert self._master is not None
        return hkdf_sha256(self._master, info=info, length=int(length))

    @property
    def pepper(self) -> bytes:
        _, p = self._ensure_keys()
        return p

    def hash_lookup(self, value: str) -> str:
        return hmac_lookup(self.pepper, value)

    # ---------------------------------------------------------------- 内存 DEK LRU
    def _cache_dek(self, secret_id: str, dek: bytes) -> None:
        exp = time.monotonic() + self.dek_cache_ttl
        with self._lock:
            self._dek_cache[secret_id] = (dek, exp)
            self._dek_cache.move_to_end(secret_id)
            while len(self._dek_cache) > self.dek_cache_max:
                self._dek_cache.popitem(last=False)

    def _get_cached_dek(self, secret_id: str) -> Optional[bytes]:
        now = time.monotonic()
        with self._lock:
            item = self._dek_cache.get(secret_id)
            if item is None:
                return None
            dek, exp = item
            if exp <= now:
                self._dek_cache.pop(secret_id, None)
                return None
            self._dek_cache.move_to_end(secret_id)
            return dek

    def evict_dek(self, secret_id: str) -> None:
        with self._lock:
            self._dek_cache.pop(secret_id, None)

    def clear_dek_cache(self) -> None:
        with self._lock:
            self._dek_cache.clear()

    def is_unlocked(self, secret_id: str) -> bool:
        return self._get_cached_dek(secret_id) is not None

    # ---------------------------------------------------------------- 密封（写入）
    def seal_server(
        self,
        conn: sqlite3.Connection,
        plaintext: str,
        *,
        aad: str,
        secret_id: Optional[str] = None,
    ) -> str:
        """服务端密封（用于管理员 pool / relay 小号）：KEK 包裹随机 DEK。"""
        self.assert_key_consistent(conn)
        kek, _ = self._ensure_keys()
        sid = secret_id or secrets.token_hex(16)
        dek = secrets.token_bytes(KEY_SIZE)
        nonce = secrets.token_bytes(NONCE_SIZE)
        aad_b = aad.encode("utf-8")
        ct = aead_encrypt(dek, nonce, plaintext.encode("utf-8"), aad_b)
        wrapped = _wrap_bytes(kek, dek, f"server:{sid}".encode("utf-8"))
        now = _utc_now()
        with _vault_tx(conn):
            conn.execute("DELETE FROM vault_wraps WHERE secret_id = ?", (sid,))
            conn.execute(
                "INSERT INTO vault_secrets(id, alg, nonce, ciphertext, aad, kek_version, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET alg=excluded.alg, nonce=excluded.nonce, "
                "ciphertext=excluded.ciphertext, aad=excluded.aad, kek_version=excluded.kek_version, created_at=excluded.created_at",
                (sid, ALG_NAME, _b64e(nonce), _b64e(ct), aad, self._kek_version, now),
            )
            conn.execute(
                "INSERT INTO vault_wraps(secret_id, kind, lookup_hash, salt, kdf_params, wrapped_dek, created_at, last_used_at) "
                "VALUES (?, 'server', '', '', '{}', ?, ?, ?)",
                (sid, _b64e(wrapped), now, now),
            )
        self._cache_dek(sid, dek)
        return sid

    def seal_user(
        self,
        conn: sqlite3.Connection,
        plaintext: str,
        *,
        aad: str,
        password: str,
        token: str = "",
        secret_id: Optional[str] = None,
    ) -> str:
        """用户密封（用于用户自备 own 小号）：同时用 KEK + Emby 密码封装（及可选当前设备 Token 封装）。"""
        if not password:
            raise ValueError("用户密封必须提供 Emby 密码")
        self.assert_key_consistent(conn)
        kek, pepper = self._ensure_keys()
        sid = secret_id or secrets.token_hex(16)
        dek = secrets.token_bytes(KEY_SIZE)
        nonce = secrets.token_bytes(NONCE_SIZE)
        aad_b = aad.encode("utf-8")
        ct = aead_encrypt(dek, nonce, plaintext.encode("utf-8"), aad_b)

        pw_salt = secrets.token_bytes(16)
        pw_key = derive_password_key(password, pw_salt)
        pw_inner = _wrap_bytes(pw_key, dek, f"pw-inner:{sid}".encode("utf-8"))
        pw_outer = _wrap_bytes(kek, pw_inner, f"pw-outer:{sid}".encode("utf-8"))
        pw_params = json.dumps({"kdf": "scrypt", "n": SCRYPT_N, "r": SCRYPT_R, "p": SCRYPT_P})

        tok_row = None
        if token:
            t_salt = secrets.token_bytes(16)
            t_key = derive_token_key(token, t_salt)
            t_inner = _wrap_bytes(t_key, dek, f"tok-inner:{sid}".encode("utf-8"))
            t_outer = _wrap_bytes(kek, t_inner, f"tok-outer:{sid}".encode("utf-8"))
            tok_row = (hmac_lookup(pepper, token), _b64e(t_salt), _b64e(t_outer))

        now = _utc_now()
        with _vault_tx(conn):
            conn.execute("DELETE FROM vault_wraps WHERE secret_id = ?", (sid,))
            conn.execute(
                "INSERT INTO vault_secrets(id, alg, nonce, ciphertext, aad, kek_version, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET alg=excluded.alg, nonce=excluded.nonce, "
                "ciphertext=excluded.ciphertext, aad=excluded.aad, kek_version=excluded.kek_version, created_at=excluded.created_at",
                (sid, ALG_NAME, _b64e(nonce), _b64e(ct), aad, self._kek_version, now),
            )
            conn.execute(
                "INSERT INTO vault_wraps(secret_id, kind, lookup_hash, salt, kdf_params, wrapped_dek, created_at, last_used_at) "
                "VALUES (?, 'password', '', ?, ?, ?, ?, ?)",
                (sid, _b64e(pw_salt), pw_params, _b64e(pw_outer), now, now),
            )
            if tok_row is not None:
                conn.execute(
                    "INSERT INTO vault_wraps(secret_id, kind, lookup_hash, salt, kdf_params, wrapped_dek, created_at, last_used_at) "
                    "VALUES (?, 'token', ?, ?, '{\"kdf\":\"hkdf-sha256\"}', ?, ?, ?)",
                    (sid, tok_row[0], tok_row[1], tok_row[2], now, now),
                )
        self._cache_dek(sid, dek)
        return sid

    def export_user_wrap(self, conn: sqlite3.Connection, secret_id: str) -> dict[str, Any]:
        """导出用户自备账号密文（仅剥除本机外层 KEK，内层仍由用户 Emby 密码保护，绝不接触明文 Cookie）。"""
        kek, _ = self._ensure_keys()
        srow = conn.execute(
            "SELECT id, alg, nonce, ciphertext, aad FROM vault_secrets WHERE id = ?",
            (secret_id,),
        ).fetchone()
        if srow is None:
            raise VaultDecryptError(f"未找到用户自备账号密钥记录: {secret_id}")
        wrow = conn.execute(
            "SELECT salt, kdf_params, wrapped_dek FROM vault_wraps WHERE secret_id = ? AND kind = 'password' LIMIT 1",
            (secret_id,),
        ).fetchone()
        if wrow is None:
            raise VaultDecryptError(f"用户自备账号缺少密码封装: {secret_id}")
        pw_inner = _unwrap_bytes(kek, _b64d(str(wrow["wrapped_dek"])), f"pw-outer:{secret_id}".encode("utf-8"))
        return {
            "secret_id": str(srow["id"]),
            "alg": str(srow["alg"] or ALG_NAME),
            "nonce": str(srow["nonce"]),
            "ciphertext": str(srow["ciphertext"]),
            "aad": str(srow["aad"]),
            "salt": str(wrow["salt"]),
            "kdf_params": str(wrow["kdf_params"] or "{}"),
            "pw_inner_b64": _b64e(pw_inner),
        }

    def import_user_wrap(self, conn: sqlite3.Connection, bundle: Mapping[str, Any]) -> str:
        """在新机重新用本机 KEK 封装用户自备账号的密码封装层（保留原 secret_id 与 AAD，用户重登一次即可恢复）。"""
        self.assert_key_consistent(conn)
        kek, _ = self._ensure_keys()
        sid = str(bundle.get("secret_id") or "").strip()
        if not sid:
            raise ValueError("用户密钥包缺少 secret_id")
        alg = str(bundle.get("alg") or ALG_NAME).strip() or ALG_NAME
        nonce = str(bundle.get("nonce") or "").strip()
        ct = str(bundle.get("ciphertext") or "").strip()
        aad = str(bundle.get("aad") or "")
        salt = str(bundle.get("salt") or "").strip()
        kdf_params = str(bundle.get("kdf_params") or "{}")
        pw_inner = _b64d(str(bundle.get("pw_inner_b64") or ""))
        if not nonce or not ct or not salt or len(pw_inner) < NONCE_SIZE + 16:
            raise ValueError(f"用户密钥包字段不完整: {sid}")
        pw_outer = _wrap_bytes(kek, pw_inner, f"pw-outer:{sid}".encode("utf-8"))
        now = _utc_now()
        with _vault_tx(conn):
            conn.execute("DELETE FROM vault_wraps WHERE secret_id = ?", (sid,))
            conn.execute(
                "INSERT INTO vault_secrets(id, alg, nonce, ciphertext, aad, kek_version, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET alg=excluded.alg, nonce=excluded.nonce, "
                "ciphertext=excluded.ciphertext, aad=excluded.aad, kek_version=excluded.kek_version, created_at=excluded.created_at",
                (sid, alg, nonce, ct, aad, self._kek_version, now),
            )
            conn.execute(
                "INSERT INTO vault_wraps(secret_id, kind, lookup_hash, salt, kdf_params, wrapped_dek, created_at, last_used_at) "
                "VALUES (?, 'password', '', ?, ?, ?, ?, ?)",
                (sid, salt, kdf_params, _b64e(pw_outer), now, now),
            )
        self.evict_dek(sid)
        return sid

    # ---------------------------------------------------------------- 解封（读取）
    def _decrypt_secret(
        self,
        conn: sqlite3.Connection,
        secret_id: str,
        dek: bytes,
        *,
        expected_aad: str = "",
    ) -> str:
        row = conn.execute(
            "SELECT nonce, ciphertext, aad FROM vault_secrets WHERE id = ?",
            (secret_id,),
        ).fetchone()
        if row is None:
            raise VaultDecryptError(f"未找到密钥记录: {secret_id}")
        stored_aad = str(row["aad"])
        if expected_aad and stored_aad != expected_aad:
            raise VaultDecryptError(f"密钥 AAD 归属校验不匹配: {secret_id}")
        pt = aead_decrypt(dek, _b64d(row["nonce"]), _b64d(row["ciphertext"]), stored_aad.encode("utf-8"))
        return pt.decode("utf-8")

    def unseal_server(self, conn: sqlite3.Connection, secret_id: str, *, expected_aad: str = "") -> str:
        """解封服务端密封的池号/中转号 Cookie（若进程内旧 DEK 解密失败自动清缓存并用 KEK 重解一次）。"""
        dek = self._get_cached_dek(secret_id)
        if dek is not None:
            try:
                return self._decrypt_secret(conn, secret_id, dek, expected_aad=expected_aad)
            except VaultDecryptError:
                self.evict_dek(secret_id)
        kek, _ = self._ensure_keys()
        row = conn.execute(
            "SELECT wrapped_dek FROM vault_wraps WHERE secret_id = ? AND kind = 'server' LIMIT 1",
            (secret_id,),
        ).fetchone()
        if row is None:
            raise VaultDecryptError("该凭据非服务端密封，无法无凭据解封")
        dek = _unwrap_bytes(kek, _b64d(row["wrapped_dek"]), f"server:{secret_id}".encode("utf-8"))
        self._cache_dek(secret_id, dek)
        return self._decrypt_secret(conn, secret_id, dek, expected_aad=expected_aad)

    def _unlock_dek_by_password(self, conn: sqlite3.Connection, secret_id: str, password: str) -> bytes:
        kek, _ = self._ensure_keys()
        row = conn.execute(
            "SELECT salt, kdf_params, wrapped_dek FROM vault_wraps WHERE secret_id = ? AND kind = 'password' LIMIT 1",
            (secret_id,),
        ).fetchone()
        if row is None:
            raise VaultDecryptError("该凭据缺少密码封装")
        params = json.loads(row["kdf_params"] or "{}")
        inner = _unwrap_bytes(kek, _b64d(row["wrapped_dek"]), f"pw-outer:{secret_id}".encode("utf-8"))
        pw_key = derive_password_key(
            password,
            _b64d(row["salt"]),
            n=int(params.get("n") or SCRYPT_N),
            r=int(params.get("r") or SCRYPT_R),
            p=int(params.get("p") or SCRYPT_P),
        )
        dek = _unwrap_bytes(pw_key, inner, f"pw-inner:{secret_id}".encode("utf-8"))
        self._cache_dek(secret_id, dek)
        return dek

    def _unlock_dek_by_token(self, conn: sqlite3.Connection, secret_id: str, token: str) -> Optional[bytes]:
        if not token:
            return None
        kek, pepper = self._ensure_keys()
        lh = hmac_lookup(pepper, token)
        row = conn.execute(
            "SELECT id, salt, wrapped_dek FROM vault_wraps WHERE secret_id = ? AND kind = 'token' AND lookup_hash = ? LIMIT 1",
            (secret_id, lh),
        ).fetchone()
        if row is None:
            return None
        inner = _unwrap_bytes(kek, _b64d(row["wrapped_dek"]), f"tok-outer:{secret_id}".encode("utf-8"))
        t_key = derive_token_key(token, _b64d(row["salt"]))
        dek = _unwrap_bytes(t_key, inner, f"tok-inner:{secret_id}".encode("utf-8"))
        self._cache_dek(secret_id, dek)
        try:
            conn.execute("UPDATE vault_wraps SET last_used_at = ? WHERE id = ?", (_utc_now(), int(row["id"])))
        except sqlite3.Error:
            pass
        return dek

    def add_token_wrap_from_dek(self, conn: sqlite3.Connection, secret_id: str, dek: bytes, token: str) -> None:
        if not token:
            return
        kek, pepper = self._ensure_keys()
        lh = hmac_lookup(pepper, token)
        t_salt = secrets.token_bytes(16)
        t_key = derive_token_key(token, t_salt)
        t_inner = _wrap_bytes(t_key, dek, f"tok-inner:{secret_id}".encode("utf-8"))
        t_outer = _wrap_bytes(kek, t_inner, f"tok-outer:{secret_id}".encode("utf-8"))
        now = _utc_now()
        with _vault_tx(conn):
            conn.execute("DELETE FROM vault_wraps WHERE secret_id = ? AND kind = 'token' AND lookup_hash = ?", (secret_id, lh))
            conn.execute(
                "INSERT INTO vault_wraps(secret_id, kind, lookup_hash, salt, kdf_params, wrapped_dek, created_at, last_used_at) "
                "VALUES (?, 'token', ?, ?, '{\"kdf\":\"hkdf-sha256\"}', ?, ?, ?)",
                (secret_id, lh, _b64e(t_salt), _b64e(t_outer), now, now),
            )
            # 最多保留最近 16 台设备令牌封装，清理最旧的
            conn.execute(
                "DELETE FROM vault_wraps WHERE id IN ("
                "  SELECT id FROM vault_wraps WHERE secret_id = ? AND kind = 'token' "
                "  ORDER BY last_used_at DESC LIMIT -1 OFFSET 16"
                ")",
                (secret_id,),
            )

    def rewrap_password_from_dek(self, conn: sqlite3.Connection, secret_id: str, new_password: str, dek: bytes) -> None:
        """用户修改 Emby 密码后，用已解锁 DEK 在单事务内以新密码重封 password 行，避免旧密码封装永久锁死。"""
        if not new_password:
            return
        kek, _ = self._ensure_keys()
        pw_salt = secrets.token_bytes(16)
        pw_key = derive_password_key(new_password, pw_salt)
        pw_inner = _wrap_bytes(pw_key, dek, f"pw-inner:{secret_id}".encode("utf-8"))
        pw_outer = _wrap_bytes(kek, pw_inner, f"pw-outer:{secret_id}".encode("utf-8"))
        pw_params = json.dumps({"kdf": "scrypt", "n": SCRYPT_N, "r": SCRYPT_R, "p": SCRYPT_P})
        now = _utc_now()
        with _vault_tx(conn):
            conn.execute("DELETE FROM vault_wraps WHERE secret_id = ? AND kind = 'password'", (secret_id,))
            conn.execute(
                "INSERT INTO vault_wraps(secret_id, kind, lookup_hash, salt, kdf_params, wrapped_dek, created_at, last_used_at) "
                "VALUES (?, 'password', '', ?, ?, ?, ?, ?)",
                (secret_id, _b64e(pw_salt), pw_params, _b64e(pw_outer), now, now),
            )

    def add_token_wrap_with_password(self, conn: sqlite3.Connection, secret_id: str, password: str, token: str) -> bool:
        """在代理拦截 Emby 登录时调用：用密码解开 DEK 并签发设备封装；若用户改过 Emby 密码且内存已有活跃 DEK，同步刷新密码封装。"""
        try:
            dek = self._unlock_dek_by_password(conn, secret_id, password)
        except VaultDecryptError:
            dek_cached = self._get_cached_dek(secret_id)
            if dek_cached is None:
                return False
            try:
                self.rewrap_password_from_dek(conn, secret_id, password, dek_cached)
                dek = dek_cached
            except Exception:
                return False
        self.add_token_wrap_from_dek(conn, secret_id, dek, token)
        return True

    def unseal_user(
        self,
        conn: sqlite3.Connection,
        secret_id: str,
        *,
        token: str = "",
        password: str = "",
        auto_wrap_token: bool = True,
        expected_aad: str = "",
    ) -> str:
        """解封用户密封 Cookie：优先当前设备 token 封装 -> 内存已解锁 DEK -> 密码封装；无可用凭据抛 VaultLockedError。"""
        dek = self._unlock_dek_by_token(conn, secret_id, token) if token else None
        if dek is None:
            dek = self._get_cached_dek(secret_id)
            if dek is not None and token and auto_wrap_token:
                try:
                    self.add_token_wrap_from_dek(conn, secret_id, dek, token)
                except Exception:
                    pass
        if dek is None and password:
            dek = self._unlock_dek_by_password(conn, secret_id, password)
            if token and auto_wrap_token:
                try:
                    self.add_token_wrap_from_dek(conn, secret_id, dek, token)
                except Exception:
                    pass
        if dek is None:
            raise VaultLockedError("自有 115 凭据当前处于加密锁定状态，请重新登录客户端或访问 /hub/ 解锁")
        return self._decrypt_secret(conn, secret_id, dek, expected_aad=expected_aad)

    def shred(self, conn: sqlite3.Connection, secret_id: str) -> None:
        """密码学销毁：删除密文与全部密钥封装并清除内存 DEK，不可恢复。"""
        self.evict_dek(secret_id)
        if not secret_id:
            return
        with _vault_tx(conn):
            conn.execute("DELETE FROM vault_wraps WHERE secret_id = ?", (secret_id,))
            conn.execute("DELETE FROM vault_secrets WHERE id = ?", (secret_id,))


__all__ = ["ALG_NAME", "Vault", "VaultDecryptError", "VaultLockedError"]
