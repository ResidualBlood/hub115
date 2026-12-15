# -*- coding: utf-8 -*-
"""
多云存储注册表（cloud_drives 表 CRUD + Vault 加密密封/解封 + rclone.conf 解析）。

安全边界：
  - OAuth 凭据（client_id / client_secret / refresh_token）统一经 Vault.seal_server 加密（AAD="cloud:<id>:cred"）；
  - 代理凭据（user / password）统一经 Vault.seal_server 加密（AAD="cloud:<id>:proxy"）；
  - 对外接口仅返回掩码后的 client_id 与布尔标志，绝不向前端或日志吐出明文 secret / token / password；
  - 删除云盘时立即调用 vault.shred() 密码学销毁对应密文。
"""

from __future__ import annotations

import configparser
import json
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Optional

from ..core.config import HubConfig
from ..core.db import connect, transaction
from ..vault import Vault, VaultDecryptError
from .net.proxy import ProxyError, ProxySpec


class CloudRegistryError(RuntimeError):
    status: int = 400

    def __init__(self, msg: str, *, status: int = 400):
        super().__init__(msg)
        self.status = int(status)


@dataclass(frozen=True, slots=True)
class DriveRuntimeConfig:
    """进程内运行时解封配置（绝不序列化输出给前端或日志）。"""

    id: int
    kind: str
    name: str
    auth_kind: str
    client_id: str
    client_secret: str = field(repr=False)
    refresh_token: str = field(repr=False)
    proxy: ProxySpec
    root_kind: str
    root_id: str
    account_email: str
    quota: dict[str, Any]
    status: str
    last_error: str
    rate: float
    enabled: bool


def mask_client_id(cid: str) -> str:
    s = str(cid or "").strip()
    if not s:
        return ""
    if len(s) <= 12:
        return s[:3] + "…" + s[-3:] if len(s) > 6 else "***"
    return f"{s[:8]}…{s[-12:]}" if len(s) > 24 else f"{s[:6]}…{s[-6:]}"


def parse_rclone_conf(text: str) -> list[dict[str, Any]]:
    """
    解析粘贴的 rclone.conf 段落（支持多个 [section] 或无节头裸键值）。
    返回候选 Google Drive 配置列表，每项包含 name / client_id / client_secret / refresh_token / root_folder_id / team_drive / warnings。
    """
    raw = str(text or "").strip()
    if not raw:
        raise CloudRegistryError("粘贴内容为空")
    # 兼容直接粘贴未带 [section] 头的键值行
    first_non_comment = ""
    for ln in raw.splitlines():
        s = ln.strip()
        if s and not s.startswith(("#", ";")):
            first_non_comment = s
            break
    if first_non_comment and not first_non_comment.startswith("["):
        raw = "[GoogleDrive]\n" + raw

    cp = configparser.RawConfigParser(interpolation=None, strict=False)
    try:
        cp.read_string(raw)
    except configparser.ParsingError as exc:
        line_no = exc.errors[0][0] if getattr(exc, "errors", None) else 0
        hint = f"（第 {line_no} 行）" if line_no else ""
        raise CloudRegistryError(f"rclone.conf 格式无法解析{hint}，请确认每行为 key = value 格式") from exc
    except configparser.Error as exc:
        raise CloudRegistryError("rclone.conf 格式解析失败，请检查分段语法") from exc

    results: list[dict[str, Any]] = []
    for sec in cp.sections():
        kv = {k.strip().lower(): str(v).strip() for k, v in cp.items(sec)}
        stype = kv.get("type", "").lower()
        # 如果显式声明了非 drive 类型（如 onedrive/s3）则跳过；未写 type 但含 token/client_id 则按 drive 容错解析
        if stype and stype != "drive":
            continue
        client_id = kv.get("client_id", "").strip()
        client_secret = kv.get("client_secret", "").strip()
        refresh_token = kv.get("refresh_token", "").strip()
        tok_raw = kv.get("token", "").strip()
        if tok_raw and not refresh_token:
            try:
                tok_obj = json.loads(tok_raw)
                if isinstance(tok_obj, Mapping):
                    refresh_token = str(tok_obj.get("refresh_token") or "").strip()
            except Exception as exc:
                raise CloudRegistryError(f"段落 [{sec}] 的 token JSON 无法解析: {exc}") from exc

        root_folder_id = kv.get("root_folder_id", "").strip()
        team_drive = kv.get("team_drive", "").strip()
        warnings: list[str] = []
        if not client_id or not client_secret:
            warnings.append(
                "检测到 rclone.conf 未填写自有 client_id / client_secret（使用了 rclone 内置公共凭据），"
                "无法直接刷新令牌；请补充自有 client_id 与 client_secret 或改用网页授权。"
            )
        if not refresh_token:
            warnings.append("未在段落中解析到 refresh_token，请确认已粘贴完整的 token 行。")

        root_kind = "shared_drive" if team_drive else ("folder" if root_folder_id else "my_drive")
        root_id = team_drive or root_folder_id or "root"
        results.append(
            {
                "name": sec.strip() or "GoogleDrive",
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "root_kind": root_kind,
                "root_id": root_id,
                "team_drive": team_drive,
                "root_folder_id": root_folder_id,
                "warnings": warnings,
            }
        )

    if not results:
        raise CloudRegistryError("未在粘贴内容中找到 Google Drive 配置段落（type = drive）")
    return results


