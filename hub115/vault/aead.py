# -*- coding: utf-8 -*-
"""
纯 Python 标准库 RFC 8439 ChaCha20-Poly1305 认证加密（AEAD，零第三方依赖）。

用途：对 115 Cookie 与信封密钥 DEK 进行认证加密（单次加密数据仅数 KB，纯 Python 耗时 < 0.5ms）。
"""

from __future__ import annotations

import hmac
import struct

NONCE_SIZE = 12
KEY_SIZE = 32
TAG_SIZE = 16

_MASK32 = 0xFFFFFFFF
_P1305 = (1 << 130) - 5
_CLAMP_R = 0x0FFFFFFC0FFFFFFC0FFFFFFC0FFFFFFF


class VaultDecryptError(ValueError):
    """密文被篡改、AAD 不匹配或密钥错误。"""


def _rotl32(v: int, c: int) -> int:
    return ((v << c) & _MASK32) | (v >> (32 - c))


def _chacha20_block(key: bytes, counter: int, nonce: bytes) -> bytes:
    if len(key) != KEY_SIZE:
        raise ValueError(f"ChaCha20 密钥必须为 {KEY_SIZE} 字节")
    if len(nonce) != NONCE_SIZE:
        raise ValueError(f"ChaCha20 Nonce 必须为 {NONCE_SIZE} 字节")
    k0, k1, k2, k3, k4, k5, k6, k7 = struct.unpack("<8I", key)
    n0, n1, n2 = struct.unpack("<3I", nonce)
    s0, s1, s2, s3 = 0x61707865, 0x3320646E, 0x79622D32, 0x6B206574
    s4, s5, s6, s7 = k0, k1, k2, k3
    s8, s9, s10, s11 = k4, k5, k6, k7
    s12, s13, s14, s15 = counter & _MASK32, n0, n1, n2

    x0, x1, x2, x3 = s0, s1, s2, s3
    x4, x5, x6, x7 = s4, s5, s6, s7
    x8, x9, x10, x11 = s8, s9, s10, s11
    x12, x13, x14, x15 = s12, s13, s14, s15

    for _ in range(10):
        # 列轮
        x0 = (x0 + x4) & _MASK32; x12 = _rotl32(x12 ^ x0, 16)
        x8 = (x8 + x12) & _MASK32; x4 = _rotl32(x4 ^ x8, 12)
        x0 = (x0 + x4) & _MASK32; x12 = _rotl32(x12 ^ x0, 8)
        x8 = (x8 + x12) & _MASK32; x4 = _rotl32(x4 ^ x8, 7)

        x1 = (x1 + x5) & _MASK32; x13 = _rotl32(x13 ^ x1, 16)
        x9 = (x9 + x13) & _MASK32; x5 = _rotl32(x5 ^ x9, 12)
        x1 = (x1 + x5) & _MASK32; x13 = _rotl32(x13 ^ x1, 8)
        x9 = (x9 + x13) & _MASK32; x5 = _rotl32(x5 ^ x9, 7)

        x2 = (x2 + x6) & _MASK32; x14 = _rotl32(x14 ^ x2, 16)
        x10 = (x10 + x14) & _MASK32; x6 = _rotl32(x6 ^ x10, 12)
        x2 = (x2 + x6) & _MASK32; x14 = _rotl32(x14 ^ x2, 8)
        x10 = (x10 + x14) & _MASK32; x6 = _rotl32(x6 ^ x10, 7)

        x3 = (x3 + x7) & _MASK32; x15 = _rotl32(x15 ^ x3, 16)
        x11 = (x11 + x15) & _MASK32; x7 = _rotl32(x7 ^ x11, 12)
        x3 = (x3 + x7) & _MASK32; x15 = _rotl32(x15 ^ x3, 8)
        x11 = (x11 + x15) & _MASK32; x7 = _rotl32(x7 ^ x11, 7)

        # 对角轮
        x0 = (x0 + x5) & _MASK32; x15 = _rotl32(x15 ^ x0, 16)
        x10 = (x10 + x15) & _MASK32; x5 = _rotl32(x5 ^ x10, 12)
        x0 = (x0 + x5) & _MASK32; x15 = _rotl32(x15 ^ x0, 8)
        x10 = (x10 + x15) & _MASK32; x5 = _rotl32(x5 ^ x10, 7)

        x1 = (x1 + x6) & _MASK32; x12 = _rotl32(x12 ^ x1, 16)
        x11 = (x11 + x12) & _MASK32; x6 = _rotl32(x6 ^ x11, 12)
        x1 = (x1 + x6) & _MASK32; x12 = _rotl32(x12 ^ x1, 8)
        x11 = (x11 + x12) & _MASK32; x6 = _rotl32(x6 ^ x11, 7)

        x2 = (x2 + x7) & _MASK32; x13 = _rotl32(x13 ^ x2, 16)
        x8 = (x8 + x13) & _MASK32; x7 = _rotl32(x7 ^ x8, 12)
        x2 = (x2 + x7) & _MASK32; x13 = _rotl32(x13 ^ x2, 8)
        x8 = (x8 + x13) & _MASK32; x7 = _rotl32(x7 ^ x8, 7)

        x3 = (x3 + x4) & _MASK32; x14 = _rotl32(x14 ^ x3, 16)
        x9 = (x9 + x14) & _MASK32; x4 = _rotl32(x4 ^ x9, 12)
        x3 = (x3 + x4) & _MASK32; x14 = _rotl32(x14 ^ x3, 8)
        x9 = (x9 + x14) & _MASK32; x4 = _rotl32(x4 ^ x9, 7)

    return struct.pack(
        "<16I",
        (x0 + s0) & _MASK32, (x1 + s1) & _MASK32, (x2 + s2) & _MASK32, (x3 + s3) & _MASK32,
        (x4 + s4) & _MASK32, (x5 + s5) & _MASK32, (x6 + s6) & _MASK32, (x7 + s7) & _MASK32,
        (x8 + s8) & _MASK32, (x9 + s9) & _MASK32, (x10 + s10) & _MASK32, (x11 + s11) & _MASK32,
        (x12 + s12) & _MASK32, (x13 + s13) & _MASK32, (x14 + s14) & _MASK32, (x15 + s15) & _MASK32,
    )


