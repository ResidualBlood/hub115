# -*- coding: utf-8 -*-
"""
115 网盘加密算法（100% 纯 Python 标准库实现，零第三方加密库依赖）：
  - M115 RSA+XOR：用于 Cookie 端下载直链接口（/app/chrome/downurl、/files/download）；
  - AES-128-CBC + LZ4 解压 + ECDH Token：用于 Cookie 端 4.0 秒传初始化接口（uplb.115.com/4.0/initupload.php）。
"""

from __future__ import annotations

import hashlib
import time
import urllib.parse
import zlib
from base64 import b64decode, b64encode
from typing import Final

_G_KTS: Final[bytes] = bytes((
    0xF0, 0xE5, 0x69, 0xAE, 0xBF, 0xDC, 0xBF, 0x8A, 0x1A, 0x45, 0xE8, 0xBE, 0x7D, 0xA6, 0x73, 0xB8,
    0xDE, 0x8F, 0xE7, 0xC4, 0x45, 0xDA, 0x86, 0xC4, 0x9B, 0x64, 0x8B, 0x14, 0x6A, 0xB4, 0xF1, 0xAA,
    0x38, 0x01, 0x35, 0x9E, 0x26, 0x69, 0x2C, 0x86, 0x00, 0x6B, 0x4F, 0xA5, 0x36, 0x34, 0x62, 0xA6,
    0x2A, 0x96, 0x68, 0x18, 0xF2, 0x4A, 0xFD, 0xBD, 0x6B, 0x97, 0x8F, 0x4D, 0x8F, 0x89, 0x13, 0xB7,
    0x6C, 0x8E, 0x93, 0xED, 0x0E, 0x0D, 0x48, 0x3E, 0xD7, 0x2F, 0x88, 0xD8, 0xFE, 0xFE, 0x7E, 0x86,
    0x50, 0x95, 0x4F, 0xD1, 0xEB, 0x83, 0x26, 0x34, 0xDB, 0x66, 0x7B, 0x9C, 0x7E, 0x9D, 0x7A, 0x81,
    0x32, 0xEA, 0xB6, 0x33, 0xDE, 0x3A, 0xA9, 0x59, 0x34, 0x66, 0x3B, 0xAA, 0xBA, 0x81, 0x60, 0x48,
    0xB9, 0xD5, 0x81, 0x9C, 0xF8, 0x6C, 0x84, 0x77, 0xFF, 0x54, 0x78, 0x26, 0x5F, 0xBE, 0xE8, 0x1E,
    0x36, 0x9F, 0x34, 0x80, 0x5C, 0x45, 0x2C, 0x9B, 0x76, 0xD5, 0x1B, 0x8F, 0xCC, 0xC3, 0xB8, 0xF5,
))

_G_KEY_L: Final[bytes] = b"x\x06\xadL3\x86]\x18L\x01?F"
RSA_RAND_KEY: Final[bytes] = b"\x00" * 16
RSA_KEY: Final[bytes] = b"\x8d\xa5\xa5\x8d"

RSA_N: Final[int] = int(
    "8686980c0f5a24c4b9d43020cd2c22703ff3f450756529058b1cf88f09b86021"
    "36477198a6e2683149659bd122c33592fdb5ad47944ad1ea4d36c6b172aad633"
    "8c3bb6ac6227502d010993ac967d1aef00f0c8e038de2e4d3bc2ec368af2e9f1"
    "0a6f1eda4f7262f136420c07c331b871bf139f74f3010e3c4fe57df3afb71683",
    16,
)
RSA_E: Final[int] = 0x10001
RSA_BLOCK_SIZE: Final[int] = 128


def _bytes_xor(v1: bytes | memoryview, v2: bytes | memoryview) -> bytes:
    n = len(v1)
    if n == 0:
        return b""
    a = int.from_bytes(v1, "big")
    b = int.from_bytes(v2[:n], "big")
    return (a ^ b).to_bytes(n, "big")


