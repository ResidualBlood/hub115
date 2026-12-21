# -*- coding: utf-8 -*-
"""
本地文件夹 / SMB / SFTP 挂载配置注册表（storage_mounts 表 CRUD + Vault 加密）。

安全边界：
  - 所有认证信息（user / password / private_key / passphrase）统一经 Vault.seal_server 加密
    （AAD="mount:<id>:cred"），绝不明文落盘、回传前端或写入日志；
  - 对外接口仅返回用户名与布尔标志 has_password / has_key / has_passphrase；
  - 删除挂载时立即调用 vault.shred() 密码学销毁对应密文。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Optional

from ..core.config import HubConfig
from ..core.db import connect, transaction
from ..vault import Vault, VaultDecryptError
from .base import MOUNT_KINDS, StorageError

_VALID_AUTH_KINDS: frozenset[str] = frozenset({"none", "guest", "password", "key", "password_key"})


@dataclass(frozen=True, slots=True)
class MountRuntimeConfig:
    """进程内运行时解封配置（绝不序列化输出给前端或日志）。"""

    id: int
    kind: str
    name: str
    host: str
    port: int
    share: str
    root_path: str
    auth_kind: str
    user: str
    password: str = field(repr=False)
    private_key: str = field(repr=False)
    passphrase: str = field(repr=False)
    options: dict[str, Any]
    status: str
    last_error: str
    quota: dict[str, Any]
    enabled: bool


def _validate_mount_name(raw: Any) -> str:
    name = str(raw or "").strip()
    if not name:
        raise StorageError("存储显示名称不能为空")
    if len(name) > 64:
        raise StorageError("存储名称长度不能超过 64 字符")
    if any(c in name for c in ("\r", "\n", "\x00")):
        raise StorageError("存储名称包含非法控制字符")
    return name


def _normalize_mount_root(kind: str, raw_root: str) -> str:
    s = str(raw_root or "").strip()
    if kind == "local":
        if not s:
            raise StorageError("请选择本地文件夹路径")
        return os.path.normpath(os.path.abspath(os.path.expanduser(s)))
    # smb / sftp 统一为 POSIX 路径（空或 / 表示根目录）
    s = s.replace("\\", "/")
    if not s or s == "/":
        return "/"
    parts = [p for p in s.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise StorageError("初始路径不允许包含 '..'")
    return "/" + "/".join(parts)


def _normalize_share(raw: str) -> str:
    s = str(raw or "").strip().replace("\\", "/").strip("/")
    if not s:
        raise StorageError("SMB 共享名（Share）不能为空")
    if "/" in s or ".." in s or "\x00" in s:
        raise StorageError("SMB 共享名仅填写顶层共享名称（子目录请填入「子路径」）")
    return s


def _normalize_host(raw: str, label: str) -> str:
    h = str(raw or "").strip()
    if not h:
        raise StorageError(f"{label} 主机地址不能为空")
    if any(c in h for c in (" ", "\t", "\r", "\n", "\x00", "/", "\\")):
        raise StorageError(f"{label} 主机地址格式非法")
    return h


def host_key_fingerprint(entry: str) -> str:
    """将 "ssh-ed25519 AAAA..." 形式的公钥条目转为 OpenSSH 风格的 SHA256 指纹（公钥非敏感信息）。"""
    parts = str(entry or "").split()
    if len(parts) < 2:
        return ""
    try:
        raw = base64.b64decode(parts[1])
    except Exception:
        return ""
    return "SHA256:" + base64.b64encode(hashlib.sha256(raw).digest()).decode("ascii").rstrip("=")


def _normalize_port(kind: str, raw: Any) -> int:
    default_p = 445 if kind == "smb" else (22 if kind == "sftp" else 0)
    if raw in (None, "", 0, "0"):
        return default_p
    try:
        p = int(raw)
    except (TypeError, ValueError) as exc:
        raise StorageError(f"端口格式非法: {raw!r}") from exc
    if p < 1 or p > 65535:
        raise StorageError("端口必须在 1–65535 之间")
    return p


class StorageMountRegistry:
    """SQLite storage_mounts 表 CRUD + Vault 密封/解封。"""

    def __init__(self, cfg_getter: Callable[[], HubConfig], vault: Optional[Vault] = None):
        self._cfg_getter = cfg_getter
        self._vault = vault

    def _get_vault(self) -> Vault:
        if self._vault is not None:
            return self._vault
        cfg = self._cfg_getter()
        self._vault = Vault(cfg.proxy.vault_key_path)
        return self._vault

    def _conn(self, *, readonly: bool = False) -> sqlite3.Connection:
        cfg = self._cfg_getter()
        return connect(cfg.db_path, readonly=readonly)

    def _unseal_cred(self, conn: sqlite3.Connection, secret_id: str, mount_id: int) -> dict[str, str]:
        sid = str(secret_id or "").strip()
        if not sid:
            return {}
        try:
            raw = self._get_vault().unseal_server(conn, sid, expected_aad=f"mount:{mount_id}:cred")
            obj = json.loads(raw)
            if not isinstance(obj, Mapping):
                return {}
            return {k: str(v or "") for k, v in obj.items() if isinstance(k, str)}
        except (VaultDecryptError, ValueError, TypeError):
            return {}

    def _row_to_public(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        mid = int(row["id"])
        cred = self._unseal_cred(conn, str(row["cred_secret_id"] or ""), mid)
        try:
            opts = json.loads(row["options_json"] or "{}")
            if not isinstance(opts, dict):
                opts = {}
        except Exception:
            opts = {}
        try:
            quota = json.loads(row["quota_json"] or "{}")
            if not isinstance(quota, dict):
                quota = {}
        except Exception:
            quota = {}
        if opts.get("host_key"):
            opts["host_key_fingerprint"] = host_key_fingerprint(str(opts.get("host_key")))
        return {
            "id": mid,
            "kind": str(row["kind"]),
            "name": str(row["name"]),
            "host": str(row["host"] or ""),
            "port": int(row["port"] or 0),
            "share": str(row["share"] or ""),
            "root_path": str(row["root_path"] or "/"),
            "auth": {
                "kind": str(row["auth_kind"] or "none"),
                "user": str(cred.get("user") or ""),
                "has_password": bool(cred.get("password")),
                "has_key": bool(cred.get("private_key")),
                "has_passphrase": bool(cred.get("passphrase")),
            },
            "options": opts,
            "status": str(row["status"] or "unknown"),
            "last_error": str(row["last_error"] or ""),
            "quota": quota,
            "enabled": bool(row["enabled"]),
            "created_at": int(row["created_at"] or 0),
            "updated_at": int(row["updated_at"] or 0),
        }

    def list_mounts(self) -> list[dict[str, Any]]:
        cfg = self._cfg_getter()
        if not cfg.db_path.is_file():
            return []
        conn = self._conn(readonly=True)
        try:
            try:
                rows = conn.execute("SELECT * FROM storage_mounts ORDER BY id ASC").fetchall()
            except sqlite3.OperationalError:
                return []
            return [self._row_to_public(conn, r) for r in rows]
        finally:
            conn.close()

    def get_mount_public(self, mount_id: int) -> Optional[dict[str, Any]]:
        cfg = self._cfg_getter()
        if not cfg.db_path.is_file():
            return None
        conn = self._conn(readonly=True)
        try:
            row = conn.execute("SELECT * FROM storage_mounts WHERE id = ?", (int(mount_id),)).fetchone()
            return self._row_to_public(conn, row) if row is not None else None
        finally:
            conn.close()

    def get_mount_runtime(self, mount_id: int) -> MountRuntimeConfig:
        conn = self._conn(readonly=True)
        try:
            row = conn.execute("SELECT * FROM storage_mounts WHERE id = ?", (int(mount_id),)).fetchone()
            if row is None:
                raise StorageError(f"未找到存储挂载配置 (id={mount_id})", status=404)
            mid = int(row["id"])
            cred = self._unseal_cred(conn, str(row["cred_secret_id"] or ""), mid)
            try:
                opts = json.loads(row["options_json"] or "{}")
                if not isinstance(opts, dict):
                    opts = {}
            except Exception:
                opts = {}
            try:
                quota = json.loads(row["quota_json"] or "{}")
                if not isinstance(quota, dict):
                    quota = {}
            except Exception:
                quota = {}
            return MountRuntimeConfig(
                id=mid,
                kind=str(row["kind"]),
                name=str(row["name"]),
                host=str(row["host"] or ""),
                port=int(row["port"] or 0),
                share=str(row["share"] or ""),
                root_path=str(row["root_path"] or "/"),
                auth_kind=str(row["auth_kind"] or "none"),
                user=str(cred.get("user") or ""),
                password=str(cred.get("password") or ""),
                private_key=str(cred.get("private_key") or ""),
                passphrase=str(cred.get("passphrase") or ""),
                options=opts,
                status=str(row["status"] or "unknown"),
                last_error=str(row["last_error"] or ""),
                quota=quota,
                enabled=bool(row["enabled"]),
            )
        finally:
            conn.close()

    def build_ephemeral_runtime(
        self,
        payload: Mapping[str, Any],
        *,
        existing: Optional[MountRuntimeConfig] = None,
    ) -> MountRuntimeConfig:
        """构造供「测试连接」使用的临时运行时对象（不写数据库，编辑态自动复用未修改的加密凭据）。"""
        fields = self._validate_payload(payload, existing=existing, require_secrets=False)
        return MountRuntimeConfig(
            id=int(existing.id) if existing else 0,
            kind=fields["kind"],
            name=fields["name"],
            host=fields["host"],
            port=fields["port"],
            share=fields["share"],
            root_path=fields["root_path"],
            auth_kind=fields["auth_kind"],
            user=fields["cred"]["user"],
            password=fields["cred"]["password"],
            private_key=fields["cred"]["private_key"],
            passphrase=fields["cred"]["passphrase"],
            options=fields["options"],
            status="unknown",
            last_error="",
            quota={},
            enabled=True,
        )

    def _validate_payload(
        self,
        payload: Mapping[str, Any],
        *,
        existing: Optional[MountRuntimeConfig] = None,
        require_secrets: bool = True,
    ) -> dict[str, Any]:
        kind = str(payload.get("kind") or (existing.kind if existing else "")).strip().lower()
        if kind not in MOUNT_KINDS:
            raise StorageError(f"不支持的存储类型: {kind!r}（仅支持 local / smb / sftp）")
        name = _validate_mount_name(payload.get("name") if "name" in payload else (existing.name if existing else ""))
        root_raw = payload.get("root_path") if "root_path" in payload else (existing.root_path if existing else ("/" if kind != "local" else ""))
        root_path = _normalize_mount_root(kind, str(root_raw or ""))

        host = ""
        port = 0
        share = ""
        auth_kind = "none"
        if kind == "smb":
            host = _normalize_host(payload.get("host") if "host" in payload else (existing.host if existing else ""), "SMB")
            port = _normalize_port(kind, payload.get("port") if "port" in payload else (existing.port if existing else 445))
            share = _normalize_share(payload.get("share") if "share" in payload else (existing.share if existing else ""))
            auth_raw = payload.get("auth") if isinstance(payload.get("auth"), Mapping) else {}
            auth_kind = str(auth_raw.get("kind") or payload.get("auth_kind") or (existing.auth_kind if existing else "password")).strip().lower()
            if auth_kind not in ("guest", "password"):
                auth_kind = "password"
        elif kind == "sftp":
            host = _normalize_host(payload.get("host") if "host" in payload else (existing.host if existing else ""), "SFTP")
            port = _normalize_port(kind, payload.get("port") if "port" in payload else (existing.port if existing else 22))
            auth_raw = payload.get("auth") if isinstance(payload.get("auth"), Mapping) else {}
            auth_kind = str(auth_raw.get("kind") or payload.get("auth_kind") or (existing.auth_kind if existing else "password")).strip().lower()
            if auth_kind not in ("password", "key", "password_key"):
                auth_kind = "password"
        else:
            auth_raw = {}

        if auth_kind not in _VALID_AUTH_KINDS:
            auth_kind = "none"

        # 凭据合并：未传或为空字符串时在编辑态保留原密文；显式传 null 则清空
        def _pick_secret(key: str) -> str:
            if key in auth_raw:
                v = auth_raw.get(key)
                if v is None:
                    return ""
                sv = str(v)
                if sv == "" and existing is not None and not auth_raw.get(f"clear_{key}"):
                    return str(getattr(existing, key, "") or "")
                return sv
            return str(getattr(existing, key, "") or "") if existing is not None else ""

        user = ""
        password = ""
        private_key = ""
        passphrase = ""
        if kind in ("smb", "sftp") and auth_kind != "guest":
            user = _pick_secret("user").strip()
            if auth_kind in ("password", "password_key"):
                password = _pick_secret("password")
            if kind == "sftp" and auth_kind in ("key", "password_key"):
                private_key = _pick_secret("private_key").strip()
                passphrase = _pick_secret("passphrase")

        if require_secrets and kind == "smb" and auth_kind == "password" and not user:
            raise StorageError("SMB 认证请填写用户名（匿名访问请切换为「访客」）")
        if require_secrets and kind == "sftp":
            if not user:
                raise StorageError("SFTP 请填写用户名")
            if auth_kind == "password" and not password:
                raise StorageError("SFTP 密码认证请填写密码")
            if auth_kind == "key" and not private_key:
                raise StorageError("SFTP 私钥认证请粘贴私钥内容")

        opts_in = payload.get("options") if isinstance(payload.get("options"), Mapping) else (existing.options if existing else {})
        options: dict[str, Any] = {"read_only": bool(opts_in.get("read_only", False))}
        if kind == "smb":
            options["domain"] = str(opts_in.get("domain") or "").strip()
            options["encrypt"] = bool(opts_in.get("encrypt", False))
        elif kind == "sftp":
            hkp = str(opts_in.get("host_key_policy") or "accept_new").strip().lower()
            options["host_key_policy"] = hkp if hkp in ("accept_new", "ignore") else "accept_new"
            # 保留已信任的主机指纹（TOFU）：仅当主机/端口变化或用户显式勾选重置时清除
            prev_key = str(((existing.options or {}) if existing else {}).get("host_key") or "").strip()
            reset_hk = bool(opts_in.get("reset_host_key", False))
            same_endpoint = bool(existing and existing.host == host and int(existing.port or 0) == int(port))
            if prev_key and same_endpoint and not reset_hk:
                options["host_key"] = prev_key

        return {
            "kind": kind,
            "name": name,
            "host": host,
            "port": port,
            "share": share,
            "root_path": root_path,
            "auth_kind": auth_kind,
            "cred": {
                "user": user,
                "password": password,
                "private_key": private_key,
                "passphrase": passphrase,
            },
            "options": options,
        }

    def create_mount(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        f = self._validate_payload(payload, require_secrets=True)
        now = int(time.time())
        quota = payload.get("quota") if isinstance(payload.get("quota"), Mapping) else {}
        status = str(payload.get("status") or ("ok" if f["kind"] == "local" else "unknown")).strip()
        vault = self._get_vault()

        conn = self._conn(readonly=False)
        try:
            try:
                with transaction(conn):
                    cur = conn.execute(
                        "INSERT INTO storage_mounts("
                        "kind, name, host, port, share, root_path, auth_kind, cred_secret_id, "
                        "options_json, status, last_error, quota_json, enabled, created_at, updated_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, '', ?, ?, '', ?, 1, ?, ?)",
                        (
                            f["kind"], f["name"], f["host"], f["port"], f["share"], f["root_path"],
                            f["auth_kind"], json.dumps(f["options"], ensure_ascii=False),
                            status, json.dumps(dict(quota), ensure_ascii=False), now, now,
                        ),
                    )
                    mid = int(cur.lastrowid)
                    cred_sid = ""
                    if any(f["cred"].values()):
                        cred_sid = vault.seal_server(
                            conn,
                            json.dumps(f["cred"], ensure_ascii=False),
                            aad=f"mount:{mid}:cred",
                        )
                        conn.execute(
                            "UPDATE storage_mounts SET cred_secret_id = ? WHERE id = ?",
                            (cred_sid, mid),
                        )
                    row = conn.execute("SELECT * FROM storage_mounts WHERE id = ?", (mid,)).fetchone()
                    return self._row_to_public(conn, row)
            except sqlite3.IntegrityError as exc:
                raise StorageError(f"存储名称 {f['name']!r} 已存在，请更换名称", status=409) from exc
        finally:
            conn.close()

    def update_mount(self, mount_id: int, payload: Mapping[str, Any]) -> dict[str, Any]:
        did = int(mount_id)
        existing = self.get_mount_runtime(did)
        req_kind = str(payload.get("kind") or existing.kind).strip().lower()
        if req_kind != existing.kind:
            raise StorageError("不支持修改已有存储的类型，请删除后重新添加", status=400)
        f = self._validate_payload(payload, existing=existing, require_secrets=True)
        now = int(time.time())
        vault = self._get_vault()

        conn = self._conn(readonly=False)
        try:
            row = conn.execute("SELECT cred_secret_id FROM storage_mounts WHERE id = ?", (did,)).fetchone()
            if row is None:
                raise StorageError(f"未找到存储挂载配置 (id={did})", status=404)
            old_sid = str(row["cred_secret_id"] or "")
            new_sid = ""
            try:
                with transaction(conn):
                    if any(f["cred"].values()):
                        new_sid = vault.seal_server(
                            conn,
                            json.dumps(f["cred"], ensure_ascii=False),
                            aad=f"mount:{did}:cred",
                        )
                    conn.execute(
                        "UPDATE storage_mounts SET "
                        "name=?, host=?, port=?, share=?, root_path=?, auth_kind=?, cred_secret_id=?, "
                        "options_json=?, updated_at=? WHERE id=?",
                        (
                            f["name"], f["host"], f["port"], f["share"], f["root_path"],
                            f["auth_kind"], new_sid, json.dumps(f["options"], ensure_ascii=False),
                            now, did,
                        ),
                    )
                    if old_sid and old_sid != new_sid:
                        vault.shred(conn, old_sid)
                    new_row = conn.execute("SELECT * FROM storage_mounts WHERE id = ?", (did,)).fetchone()
                    return self._row_to_public(conn, new_row)
            except sqlite3.IntegrityError as exc:
                raise StorageError(f"存储名称 {f['name']!r} 已存在，请更换名称", status=409) from exc
        finally:
            conn.close()

    def delete_mount(self, mount_id: int) -> bool:
        did = int(mount_id)
        vault = self._get_vault()
        conn = self._conn(readonly=False)
        try:
            row = conn.execute("SELECT cred_secret_id FROM storage_mounts WHERE id = ?", (did,)).fetchone()
            if row is None:
                return False
            sid = str(row["cred_secret_id"] or "")
            with transaction(conn):
                if sid:
                    vault.shred(conn, sid)
                conn.execute("DELETE FROM storage_mounts WHERE id = ?", (did,))
            return True
        finally:
            conn.close()

    def save_host_key(self, mount_id: int, entry: str) -> None:
        """首次连接（accept_new）后持久化信任的 SFTP 主机公钥，后续指纹不一致将拒绝连接。"""
        did = int(mount_id)
        ent = str(entry or "").strip()
        if did <= 0 or not ent:
            return
        conn = self._conn(readonly=False)
        try:
            row = conn.execute("SELECT options_json FROM storage_mounts WHERE id = ?", (did,)).fetchone()
            if row is None:
                return
            try:
                opts = json.loads(row["options_json"] or "{}")
                if not isinstance(opts, dict):
                    opts = {}
            except Exception:
                opts = {}
            if str(opts.get("host_key") or "") == ent:
                return
            opts["host_key"] = ent
            with transaction(conn):
                conn.execute(
                    "UPDATE storage_mounts SET options_json = ? WHERE id = ?",
                    (json.dumps(opts, ensure_ascii=False), did),
                )
        except Exception:
            pass
        finally:
            conn.close()

    def update_status(
        self,
        mount_id: int,
        *,
        status: str,
        last_error: str = "",
        quota: Optional[dict[str, Any]] = None,
    ) -> None:
        did = int(mount_id)
        if did <= 0:
            return
        now = int(time.time())
        conn = self._conn(readonly=False)
        try:
            sets = ["status = ?", "last_error = ?", "updated_at = ?"]
            vals: list[Any] = [str(status), str(last_error or "")[:500], now]
            if quota is not None:
                sets.append("quota_json = ?")
                vals.append(json.dumps(quota, ensure_ascii=False))
            vals.append(did)
            with transaction(conn):
                conn.execute(f"UPDATE storage_mounts SET {', '.join(sets)} WHERE id = ?", vals)
        except Exception:
            pass
        finally:
            conn.close()
