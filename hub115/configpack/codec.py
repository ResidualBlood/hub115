# -*- coding: utf-8 -*-
"""
hub115 配置迁移加密容器（.h115cfg）纯标准库编解码器：

二进制布局：
  MAGIC (8B: b"H115CFG\\x01") | HDR_LEN (u32 BE, 4B) | HEADER_JSON (UTF-8) | CIPHERTEXT || POLY1305_TAG (16B)

安全设计：
  - 复用 hub115/vault 的 RFC 8439 ChaCha20-Poly1305 与 HKDF-SHA256；
  - 口令派生采用标准库 hashlib.scrypt（N=2^17, r=8, p=1, maxmem=160 MiB，单次约 0.2s），
    解析时对头部 KDF 参数实施严格白名单校验，防止恶意大参数 DoS；
  - 完整 AAD = MAGIC + HDR_LEN + HEADER_JSON，任何头部/长度/魔数字节被篡改均直接拒绝；
  - 头部附带由派生密钥 HKDF 派生的 16B 口令校验值，精准区分「口令错误 (PassphraseError)」与「文件损坏」；
  - 解压采用 zlib 流式限量解压，严格限制包体 <= 4 MiB、解压后明文 <= 16 MiB，彻底防御压缩炸弹；
  - 明文头部不存放任何账号名、UID、主机名等敏感标识。
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import hmac
import json
import secrets
import struct
import zlib
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from .. import __version__ as APP_VERSION
from ..core.db import SCHEMA_VERSION
from ..vault.aead import KEY_SIZE, NONCE_SIZE, TAG_SIZE, VaultDecryptError, aead_decrypt, aead_encrypt
from ..vault.kdf import hkdf_sha256

MAGIC = b"H115CFG\x01"
FORMAT_VERSION = 1

MIN_PASSPHRASE_LEN = 10
MAX_PACKAGE_BYTES = 4 * 1024 * 1024     # 4 MiB 加密包上限
MAX_HEADER_BYTES = 16 * 1024            # 16 KiB 头部上限
MAX_PLAIN_BYTES = 16 * 1024 * 1024      # 16 MiB 解压后明文上限

DEFAULT_SCRYPT_N = 1 << 17              # 131072 (~128 MiB RAM, ~0.2s)
DEFAULT_SCRYPT_R = 8
DEFAULT_SCRYPT_P = 1
_ALLOWED_SCRYPT_N = frozenset({1 << 14, 1 << 15, 1 << 16, 1 << 17})
_ALLOWED_SCRYPT_R = frozenset({8})
_ALLOWED_SCRYPT_P = frozenset({1, 2})
_SCRYPT_MAXMEM = 160 * 1024 * 1024      # 160 MiB，充分容纳 N=2^17, r=8, p=1 (~132 MiB)

_CHECK_INFO = b"hub115-cfgpack-check-v1"
_ENC_KEY_INFO = b"hub115-cfgpack-aead-key-v1"


class PackageError(ValueError):
    """配置迁移包编解码基础异常。"""


class PassphraseError(PackageError):
    """加密口令不合规或解密口令错误。"""


class PackageCorruptError(PackageError):
    """文件格式非法、截断、认证失败或载荷损坏。"""


class PackageTooLargeError(PackageError):
    """迁移包体积或解压后明文超过安全上限。"""


class UnsupportedFormatError(PackageError):
    """不支持的容器格式版本或算法。"""


def _b64e(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


def _b64d(s: str) -> bytes:
    try:
        return base64.b64decode(str(s).encode("ascii"), validate=True)
    except Exception as exc:
        raise PackageCorruptError("头部 Base64 字段非法") from exc


def _derive_scrypt(passphrase: str, salt: bytes, *, n: int, r: int, p: int) -> bytes:
    if n not in _ALLOWED_SCRYPT_N or r not in _ALLOWED_SCRYPT_R or p not in _ALLOWED_SCRYPT_P:
        raise UnsupportedFormatError("迁移包 KDF 参数不在安全白名单内")
    if not (16 <= len(salt) <= 64):
        raise PackageCorruptError("迁移包盐值长度非法")
    try:
        return hashlib.scrypt(
            passphrase.encode("utf-8"),
            salt=salt,
            n=int(n),
            r=int(r),
            p=int(p),
            maxmem=_SCRYPT_MAXMEM,
            dklen=KEY_SIZE,
        )
    except (ValueError, MemoryError) as exc:
        raise PackageError(f"密钥派生失败: {exc}") from exc


def _split_subkeys(master_key: bytes) -> tuple[bytes, bytes]:
    aead_key = hkdf_sha256(master_key, info=_ENC_KEY_INFO, length=KEY_SIZE)
    check_val = hkdf_sha256(master_key, info=_CHECK_INFO, length=16)
    return aead_key, check_val


def _gzip_decompress_bounded(data: bytes, max_bytes: int) -> bytes:
    """流式限量 gzip 解压，严格拦截压缩炸弹与尾随垃圾字节。"""
    dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = bytearray()
    pos = 0
    step = 65536
    try:
        while pos < len(data):
            chunk = data[pos : pos + step]
            pos += step
            rem = max_bytes - len(out) + 1
            piece = dec.decompress(chunk, rem)
            out.extend(piece)
            if len(out) > max_bytes:
                raise PackageTooLargeError(f"解压后配置超过安全上限 ({max_bytes // (1024 * 1024)} MiB)")
            while dec.unconsumed_tail:
                rem = max_bytes - len(out) + 1
                piece = dec.decompress(dec.unconsumed_tail, rem)
                out.extend(piece)
                if len(out) > max_bytes:
                    raise PackageTooLargeError(f"解压后配置超过安全上限 ({max_bytes // (1024 * 1024)} MiB)")
        tail = dec.flush(max_bytes - len(out) + 1)
        out.extend(tail)
        if len(out) > max_bytes:
            raise PackageTooLargeError(f"解压后配置超过安全上限 ({max_bytes // (1024 * 1024)} MiB)")
        if not dec.eof:
            raise PackageCorruptError("压缩数据不完整")
    except PackageError:
        raise
    except zlib.error as exc:
        raise PackageCorruptError(f"压缩载荷损坏: {exc}") from exc
    return bytes(out)


def _pack_container(
    payload: Mapping[str, Any],
    *,
    master_key: bytes,
    kdf_meta: dict[str, Any],
    kind: str = "transfer",
) -> bytes:
    plain_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(plain_bytes) > MAX_PLAIN_BYTES:
        raise PackageTooLargeError(f"导出配置明文超过上限 ({MAX_PLAIN_BYTES // (1024 * 1024)} MiB)")
    gz_bytes = gzip.compress(plain_bytes, compresslevel=6, mtime=0)

    aead_key, check_val = _split_subkeys(master_key)
    nonce = secrets.token_bytes(NONCE_SIZE)
    header: dict[str, Any] = {
        "fmt": FORMAT_VERSION,
        "kind": str(kind or "transfer"),
        "app_version": APP_VERSION,
        "schema_version": SCHEMA_VERSION,
        "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "alg": "chacha20poly1305",
        "kdf": kdf_meta,
        "nonce": _b64e(nonce),
        "check": _b64e(check_val),
        "plain_len": len(plain_bytes),
    }
    hdr_bytes = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(hdr_bytes) > MAX_HEADER_BYTES:
        raise PackageError("迁移包头部长度超限")
    prefix = MAGIC + struct.pack(">I", len(hdr_bytes)) + hdr_bytes
    ct = aead_encrypt(aead_key, nonce, gz_bytes, prefix)
    blob = prefix + ct
    if len(blob) > MAX_PACKAGE_BYTES:
        raise PackageTooLargeError(f"生成的迁移包超过上限 ({MAX_PACKAGE_BYTES // (1024 * 1024)} MiB)")
    return blob


def _parse_prefix(blob: bytes) -> tuple[dict[str, Any], bytes, bytes]:
    if not isinstance(blob, (bytes, bytearray)):
        raise PackageCorruptError("迁移包必须为二进制字节流")
    raw = bytes(blob)
    if len(raw) > MAX_PACKAGE_BYTES:
        raise PackageTooLargeError(f"迁移包文件过大（上限 {MAX_PACKAGE_BYTES // (1024 * 1024)} MiB）")
    if len(raw) < len(MAGIC) + 4 + TAG_SIZE:
        raise PackageCorruptError("不是有效的 hub115 迁移包（文件过短）")
    if raw[: len(MAGIC)] != MAGIC:
        raise PackageCorruptError("文件魔数不匹配，不是有效的 .h115cfg 迁移包")
    hdr_len = struct.unpack(">I", raw[len(MAGIC) : len(MAGIC) + 4])[0]
    if hdr_len <= 0 or hdr_len > MAX_HEADER_BYTES:
        raise PackageCorruptError("迁移包头部长度非法")
    hdr_end = len(MAGIC) + 4 + hdr_len
    if hdr_end + TAG_SIZE > len(raw):
        raise PackageCorruptError("迁移包头部截断")
    try:
        header = json.loads(raw[len(MAGIC) + 4 : hdr_end].decode("utf-8"))
    except Exception as exc:
        raise PackageCorruptError("迁移包头部 JSON 解析失败") from exc
    if not isinstance(header, dict):
        raise PackageCorruptError("迁移包头部格式错误")
    fmt = header.get("fmt")
    if fmt != FORMAT_VERSION:
        raise UnsupportedFormatError(f"不支持的迁移包格式版本: {fmt!r}（当前仅支持 v{FORMAT_VERSION}）")
    if header.get("alg") != "chacha20poly1305":
        raise UnsupportedFormatError(f"不支持的加密算法: {header.get('alg')!r}")
    plain_len = int(header.get("plain_len") or 0)
    if plain_len <= 0 or plain_len > MAX_PLAIN_BYTES:
        raise PackageTooLargeError("迁移包声明的明文大小超出安全上限")
    return header, raw[:hdr_end], raw[hdr_end:]


def inspect_header(blob: bytes) -> dict[str, Any]:
    """无需口令即可安全检查迁移包明文头部元信息。"""
    header, _, _ = _parse_prefix(blob)
    return {
        "fmt": header.get("fmt"),
        "kind": header.get("kind") or "transfer",
        "app_version": str(header.get("app_version") or ""),
        "schema_version": int(header.get("schema_version") or 0),
        "exported_at": str(header.get("exported_at") or ""),
        "plain_len": int(header.get("plain_len") or 0),
        "size_bytes": len(blob),
    }


def _unpack_container(header: dict[str, Any], prefix: bytes, ct: bytes, master_key: bytes) -> dict[str, Any]:
    aead_key, check_val = _split_subkeys(master_key)
    expect_check = _b64d(str(header.get("check") or ""))
    if len(expect_check) != 16 or not hmac.compare_digest(check_val, expect_check):
        raise PassphraseError("解密口令错误（或本机主密钥不匹配）")
    nonce = _b64d(str(header.get("nonce") or ""))
    if len(nonce) != NONCE_SIZE:
        raise PackageCorruptError("迁移包 Nonce 长度非法")
    try:
        gz_bytes = aead_decrypt(aead_key, nonce, ct, prefix)
    except VaultDecryptError as exc:
        raise PackageCorruptError("迁移包密文认证失败，文件可能已被篡改或损坏") from exc
    plain_bytes = _gzip_decompress_bounded(gz_bytes, MAX_PLAIN_BYTES)
    declared_len = int(header.get("plain_len") or 0)
    if declared_len and len(plain_bytes) != declared_len:
        raise PackageCorruptError("迁移包解压长度与头部声明不一致")
    try:
        obj = json.loads(plain_bytes.decode("utf-8"))
    except Exception as exc:
        raise PackageCorruptError(f"迁移包内部 JSON 解析失败: {exc}") from exc
    if not isinstance(obj, dict):
        raise PackageCorruptError("迁移包顶层载荷必须为 JSON 对象")
    return obj


def encode_package(
    payload: Mapping[str, Any],
    passphrase: str,
    *,
    scrypt_n: int = DEFAULT_SCRYPT_N,
    scrypt_r: int = DEFAULT_SCRYPT_R,
    scrypt_p: int = DEFAULT_SCRYPT_P,
) -> bytes:
    """使用用户口令加密打包为 .h115cfg 二进制容器。"""
    pw = str(passphrase or "")
    if len(pw) < MIN_PASSPHRASE_LEN:
        raise PassphraseError(f"加密口令长度至少需要 {MIN_PASSPHRASE_LEN} 位")
    salt = secrets.token_bytes(24)
    master_key = _derive_scrypt(pw, salt, n=scrypt_n, r=scrypt_r, p=scrypt_p)
    kdf_meta = {
        "alg": "scrypt",
        "n": int(scrypt_n),
        "r": int(scrypt_r),
        "p": int(scrypt_p),
        "salt": _b64e(salt),
    }
    return _pack_container(payload, master_key=master_key, kdf_meta=kdf_meta, kind="transfer")


def decode_package(blob: bytes, passphrase: str) -> dict[str, Any]:
    """使用用户口令解密并校验 .h115cfg 二进制容器。"""
    pw = str(passphrase or "")
    if not pw:
        raise PassphraseError("请输入迁移包解密口令")
    header, prefix, ct = _parse_prefix(blob)
    kdf = header.get("kdf")
    if not isinstance(kdf, dict) or kdf.get("alg") != "scrypt":
        raise UnsupportedFormatError("该迁移包不是口令加密格式（可能是本机回滚快照）")
    salt = _b64d(str(kdf.get("salt") or ""))
    master_key = _derive_scrypt(
        pw,
        salt,
        n=int(kdf.get("n") or 0),
        r=int(kdf.get("r") or 0),
        p=int(kdf.get("p") or 0),
    )
    return _unpack_container(header, prefix, ct, master_key)


def encode_with_key(payload: Mapping[str, Any], key: bytes, *, kind: str = "snapshot") -> bytes:
    """使用 32 字节本机派生密钥加密打包（专用于本机自动回滚快照，绑定本机 vault.key）。"""
    if len(key) != KEY_SIZE:
        raise ValueError(f"密钥必须为 {KEY_SIZE} 字节")
    salt = secrets.token_bytes(16)
    derived = hkdf_sha256(key, salt=salt, info=b"hub115-snapshot-key-v1", length=KEY_SIZE)
    kdf_meta = {"alg": "vault-subkey", "salt": _b64e(salt)}
    return _pack_container(payload, master_key=derived, kdf_meta=kdf_meta, kind=kind)


def decode_with_key(blob: bytes, key: bytes) -> dict[str, Any]:
    """使用本机 Vault 派生子密钥解密本机快照。"""
    if len(key) != KEY_SIZE:
        raise ValueError(f"密钥必须为 {KEY_SIZE} 字节")
    header, prefix, ct = _parse_prefix(blob)
    kdf = header.get("kdf")
    if not isinstance(kdf, dict) or kdf.get("alg") != "vault-subkey":
        raise UnsupportedFormatError("该文件不是本机回滚快照格式")
    salt = _b64d(str(kdf.get("salt") or ""))
    if len(salt) < 16:
        raise PackageCorruptError("快照盐值非法")
    derived = hkdf_sha256(key, salt=salt, info=b"hub115-snapshot-key-v1", length=KEY_SIZE)
    return _unpack_container(header, prefix, ct, derived)


__all__ = [
    "MAGIC",
    "FORMAT_VERSION",
    "MIN_PASSPHRASE_LEN",
    "MAX_PACKAGE_BYTES",
    "MAX_PLAIN_BYTES",
    "DEFAULT_SCRYPT_N",
    "DEFAULT_SCRYPT_R",
    "DEFAULT_SCRYPT_P",
    "PackageError",
    "PassphraseError",
    "PackageCorruptError",
    "PackageTooLargeError",
    "UnsupportedFormatError",
    "encode_package",
    "decode_package",
    "encode_with_key",
    "decode_with_key",
    "inspect_header",
]