def _chacha20_xor(key: bytes, counter: int, nonce: bytes, data: bytes) -> bytes:
    if not data:
        return b""
    out = bytearray(len(data))
    blk_idx = counter
    for pos in range(0, len(data), 64):
        ks = _chacha20_block(key, blk_idx, nonce)
        chunk = data[pos : pos + 64]
        n = len(chunk)
        v = int.from_bytes(chunk, "big") ^ int.from_bytes(ks[:n], "big")
        out[pos : pos + n] = v.to_bytes(n, "big")
        blk_idx = (blk_idx + 1) & _MASK32
    return bytes(out)


def _poly1305_mac(otk: bytes, msg: bytes) -> bytes:
    r = int.from_bytes(otk[:16], "little") & _CLAMP_R
    s = int.from_bytes(otk[16:32], "little")
    acc = 0
    for pos in range(0, len(msg), 16):
        blk = msg[pos : pos + 16]
        n = int.from_bytes(blk + b"\x01", "little")
        acc = ((acc + n) * r) % _P1305
    acc = (acc + s) & ((1 << 128) - 1)
    return acc.to_bytes(16, "little")


def _pad16(data: bytes) -> bytes:
    rem = len(data) & 15
    return b"\x00" * (16 - rem) if rem else b""


def aead_encrypt(key: bytes, nonce: bytes, plaintext: bytes, aad: bytes = b"") -> bytes:
    """ChaCha20-Poly1305 加密，返回 ciphertext || tag(16B)。"""
    otk = _chacha20_block(key, 0, nonce)[:32]
    ct = _chacha20_xor(key, 1, nonce, plaintext)
    mac_data = aad + _pad16(aad) + ct + _pad16(ct) + struct.pack("<QQ", len(aad), len(ct))
    tag = _poly1305_mac(otk, mac_data)
    return ct + tag


def aead_decrypt(key: bytes, nonce: bytes, ciphertext_with_tag: bytes, aad: bytes = b"") -> bytes:
    """ChaCha20-Poly1305 解密并常量时间校验 Tag；失败抛 VaultDecryptError。"""
    if len(ciphertext_with_tag) < TAG_SIZE:
        raise VaultDecryptError("密文长度不足")
    ct = ciphertext_with_tag[:-TAG_SIZE]
    tag = ciphertext_with_tag[-TAG_SIZE:]
    otk = _chacha20_block(key, 0, nonce)[:32]
    mac_data = aad + _pad16(aad) + ct + _pad16(ct) + struct.pack("<QQ", len(aad), len(ct))
    expected = _poly1305_mac(otk, mac_data)
    if not hmac.compare_digest(expected, tag):
        raise VaultDecryptError("密文认证校验失败（密钥错误或数据已损坏）")
    return _chacha20_xor(key, 1, nonce, ct)


__all__ = [
    "NONCE_SIZE",
    "KEY_SIZE",
    "TAG_SIZE",
    "VaultDecryptError",
    "aead_encrypt",
    "aead_decrypt",
]