def xor_transform(src: bytes | bytearray | memoryview, key: bytes | bytearray | memoryview) -> bytearray:
    """115 自定义分段异或（与服务端完全对齐：前 len(src) % 4 字节先按 key 前缀异或，随后按 len(key) 步进）。"""
    src_mv = memoryview(src)
    src_v = src_mv.cast("B") if src_mv.c_contiguous else memoryview(bytes(src_mv)).cast("B")
    key_mv = memoryview(key)
    key_v = key_mv.cast("B") if key_mv.c_contiguous else memoryview(bytes(key_mv)).cast("B")
    n = len(src_v)
    klen = len(key_v)
    out = bytearray()
    rem = n & 0b11
    if rem:
        out += _bytes_xor(src_v[:rem], key_v)
    pos = rem
    while pos < n:
        end = min(pos + klen, n)
        out += _bytes_xor(src_v[pos:end], key_v)
        pos = end
    return out


def rsa_gen_key(rand_key: bytes | bytearray | memoryview, sk_len: int = 4) -> bytearray:
    rk = memoryview(rand_key).cast("B")
    out = bytearray(sk_len)
    length = sk_len * (sk_len - 1)
    idx = 0
    for i in range(sk_len):
        x = (rk[i] + _G_KTS[idx]) & 0xFF
        out[i] = _G_KTS[length] ^ x
        length -= sk_len
        idx += sk_len
    return out


def _pad_pkcs1_v1_5(msg: memoryview, block_size: int = RSA_BLOCK_SIZE) -> int:
    pad_len = block_size - 2 - len(msg)
    if pad_len < 8:
        raise ValueError(f"RSA 单块明文过长: {len(msg)} bytes")
    buf = bytearray(b"\x00")
    buf += b"\x02" * pad_len
    buf += b"\x00"
    buf += msg
    return int.from_bytes(buf, "big")


def _rsa_encrypt_blocks(data: bytes | bytearray | memoryview) -> bytearray:
    view = memoryview(data).cast("B")
    out = bytearray()
    step = RSA_BLOCK_SIZE - 11
    for i in range(0, len(view), step):
        block = _pad_pkcs1_v1_5(view[i:i + step], RSA_BLOCK_SIZE)
        out += pow(block, RSA_E, RSA_N).to_bytes(RSA_BLOCK_SIZE, "big")
    return out


def _rsa_decrypt_blocks(cipher_data: bytes | bytearray | memoryview) -> bytearray:
    view = memoryview(cipher_data).cast("B")
    out = bytearray()
    for i in range(0, len(view), RSA_BLOCK_SIZE):
        chunk = view[i:i + RSA_BLOCK_SIZE]
        if not chunk:
            break
        p = pow(int.from_bytes(chunk, "big"), RSA_E, RSA_N)
        b = p.to_bytes((p.bit_length() + 7) >> 3, "big")
        sep = b.index(0)
        out += b[sep + 1:]
    return out


def rsa_encrypt(data: bytes | bytearray, rand_key: bytes = RSA_RAND_KEY) -> bytes:
    """使用 115 M115 算法加密请求体，返回 Base64 ASCII 字节串。"""
    key: bytes | bytearray = RSA_KEY if rand_key == RSA_RAND_KEY else rsa_gen_key(rand_key, 4)
    tmp = xor_transform(data, key)[::-1]
    xor_data = rand_key + xor_transform(tmp, _G_KEY_L)
    return b64encode(_rsa_encrypt_blocks(xor_data))


def rsa_decrypt(cipher_data: str | bytes | bytearray, rand_key: bytes = RSA_RAND_KEY) -> bytes:
    """使用 115 M115 算法解密服务端返回的 Base64 密文，返回明文字节串。"""
    key: bytes | bytearray = RSA_KEY if rand_key == RSA_RAND_KEY else rsa_gen_key(rand_key, 4)
    raw = _rsa_decrypt_blocks(b64decode(cipher_data))
    view = memoryview(raw)
    srv_rand = view[:16]
    key_l = rsa_gen_key(srv_rand, 12)
    tmp = xor_transform(view[16:], key_l)[::-1]
    return bytes(xor_transform(tmp, key))


# ---------------------------------------------------------------- 2. 纯标准库 AES-128-CBC + LZ4（115 4.0 秒传协议）

CRC_SALT: Final[bytes] = b"^j>WD3Kr?J2gLFjD4W2y@"
MD5_SALT: Final[bytes] = b"Qclm8MGWUv59TnrR0XPg"

