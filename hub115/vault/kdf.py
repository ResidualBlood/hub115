# -*- coding: utf-8 -*-
"""
纯 Python 标准库密钥派生与查找哈希工具（HKDF-SHA256 / scrypt / HMAC-SHA256）。
"""

from __future__ import annotations

import hashlib
import hmac

SCRYPT_N = 32768
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_MAXMEM = 64 * 1024 * 1024


def hkdf_sha256(ikm: bytes, *, salt: bytes = b"", info: bytes = b"", length: int = 32) -> bytes:
    """RFC 5869 HKDF-SHA256。"""
    if not salt:
        salt = b"\x00" * 32
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    out = bytearray()
    t = b""
    counter = 1
    while len(out) < length:
        t = hmac.new(prk, t + info + bytes((counter,)), hashlib.sha256).digest()
        out.extend(t)
        counter += 1
    return bytes(out[:length])


def derive_password_key(
    password: str,
    salt: bytes,
    *,
    n: int = SCRYPT_N,
    r: int = SCRYPT_R,
    p: int = SCRYPT_P,
) -> bytes:
    """使用标准库 hashlib.scrypt 从用户 Emby 密码派生 32 字节封装密钥。"""
    return hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=int(n),
        r=int(r),
        p=int(p),
        maxmem=SCRYPT_MAXMEM,
        dklen=32,
    )


def derive_token_key(token: str, salt: bytes) -> bytes:
    """使用 HKDF-SHA256 从高熵 Emby AccessToken 派生 32 字节设备封装密钥。"""
    return hkdf_sha256(token.encode("utf-8"), salt=salt, info=b"hub115-vault-token-wrap-v1", length=32)


def hmac_lookup(pepper: bytes, value: str) -> str:
    """用服务器私有 pepper 对令牌 / 邀请码 / UID 生成单向查找哈希（64 位小写 hex）。"""
    return hmac.new(pepper, str(value or "").encode("utf-8"), hashlib.sha256).hexdigest()


__all__ = [
    "SCRYPT_N",
    "SCRYPT_R",
    "SCRYPT_P",
    "hkdf_sha256",
    "derive_password_key",
    "derive_token_key",
    "hmac_lookup",
]
