# -*- coding: utf-8 -*-
"""
hub115 本机回滚快照管理（snapshots.py）：
  - 每次执行配置导入前，自动将当前本机完整配置用本机 Vault 派生子密钥加密保存至 data/config_snapshots/；
  - 最多保留 10 份自动清理最旧快照；文件与目录严格 0700/0600 权限；
  - 快照绑定本机 vault.key，仅用于本机一键回滚，不可用于跨机迁移。
"""

from __future__ import annotations

import json
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .. import __version__ as APP_VERSION
from ..core.config import HubConfig
from ..vault import Vault
from .codec import decode_with_key, encode_with_key, inspect_header
from .exporter import build_payload
from .schema import MODULE_ORDER, validate_payload

SNAPSHOT_SUBKEY_INFO = b"hub115-config-snapshot-v1"
MAX_SNAPSHOTS = 10
_SNAP_ID_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z_[0-9a-f]{8}$")


def snapshots_dir(cfg: HubConfig) -> Path:
    return cfg.db_path.parent / "config_snapshots"


def _snap_key(vault: Vault) -> bytes:
    return vault.derive_subkey(SNAPSHOT_SUBKEY_INFO, length=32)


def _ensure_dir(d: Path) -> None:
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass


def _write_atomic_0600(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
    fd = os.open(str(tmp), flags, 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def _prune_old_snapshots(d: Path, keep: int = MAX_SNAPSHOTS) -> None:
    if not d.is_dir():
        return
    snaps = sorted(d.glob("*.h115snap"), key=lambda p: p.name, reverse=True)
    for old in snaps[keep:]:
        try:
            old.unlink(missing_ok=True)
        except OSError:
            pass
        try:
            old.with_suffix(".meta.json").unlink(missing_ok=True)
        except OSError:
            pass


def create_snapshot(cfg: HubConfig, vault: Vault, *, reason: str = "before_import") -> dict[str, Any]:
    """加密保存本机完整配置快照，并按上限清理最旧快照。"""
    d = snapshots_dir(cfg)
    _ensure_dir(d)
    payload = build_payload(
        cfg,
        vault,
        list(MODULE_ORDER),
        redact=False,
        include_open_token=True,
        allow_decrypt_errors=True,
    )
    blob = encode_with_key(payload, _snap_key(vault), kind="snapshot")

    now_utc = datetime.now(timezone.utc)
    snap_id = f"{now_utc.strftime('%Y%m%dT%H%M%SZ')}_{secrets.token_hex(4)}"
    snap_path = d / f"{snap_id}.h115snap"
    meta_path = d / f"{snap_id}.meta.json"
    meta = {
        "id": snap_id,
        "created_at": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "reason": str(reason or "manual")[:80],
        "app_version": APP_VERSION,
        "size_bytes": len(blob),
        "counts": dict((payload.get("manifest") or {}).get("counts") or {}),
    }
    _write_atomic_0600(snap_path, blob)
    _write_atomic_0600(meta_path, (json.dumps(meta, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    _prune_old_snapshots(d, MAX_SNAPSHOTS)
    return meta


def list_snapshots(cfg: HubConfig) -> list[dict[str, Any]]:
    """按时间倒序列出本机所有可用回滚快照。"""
    d = snapshots_dir(cfg)
    if not d.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for p in sorted(d.glob("*.h115snap"), key=lambda x: x.name, reverse=True):
        sid = p.stem
        if not _SNAP_ID_RE.match(sid):
            continue
        meta_p = p.with_suffix(".meta.json")
        meta: dict[str, Any] = {}
        if meta_p.is_file():
            try:
                raw = json.loads(meta_p.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    meta = raw
            except Exception:
                meta = {}
        if not meta:
            try:
                hdr = inspect_header(p.read_bytes())
                meta = {
                    "id": sid,
                    "created_at": hdr.get("exported_at") or "",
                    "reason": "snapshot",
                    "app_version": hdr.get("app_version") or "",
                    "size_bytes": p.stat().st_size,
                    "counts": {},
                }
            except Exception:
                continue
        meta["id"] = sid
        try:
            meta["size_bytes"] = p.stat().st_size
        except OSError:
            pass
        out.append(meta)
    return out


def _validate_snap_id(snap_id: str) -> str:
    sid = str(snap_id or "").strip()
    if not _SNAP_ID_RE.match(sid):
        raise ValueError("快照 ID 格式非法")
    return sid


def load_snapshot_payload(cfg: HubConfig, vault: Vault, snap_id: str) -> dict[str, Any]:
    """用本机 Vault 派生子密钥解密指定快照并返回校验后的载荷。"""
    sid = _validate_snap_id(snap_id)
    p = snapshots_dir(cfg) / f"{sid}.h115snap"
    if not p.is_file():
        raise FileNotFoundError(f"未找到回滚快照: {sid}")
    raw = decode_with_key(p.read_bytes(), _snap_key(vault))
    return validate_payload(raw)


def delete_snapshot(cfg: HubConfig, snap_id: str) -> bool:
    sid = _validate_snap_id(snap_id)
    d = snapshots_dir(cfg)
    p = d / f"{sid}.h115snap"
    mp = d / f"{sid}.meta.json"
    existed = p.is_file() or mp.is_file()
    p.unlink(missing_ok=True)
    mp.unlink(missing_ok=True)
    return existed


__all__ = [
    "MAX_SNAPSHOTS",
    "snapshots_dir",
    "create_snapshot",
    "list_snapshots",
    "load_snapshot_payload",
    "delete_snapshot",
]