# 预推导的合法 NIST P-224 ECDH 静态公钥及与 115 服务端公钥派生的共享 AES-128 Key/IV
AES_PUBKEY: Final[bytes] = (
    b"\x1d\x03\x0e\x80\xa1x\xdc\xee\xce\xcd\xa3w\xde\x12\x8d\x8e"
    b"\xd9\xdd\xcfU\xaea\xedF\xea\x12\x1a\x1c\xfc\x81"
)
AES_KEY: Final[bytes] = b"\xfb\x1a\x19\xd6R\xf5\xaa\xf7\xbce\x1d\x0fi\xbfB/"
AES_IV: Final[bytes] = b"i\xbfB/I\x96\x05P\xa0\xadD\xec4F\xcbL"

_AES_SBOX: Final[tuple[int, ...]] = (
    0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
    0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
    0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
    0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
    0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
    0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
    0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
    0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
    0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
    0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
    0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
    0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
    0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
    0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
    0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
    0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
)
_AES_INV_SBOX: Final[tuple[int, ...]] = tuple(
    next(i for i, v in enumerate(_AES_SBOX) if v == x) for x in range(256)
)
_AES_RCON: Final[tuple[int, ...]] = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)


def _xtime(a: int) -> int:
    return (((a << 1) ^ 0x1B) & 0xFF) if (a & 0x80) else (a << 1)


def _gmul(a: int, b: int) -> int:
    p = 0
    for _ in range(8):
        if b & 1:
            p ^= a
        a = _xtime(a)
        b >>= 1
    return p


_GMUL2: Final[tuple[int, ...]] = tuple(_xtime(x) for x in range(256))
_GMUL3: Final[tuple[int, ...]] = tuple(_xtime(x) ^ x for x in range(256))
_GMUL9: Final[tuple[int, ...]] = tuple(_gmul(x, 9) for x in range(256))
_GMUL11: Final[tuple[int, ...]] = tuple(_gmul(x, 11) for x in range(256))
_GMUL13: Final[tuple[int, ...]] = tuple(_gmul(x, 13) for x in range(256))
_GMUL14: Final[tuple[int, ...]] = tuple(_gmul(x, 14) for x in range(256))