def _validate_drive_name(raw: Any) -> str:
    name = str(raw or "").strip()
    if not name:
        raise CloudRegistryError("云盘显示名称不能为空")
    if len(name) > 64:
        raise CloudRegistryError("云盘名称长度不能超过 64 字符")
    if any(c in name for c in ("\r", "\n", "\x00")):
        raise CloudRegistryError("云盘名称包含非法控制字符")
    return name


class CloudRegistry:
    """多云存储持久化管理（SQLite cloud_drives + Vault 加密）。"""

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

    def _unseal_json(self, conn: sqlite3.Connection, secret_id: str, expected_aad: str) -> dict[str, Any]:
        sid = str(secret_id or "").strip()
        if not sid:
            return {}
        try:
            raw = self._get_vault().unseal_server(conn, sid, expected_aad=expected_aad)
            obj = json.loads(raw)
            return dict(obj) if isinstance(obj, Mapping) else {}
        except (VaultDecryptError, ValueError, TypeError):
            return {}

    def _row_to_public(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        did = int(row["id"])
        cred = self._unseal_json(conn, str(row["cred_secret_id"] or ""), f"cloud:{did}:cred")
        p_cred = self._unseal_json(conn, str(row["proxy_secret_id"] or ""), f"cloud:{did}:proxy")
        try:
            quota = json.loads(row["quota_json"] or "{}")
            if not isinstance(quota, dict):
                quota = {}
        except Exception:
            quota = {}
        cid = str(cred.get("client_id") or "")
        configured = bool(cid and cred.get("client_secret") and cred.get("refresh_token"))
        p_user = str(p_cred.get("user") or "")
        p_pass = str(p_cred.get("pass") or "")
        return {
            "id": did,
            "kind": str(row["kind"]),
            "name": str(row["name"]),
            "auth": {
                "kind": str(row["auth_kind"]),
                "configured": configured,
                "client_id_masked": mask_client_id(cid),
            },
            "proxy": {
                "type": str(row["proxy_type"] or "direct"),
                "host": str(row["proxy_host"] or ""),
                "port": int(row["proxy_port"] or 0),
                "user": p_user,
                "has_auth": bool(p_user or p_pass),
                "has_password": bool(p_pass),
            },
            "root_kind": str(row["root_kind"] or "my_drive"),
            "root_id": str(row["root_id"] or "root"),
            "email": str(row["account_email"] or ""),
            "quota": quota,
            "status": str(row["status"] or "unknown"),
            "last_error": str(row["last_error"] or ""),
            "rate": float(row["rate"] or 5.0),
            "enabled": bool(row["enabled"]),
            "created_at": int(row["created_at"] or 0),
            "updated_at": int(row["updated_at"] or 0),
        }

    def list_drives(self) -> list[dict[str, Any]]:
        cfg = self._cfg_getter()
        if not cfg.db_path.is_file():
            return []
        conn = self._conn(readonly=True)
        try:
            try:
                rows = conn.execute("SELECT * FROM cloud_drives ORDER BY id ASC").fetchall()
            except sqlite3.OperationalError:
                return []
            return [self._row_to_public(conn, r) for r in rows]
        finally:
            conn.close()

    def get_drive_public(self, drive_id: int) -> Optional[dict[str, Any]]:
        cfg = self._cfg_getter()
        if not cfg.db_path.is_file():
            return None
        conn = self._conn(readonly=True)
        try:
            row = conn.execute("SELECT * FROM cloud_drives WHERE id = ?", (int(drive_id),)).fetchone()
            return self._row_to_public(conn, row) if row is not None else None
        finally:
            conn.close()

    def get_drive_runtime(self, drive_id: int) -> DriveRuntimeConfig:
        conn = self._conn(readonly=True)
        try:
            row = conn.execute("SELECT * FROM cloud_drives WHERE id = ?", (int(drive_id),)).fetchone()
            if row is None:
                raise CloudRegistryError(f"未找到云盘配置 (id={drive_id})", status=404)
            did = int(row["id"])
            cred = self._unseal_json(conn, str(row["cred_secret_id"] or ""), f"cloud:{did}:cred")
            p_cred = self._unseal_json(conn, str(row["proxy_secret_id"] or ""), f"cloud:{did}:proxy")
            try:
                quota = json.loads(row["quota_json"] or "{}")
                if not isinstance(quota, dict):
                    quota = {}
            except Exception:
                quota = {}
            spec = ProxySpec(
                type=str(row["proxy_type"] or "direct"),
                host=str(row["proxy_host"] or ""),
                port=int(row["proxy_port"] or 0),
                user=str(p_cred.get("user") or ""),
                password=str(p_cred.get("pass") or ""),
            ).validate()
            return DriveRuntimeConfig(
                id=did,
                kind=str(row["kind"]),
                name=str(row["name"]),
                auth_kind=str(row["auth_kind"]),
                client_id=str(cred.get("client_id") or ""),
                client_secret=str(cred.get("client_secret") or ""),
                refresh_token=str(cred.get("refresh_token") or ""),
                proxy=spec,
                root_kind=str(row["root_kind"] or "my_drive"),
                root_id=str(row["root_id"] or "root"),
                account_email=str(row["account_email"] or ""),
                quota=quota,
                status=str(row["status"] or "unknown"),
                last_error=str(row["last_error"] or ""),
                rate=float(row["rate"] or 5.0),
                enabled=bool(row["enabled"]),
            )
        finally:
            conn.close()

    def _extract_proxy_from_payload(
        self,
        raw_proxy: Any,
        existing: Optional[ProxySpec] = None,
    ) -> ProxySpec:
        if not isinstance(raw_proxy, Mapping):
            return existing if existing is not None else ProxySpec().validate()
        ptype = str(raw_proxy.get("type") if raw_proxy.get("type") is not None else (existing.type if existing else "direct")).strip().lower()
        if ptype == "direct":
            return ProxySpec(type="direct").validate()
        host = str(raw_proxy.get("host") if raw_proxy.get("host") is not None else (existing.host if existing else "")).strip()
        port_raw = raw_proxy.get("port") if raw_proxy.get("port") is not None else (existing.port if existing else 0)
        try:
            port = int(port_raw)
        except (TypeError, ValueError) as exc:
            raise CloudRegistryError(f"代理端口格式非法: {port_raw!r}") from exc

        # 用户名/密码规则：未传或 password=="" 保留原密码；显式传 null 清除；传新字符串则更新
        if "user" in raw_proxy:
            u_val = raw_proxy.get("user")
            user = "" if u_val is None else str(u_val)
        else:
            user = existing.user if existing else ""

        if "password" in raw_proxy:
            p_val = raw_proxy.get("password")
            if p_val is None:
                password = ""
            elif str(p_val) == "":
                password = existing.password if (existing and not (raw_proxy.get("clear_auth"))) else ""
            else:
                password = str(p_val)
        else:
            password = existing.password if existing else ""

        if raw_proxy.get("clear_auth"):
            user = ""
            password = ""

        try:
            return ProxySpec(type=ptype, host=host, port=port, user=user, password=password).validate()
        except ProxyError as exc:
            raise CloudRegistryError(str(exc), status=400) from exc

    def _extract_oauth_cred(
        self,
        raw_auth: Any,
        *,
        existing: Optional[dict[str, Any]] = None,
        require_complete: bool = True,
    ) -> tuple[dict[str, str], dict[str, str]]:
        """解析并校验 OAuth 凭据（支持直接填写或 rclone_conf 自动解析），返回 (cred_dict, extra_hints)。"""
        auth = raw_auth if isinstance(raw_auth, Mapping) else {}
        extra: dict[str, str] = {}
        parsed_rclone: dict[str, Any] = {}
        rclone_txt = str(auth.get("rclone_conf") or "").strip()
        if rclone_txt:
            items = parse_rclone_conf(rclone_txt)
            parsed_rclone = items[0]
            if parsed_rclone.get("root_kind"):
                extra["root_kind"] = str(parsed_rclone["root_kind"])
                extra["root_id"] = str(parsed_rclone.get("root_id") or "root")
            if parsed_rclone.get("name"):
                extra["name"] = str(parsed_rclone["name"])

        base = dict(existing or {})

        def _pick(key: str) -> str:
            val = auth.get(key)
            if val is not None and str(val).strip():
                return str(val).strip()
            if parsed_rclone.get(key):
                return str(parsed_rclone[key]).strip()
            return str(base.get(key) or "").strip()

        cid = _pick("client_id")
        csec = _pick("client_secret")
        rtok = _pick("refresh_token")

        if require_complete:
            if not cid or not csec:
                raise CloudRegistryError("请提供完整的 Google OAuth client_id 与 client_secret")
            if not rtok:
                raise CloudRegistryError("请提供 refresh_token（可直接粘贴或使用网页授权获取）")
        return {"client_id": cid, "client_secret": csec, "refresh_token": rtok}, extra

    def create_gdrive(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        auth_raw = payload.get("auth") if isinstance(payload.get("auth"), Mapping) else payload
        cred, hints = self._extract_oauth_cred(auth_raw, require_complete=True)
        name = _validate_drive_name(payload.get("name") or hints.get("name") or "Google Drive")
        proxy = self._extract_proxy_from_payload(payload.get("proxy"))
        root_kind = str(payload.get("root_kind") or hints.get("root_kind") or "my_drive").strip()
        if root_kind not in ("my_drive", "shared_drive", "folder", "shared_with_me", "starred"):
            root_kind = "my_drive"
        root_id = str(payload.get("root_id") or hints.get("root_id") or "root").strip() or "root"
        try:
            rate = max(0.5, min(20.0, float(payload.get("rate") or 5.0)))
        except (TypeError, ValueError):
            rate = 5.0

        email = str(payload.get("email") or "").strip()
        quota = payload.get("quota") if isinstance(payload.get("quota"), Mapping) else {}
        status = str(payload.get("status") or ("ok" if email else "unknown")).strip()
        now = int(time.time())

        vault = self._get_vault()
        conn = self._conn(readonly=False)
        try:
            try:
                with transaction(conn):
                    cur = conn.execute(
                        "INSERT INTO cloud_drives(kind, name, auth_kind, cred_secret_id, proxy_type, proxy_host, proxy_port, "
                        "proxy_secret_id, root_kind, root_id, account_email, quota_json, status, last_error, rate, enabled, created_at, updated_at) "
                        "VALUES ('gdrive', ?, 'oauth', '', ?, ?, ?, '', ?, ?, ?, ?, ?, '', ?, 1, ?, ?)",
                        (
                            name,
                            proxy.type,
                            proxy.host,
                            proxy.port,
                            root_kind,
                            root_id,
                            email,
                            json.dumps(quota, ensure_ascii=False),
                            status,
                            rate,
                            now,
                            now,
                        ),
                    )
                    did = int(cur.lastrowid)
            except sqlite3.IntegrityError as exc:
                raise CloudRegistryError(f"云盘名称 {name!r} 已存在，请换一个名称", status=409) from exc

            cred_sid = vault.seal_server(
                conn,
                json.dumps(cred, ensure_ascii=False),
                aad=f"cloud:{did}:cred",
            )
            proxy_sid = ""
            if proxy.has_auth:
                proxy_sid = vault.seal_server(
                    conn,
                    json.dumps({"user": proxy.user, "pass": proxy.password}, ensure_ascii=False),
                    aad=f"cloud:{did}:proxy",
                )
            with transaction(conn):
                conn.execute(
                    "UPDATE cloud_drives SET cred_secret_id = ?, proxy_secret_id = ? WHERE id = ?",
                    (cred_sid, proxy_sid, did),
                )
            row = conn.execute("SELECT * FROM cloud_drives WHERE id = ?", (did,)).fetchone()
            assert row is not None
            return self._row_to_public(conn, row)
        finally:
            conn.close()

    def update_drive(self, drive_id: int, payload: Mapping[str, Any]) -> dict[str, Any]:
        did = int(drive_id)
        vault = self._get_vault()
        conn = self._conn(readonly=False)
        try:
            row = conn.execute("SELECT * FROM cloud_drives WHERE id = ?", (did,)).fetchone()
            if row is None:
                raise CloudRegistryError(f"未找到云盘 (id={did})", status=404)

            old_cred = self._unseal_json(conn, str(row["cred_secret_id"] or ""), f"cloud:{did}:cred")
            old_p_cred = self._unseal_json(conn, str(row["proxy_secret_id"] or ""), f"cloud:{did}:proxy")
            old_proxy = ProxySpec(
                type=str(row["proxy_type"] or "direct"),
                host=str(row["proxy_host"] or ""),
                port=int(row["proxy_port"] or 0),
                user=str(old_p_cred.get("user") or ""),
                password=str(old_p_cred.get("pass") or ""),
            )

            name = _validate_drive_name(payload["name"]) if "name" in payload else str(row["name"])
            root_kind = str(payload.get("root_kind") or row["root_kind"] or "my_drive").strip()
            if root_kind not in ("my_drive", "shared_drive", "folder", "shared_with_me", "starred"):
                root_kind = "my_drive"
            root_id = str(payload.get("root_id") if "root_id" in payload else row["root_id"]).strip() or "root"
            rate = float(row["rate"] or 5.0)
            if "rate" in payload and payload["rate"] is not None:
                try:
                    rate = max(0.5, min(20.0, float(payload["rate"])))
                except (TypeError, ValueError):
                    pass
            enabled = int(bool(payload["enabled"])) if "enabled" in payload else int(row["enabled"])

            new_proxy = self._extract_proxy_from_payload(payload.get("proxy"), existing=old_proxy) if "proxy" in payload else old_proxy

            cred_sid = str(row["cred_secret_id"] or "")
            if "auth" in payload and isinstance(payload["auth"], Mapping):
                auth_p = payload["auth"]
                if any(auth_p.get(k) for k in ("client_id", "client_secret", "refresh_token", "rclone_conf")):
                    new_cred, _ = self._extract_oauth_cred(auth_p, existing=old_cred, require_complete=True)
                    cred_sid = vault.seal_server(
                        conn,
                        json.dumps(new_cred, ensure_ascii=False),
                        aad=f"cloud:{did}:cred",
                        secret_id=cred_sid or None,
                    )

            proxy_sid = str(row["proxy_secret_id"] or "")
            if new_proxy.type == "direct" or not new_proxy.has_auth:
                if proxy_sid:
                    vault.shred(conn, proxy_sid)
                    proxy_sid = ""
            elif "proxy" in payload:
                proxy_sid = vault.seal_server(
                    conn,
                    json.dumps({"user": new_proxy.user, "pass": new_proxy.password}, ensure_ascii=False),
                    aad=f"cloud:{did}:proxy",
                    secret_id=proxy_sid or None,
                )

            now = int(time.time())
            try:
                with transaction(conn):
                    conn.execute(
                        "UPDATE cloud_drives SET name=?, cred_secret_id=?, proxy_type=?, proxy_host=?, proxy_port=?, "
                        "proxy_secret_id=?, root_kind=?, root_id=?, rate=?, enabled=?, updated_at=? WHERE id=?",
                        (
                            name,
                            cred_sid,
                            new_proxy.type,
                            new_proxy.host,
                            new_proxy.port,
                            proxy_sid,
                            root_kind,
                            root_id,
                            rate,
                            enabled,
                            now,
                            did,
                        ),
                    )
            except sqlite3.IntegrityError as exc:
                raise CloudRegistryError(f"云盘名称 {name!r} 已被占用", status=409) from exc

            new_row = conn.execute("SELECT * FROM cloud_drives WHERE id = ?", (did,)).fetchone()
            assert new_row is not None
            return self._row_to_public(conn, new_row)
        finally:
            conn.close()

    def delete_drive(self, drive_id: int) -> bool:
        did = int(drive_id)
        vault = self._get_vault()
        conn = self._conn(readonly=False)
        try:
            row = conn.execute("SELECT cred_secret_id, proxy_secret_id FROM cloud_drives WHERE id = ?", (did,)).fetchone()
            if row is None:
                return False
            # 检查是否有运行中的秒传任务占用该盘
            active = conn.execute(
                "SELECT id FROM rapid_jobs WHERE drive_id = ? AND state IN ('queued','scanning','running','waiting_sync','cancelling') LIMIT 1",
                (did,),
            ).fetchone()
            if active is not None:
                raise CloudRegistryError(f"当前有进行中的秒传任务 (#{active['id']}) 正在使用该云盘，请先终止任务后再移除", status=409)

            cred_sid = str(row["cred_secret_id"] or "")
            proxy_sid = str(row["proxy_secret_id"] or "")
            with transaction(conn):
                conn.execute("DELETE FROM cloud_drives WHERE id = ?", (did,))
            if cred_sid:
                vault.shred(conn, cred_sid)
            if proxy_sid:
                vault.shred(conn, proxy_sid)
            return True
        finally:
            conn.close()

    def update_status(
        self,
        drive_id: int,
        *,
        status: str,
        last_error: str = "",
        email: Optional[str] = None,
        quota: Optional[Mapping[str, Any]] = None,
    ) -> None:
        conn = self._conn(readonly=False)
        try:
            sets = ["status = ?", "last_error = ?", "updated_at = ?"]
            vals: list[Any] = [str(status), str(last_error or "")[:400], int(time.time())]
            if email is not None:
                sets.append("account_email = ?")
                vals.append(str(email).strip())
            if quota is not None:
                sets.append("quota_json = ?")
                vals.append(json.dumps(dict(quota), ensure_ascii=False))
            vals.append(int(drive_id))
            with transaction(conn):
                conn.execute(f"UPDATE cloud_drives SET {', '.join(sets)} WHERE id = ?", vals)
        finally:
            conn.close()

    def update_refresh_token(self, drive_id: int, new_refresh_token: str) -> None:
        tok = str(new_refresh_token or "").strip()
        if not tok:
            return
        did = int(drive_id)
        vault = self._get_vault()
        conn = self._conn(readonly=False)
        try:
            row = conn.execute("SELECT cred_secret_id FROM cloud_drives WHERE id = ?", (did,)).fetchone()
            if row is None:
                return
            sid = str(row["cred_secret_id"] or "")
            old = self._unseal_json(conn, sid, f"cloud:{did}:cred")
            if not old or old.get("refresh_token") == tok:
                return
            old["refresh_token"] = tok
            new_sid = vault.seal_server(
                conn,
                json.dumps(old, ensure_ascii=False),
                aad=f"cloud:{did}:cred",
                secret_id=sid or None,
            )
            with transaction(conn):
                conn.execute(
                    "UPDATE cloud_drives SET cred_secret_id = ?, updated_at = ? WHERE id = ?",
                    (new_sid, int(time.time()), did),
                )
        finally:
            conn.close()

    def build_draft_runtime(self, payload: Mapping[str, Any]) -> DriveRuntimeConfig:
        """
        将未保存的表单草稿（或叠加现有 drive_id 的增量修改）组装为临时 DriveRuntimeConfig，专供「测试连接」使用。
        安全规则（P1-9）：仅当请求完全未携带草稿 auth/proxy 修改时才保留原 id 允许回写状态；
        凡带草稿凭据或代理修改的测试一律置 id=0，绝不污染已保存云盘状态、邮箱、配额或连接池。
        """
        drive_id_raw = payload.get("id") or payload.get("drive_id")
        base: Optional[DriveRuntimeConfig] = None
        if drive_id_raw is not None and str(drive_id_raw).strip():
            base = self.get_drive_runtime(int(drive_id_raw))

        base_cred = (
            {"client_id": base.client_id, "client_secret": base.client_secret, "refresh_token": base.refresh_token}
            if base is not None
            else {}
        )
        auth_raw = payload.get("auth") if isinstance(payload.get("auth"), Mapping) else {}
        has_auth_override = bool(
            auth_raw and any(auth_raw.get(k) for k in ("client_id", "client_secret", "refresh_token", "rclone_conf"))
        )
        if has_auth_override:
            cred, _ = self._extract_oauth_cred(auth_raw, existing=base_cred, require_complete=True)
        elif base is not None:
            cred = base_cred
        else:
            cred, _ = self._extract_oauth_cred(payload, existing=None, require_complete=True)

        proxy = (
            self._extract_proxy_from_payload(payload.get("proxy"), existing=base.proxy if base else None)
            if "proxy" in payload
            else (base.proxy if base else ProxySpec().validate())
        )
        proxy_changed = (base is None) or (proxy != base.proxy)
        cred_changed = (base is None) or (cred != base_cred)
        effective_id = base.id if (base is not None and not proxy_changed and not cred_changed) else 0
        return DriveRuntimeConfig(
            id=effective_id,
            kind="gdrive",
            name=str(payload.get("name") or (base.name if base else "Google Drive")),
            auth_kind="oauth",
            client_id=cred["client_id"],
            client_secret=cred["client_secret"],
            refresh_token=cred["refresh_token"],
            proxy=proxy,
            root_kind=str(payload.get("root_kind") or (base.root_kind if base else "my_drive")),
            root_id=str(payload.get("root_id") or (base.root_id if base else "root")),
            account_email=base.account_email if base else "",
            quota=dict(base.quota) if base else {},
            status=base.status if base else "unknown",
            last_error="",
            rate=float(payload.get("rate") or (base.rate if base else 5.0)),
            enabled=True,
        )


__all__ = [
    "CloudRegistry",
    "CloudRegistryError",
    "DriveRuntimeConfig",
    "mask_client_id",
    "parse_rclone_conf",
]
