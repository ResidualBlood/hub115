# -*- coding: utf-8 -*-
"""hub115 加密保险箱（100% 纯标准库 ChaCha20-Poly1305 + scrypt + HKDF-SHA256）。"""

from __future__ import annotations

from .aead import VaultDecryptError, aead_decrypt, aead_encrypt
from .kdf import derive_password_key, derive_token_key, hkdf_sha256, hmac_lookup
from .pin import PinGrant, RecyclePinError, RecyclePinStore
from .store import Vault, VaultLockedError

__all__ = [
    "Vault",
    "VaultDecryptError",
    "VaultLockedError",
    "PinGrant",
    "RecyclePinError",
    "RecyclePinStore",
    "aead_encrypt",
    "aead_decrypt",
    "derive_password_key",
    "derive_token_key",
    "hkdf_sha256",
    "hmac_lookup",
]