class _AES128:
    """FIPS-197 标准 AES-128 分组加解密（纯 Python 实现，仅用于几百字节的 115 上传报文）。"""

    __slots__ = ("_rk",)

    def __init__(self, key: bytes):
        if len(key) != 16:
            raise ValueError(f"AES-128 密钥必须为 16 字节，收到 {len(key)}")
        w = [list(key[i : i + 4]) for i in range(0, 16, 4)]
        for i in range(4, 44):
            temp = list(w[i - 1])
            if i % 4 == 0:
                temp = [_AES_SBOX[temp[1]] ^ _AES_RCON[i // 4 - 1], _AES_SBOX[temp[2]], _AES_SBOX[temp[3]], _AES_SBOX[temp[0]]]
            prev = w[i - 4]
            w.append([prev[j] ^ temp[j] for j in range(4)])
        self._rk = tuple(tuple(b for col in w[r * 4 : (r + 1) * 4] for b in col) for r in range(11))

    def encrypt_block(self, block: bytes | bytearray | memoryview) -> bytes:
        rk = self._rk
        sbox = _AES_SBOX
        g2, g3 = _GMUL2, _GMUL3
        s = [block[i] ^ rk[0][i] for i in range(16)]
        for r in range(1, 10):
            # SubBytes + ShiftRows
            t0, t1, t2, t3 = sbox[s[0]], sbox[s[5]], sbox[s[10]], sbox[s[15]]
            t4, t5, t6, t7 = sbox[s[4]], sbox[s[9]], sbox[s[14]], sbox[s[3]]
            t8, t9, t10, t11 = sbox[s[8]], sbox[s[13]], sbox[s[2]], sbox[s[7]]
            t12, t13, t14, t15 = sbox[s[12]], sbox[s[1]], sbox[s[6]], sbox[s[11]]
            k = rk[r]
            # MixColumns + AddRoundKey
            s = [
                g2[t0] ^ g3[t1] ^ t2 ^ t3 ^ k[0],
                t0 ^ g2[t1] ^ g3[t2] ^ t3 ^ k[1],
                t0 ^ t1 ^ g2[t2] ^ g3[t3] ^ k[2],
                g3[t0] ^ t1 ^ t2 ^ g2[t3] ^ k[3],
                g2[t4] ^ g3[t5] ^ t6 ^ t7 ^ k[4],
                t4 ^ g2[t5] ^ g3[t6] ^ t7 ^ k[5],
                t4 ^ t5 ^ g2[t6] ^ g3[t7] ^ k[6],
                g3[t4] ^ t5 ^ t6 ^ g2[t7] ^ k[7],
                g2[t8] ^ g3[t9] ^ t10 ^ t11 ^ k[8],
                t8 ^ g2[t9] ^ g3[t10] ^ t11 ^ k[9],
                t8 ^ t9 ^ g2[t10] ^ g3[t11] ^ k[10],
                g3[t8] ^ t9 ^ t10 ^ g2[t11] ^ k[11],
                g2[t12] ^ g3[t13] ^ t14 ^ t15 ^ k[12],
                t12 ^ g2[t13] ^ g3[t14] ^ t15 ^ k[13],
                t12 ^ t13 ^ g2[t14] ^ g3[t15] ^ k[14],
                g3[t12] ^ t13 ^ t14 ^ g2[t15] ^ k[15],
            ]
        k = rk[10]
        return bytes((
            sbox[s[0]] ^ k[0], sbox[s[5]] ^ k[1], sbox[s[10]] ^ k[2], sbox[s[15]] ^ k[3],
            sbox[s[4]] ^ k[4], sbox[s[9]] ^ k[5], sbox[s[14]] ^ k[6], sbox[s[3]] ^ k[7],
            sbox[s[8]] ^ k[8], sbox[s[13]] ^ k[9], sbox[s[2]] ^ k[10], sbox[s[7]] ^ k[11],
            sbox[s[12]] ^ k[12], sbox[s[1]] ^ k[13], sbox[s[6]] ^ k[14], sbox[s[11]] ^ k[15],
        ))

    def decrypt_block(self, block: bytes | bytearray | memoryview) -> bytes:
        rk = self._rk
        isbox = _AES_INV_SBOX
        g9, g11, g13, g14 = _GMUL9, _GMUL11, _GMUL13, _GMUL14
        s = [block[i] ^ rk[10][i] for i in range(16)]
        for r in range(9, 0, -1):
            # InvShiftRows + InvSubBytes + AddRoundKey
            k = rk[r]
            t0, t1, t2, t3 = isbox[s[0]] ^ k[0], isbox[s[13]] ^ k[1], isbox[s[10]] ^ k[2], isbox[s[7]] ^ k[3]
            t4, t5, t6, t7 = isbox[s[4]] ^ k[4], isbox[s[1]] ^ k[5], isbox[s[14]] ^ k[6], isbox[s[11]] ^ k[7]
            t8, t9, t10, t11 = isbox[s[8]] ^ k[8], isbox[s[5]] ^ k[9], isbox[s[2]] ^ k[10], isbox[s[15]] ^ k[11]
            t12, t13, t14, t15 = isbox[s[12]] ^ k[12], isbox[s[9]] ^ k[13], isbox[s[6]] ^ k[14], isbox[s[3]] ^ k[15]
            # InvMixColumns
            s = [
                g14[t0] ^ g11[t1] ^ g13[t2] ^ g9[t3],
                g9[t0] ^ g14[t1] ^ g11[t2] ^ g13[t3],
                g13[t0] ^ g9[t1] ^ g14[t2] ^ g11[t3],
                g11[t0] ^ g13[t1] ^ g9[t2] ^ g14[t3],
                g14[t4] ^ g11[t5] ^ g13[t6] ^ g9[t7],
                g9[t4] ^ g14[t5] ^ g11[t6] ^ g13[t7],
                g13[t4] ^ g9[t5] ^ g14[t6] ^ g11[t7],
                g11[t4] ^ g13[t5] ^ g9[t6] ^ g14[t7],
                g14[t8] ^ g11[t9] ^ g13[t10] ^ g9[t11],
                g9[t8] ^ g14[t9] ^ g11[t10] ^ g13[t11],
                g13[t8] ^ g9[t9] ^ g14[t10] ^ g11[t11],
                g11[t8] ^ g13[t9] ^ g9[t10] ^ g14[t11],
                g14[t12] ^ g11[t13] ^ g13[t14] ^ g9[t15],
                g9[t12] ^ g14[t13] ^ g11[t14] ^ g13[t15],
                g13[t12] ^ g9[t13] ^ g14[t14] ^ g11[t15],
                g11[t12] ^ g13[t13] ^ g9[t14] ^ g14[t15],
            ]
        k = rk[0]
        return bytes((
            isbox[s[0]] ^ k[0], isbox[s[13]] ^ k[1], isbox[s[10]] ^ k[2], isbox[s[7]] ^ k[3],
            isbox[s[4]] ^ k[4], isbox[s[1]] ^ k[5], isbox[s[14]] ^ k[6], isbox[s[11]] ^ k[7],
            isbox[s[8]] ^ k[8], isbox[s[5]] ^ k[9], isbox[s[2]] ^ k[10], isbox[s[15]] ^ k[11],
            isbox[s[12]] ^ k[12], isbox[s[9]] ^ k[13], isbox[s[6]] ^ k[14], isbox[s[3]] ^ k[15],
        ))


_DEFAULT_AES = _AES128(AES_KEY)


def _pad_115_aes(data: bytes | bytearray) -> bytes:
    raw = bytes(data)
    pad_size = (-len(raw)) & 15
    if pad_size:
        return raw + bytes((pad_size,)) * pad_size
    return raw


def _unpad_115_aes(data: bytes | bytearray) -> bytes:
    if not data:
        return b""
    pad_size = data[-1]
    if 0 < pad_size < 16 and len(data) >= pad_size and all(b == pad_size for b in data[-pad_size:]):
        return bytes(data[:-pad_size])
    return bytes(data)


def aes_cbc_encrypt(data: bytes | bytearray, aes_key: bytes = AES_KEY, aes_iv: bytes = AES_IV) -> bytes:
    aes = _DEFAULT_AES if aes_key == AES_KEY else _AES128(aes_key)
    padded = _pad_115_aes(data)
    out = bytearray()
    prev = aes_iv
    for i in range(0, len(padded), 16):
        blk = bytes(p ^ l for p, l in zip(padded[i : i + 16], prev))
        prev = aes.encrypt_block(blk)
        out += prev
    return bytes(out)


def aes_cbc_decrypt(
    cipher_data: bytes | bytearray,
    aes_key: bytes = AES_KEY,
    aes_iv: bytes = AES_IV,
    *,
    unpad: bool = True,
) -> bytes:
    aes = _DEFAULT_AES if aes_key == AES_KEY else _AES128(aes_key)
    raw = bytes(cipher_data)
    if len(raw) % 16 != 0:
        raise ValueError(f"AES-CBC 密文长度非 16 倍数: {len(raw)}")
    out = bytearray()
    prev = aes_iv
    for i in range(0, len(raw), 16):
        chunk = raw[i : i + 16]
        dec = aes.decrypt_block(chunk)
        out += bytes(p ^ l for p, l in zip(dec, prev))
        prev = chunk
    return _unpad_115_aes(out) if unpad else bytes(out)


def lz4_block_decompress(src: bytes | bytearray | memoryview) -> bytes:
    """纯 Python LZ4 raw block 解压器。"""
    v = memoryview(src).cast("B")
    n = len(v)
    pos = 0
    dst = bytearray()
    while pos < n:
        token = v[pos]
        pos += 1
        lit_len = token >> 4
        if lit_len == 15:
            while pos < n:
                extra = v[pos]
                pos += 1
                lit_len += extra
                if extra != 255:
                    break
        if lit_len:
            dst.extend(v[pos : pos + lit_len])
            pos += lit_len
        if pos >= n:
            break
        if pos + 2 > n:
            raise ValueError("LZ4 数据块截断")
        offset = v[pos] | (v[pos + 1] << 8)
        pos += 2
        if offset <= 0 or offset > len(dst):
            raise ValueError(f"LZ4 偏移非法: offset={offset}, dst={len(dst)}")
        match_len = (token & 0x0F) + 4
        if (token & 0x0F) == 15:
            while pos < n:
                extra = v[pos]
                pos += 1
                match_len += extra
                if extra != 255:
                    break
        match_pos = len(dst) - offset
        if offset >= match_len:
            dst.extend(dst[match_pos : match_pos + match_len])
        elif offset == 1:
            dst.extend(bytes((dst[match_pos],)) * match_len)
        else:
            rem = match_len
            cur_off = offset
            while rem > 0:
                step = cur_off if cur_off < rem else rem
                dst.extend(dst[match_pos : match_pos + step])
                rem -= step
                cur_off += cur_off
    return bytes(dst)


def lz4_decompress_115(source: bytes | bytearray | memoryview) -> bytes:
    """解压 115 uploadinit 返回的 2 字节小端分块 LZ4 响应（兼容块尾 AES 填充字节）。"""
    v = memoryview(source).cast("B")
    out = bytearray()
    pos = 0
    n = len(v)
    while pos + 2 <= n:
        blk_len = v[pos] | (v[pos + 1] << 8)
        if blk_len <= 0:
            break
        pos += 2
        if pos + blk_len > n:
            break
        try:
            out.extend(lz4_block_decompress(v[pos : pos + blk_len]))
        except ValueError:
            if out:
                break
            raise
        pos += blk_len
        # 单块完整 JSON 后面可能紧跟 AES padding，避免误将 padding 当作下一块
        if out[:1] == b"{" and out.rstrip().endswith(b"}"):
            break
    return bytes(out)


def ecdh_aes_encrypt(data: bytes | bytearray, aes_key: bytes = AES_KEY, aes_iv: bytes = AES_IV) -> bytes:
    return aes_cbc_encrypt(data, aes_key, aes_iv)


def ecdh_aes_decrypt(cipher_data: bytes | bytearray, aes_key: bytes = AES_KEY, aes_iv: bytes = AES_IV) -> bytes:
    """解密 115 4.0 uploadinit 响应：自动剥离尾部 12 字节协议尾后做 AES-128-CBC 解密并解压分块 LZ4。"""
    raw = bytes(cipher_data)
    if len(raw) >= 28 and len(raw) % 16 == 12:
        raw = raw[:-12]
    # LZ4 分块头部自带 2 字节小端精确块长，不能做 PKCS7 unpad 以免误截断块尾
    decrypted = aes_cbc_decrypt(raw, aes_key, aes_iv, unpad=False)
    if decrypted[:1] == b"{":
        return decrypted.rstrip(b"\x00")
    return lz4_decompress_115(decrypted)


def ecdh_encode_token(timestamp: int, pubkey: bytes = AES_PUBKEY) -> bytes:
    """生成 115 4.0 uploadinit 查询参数 k_ec。"""
    tok = bytearray()
    tok += pubkey[:15]
    tok += b"\x00s\x00\x00\x00"
    tok += int(timestamp).to_bytes(4, "little")
    tok += pubkey[15:]
    tok += b"\x00\x01\x00\x00\x00"
    tok += (zlib.crc32(CRC_SALT + tok) & 0xFFFFFFFF).to_bytes(4, "little")
    return b64encode(tok)


def make_upload_payload(payload: dict) -> dict[str, object]:
    """为 115 uplb.115.com/4.0/initupload.php 生成 sig、token、k_ec 与加密请求体。"""
    t = int(time.time())
    payload["t"] = t
    userid = str(payload["userid"])
    userkey = str(payload["userkey"])
    fileid = str(payload["fileid"]).upper()
    payload["fileid"] = fileid
    target = str(payload["target"])
    filesize = str(payload["filesize"])
    sign_key = str(payload.get("sign_key") or "")
    sign_val = str(payload.get("sign_val") or "")
    appversion = str(payload["appversion"])

    inner = hashlib.sha1(f"{userid}{fileid}{target}0".encode("ascii")).hexdigest().encode("ascii")
    payload["sig"] = hashlib.sha1(userkey.encode("ascii") + inner + b"000000").hexdigest().upper()

    uid_md5 = hashlib.md5(f"{int(userid)}".encode("ascii")).hexdigest().encode("ascii")
    token_raw = (
        MD5_SALT
        + f"{fileid}{filesize}{sign_key}{sign_val}{userid}{t}".encode("ascii")
        + uid_md5
        + appversion.encode("ascii")
    )
    payload["token"] = hashlib.md5(token_raw).hexdigest()

    form_bytes = urllib.parse.urlencode(sorted((k, v) for k, v in payload.items() if v)).encode("latin-1")
    return {
        "params": {"k_ec": ecdh_encode_token(t).decode("ascii")},
        "data": ecdh_aes_encrypt(form_bytes),
    }


__all__ = [
    "RSA_RAND_KEY",
    "RSA_KEY",
    "AES_PUBKEY",
    "AES_KEY",
    "AES_IV",
    "xor_transform",
    "rsa_gen_key",
    "rsa_encrypt",
    "rsa_decrypt",
    "aes_cbc_encrypt",
    "aes_cbc_decrypt",
    "lz4_block_decompress",
    "lz4_decompress_115",
    "ecdh_aes_encrypt",
    "ecdh_aes_decrypt",
    "ecdh_encode_token",
    "make_upload_payload",
]
