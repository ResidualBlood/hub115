# -*- coding: utf-8 -*-
"""
hub115 配置迁移导出器（exporter.py）：
  - 直接通过 ConfigStore.read_raw() 读取完整配置（保留隐藏字段与未知字段），合并 telegram_chats.json 升级群 ID；
  - 逐表导出 SQLite 配置表并严格通过 Vault 解封（任何密文解密失败均明确报错列出条目，绝不静默丢弃）；
  - 支持两种输出：完整加密迁移载荷（redact=False）与严格白名单脱敏 JSON（redact=True）。
"""

from __future__ import annotations

import copy
import json
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from api115 import parse_cookie_meta

from .. import __version__ as APP_VERSION
from ..backup.endpoints import extract_rule_endpoints
from ..core.config import HubConfig
from ..core.db import SCHEMA_VERSION, connect
from ..sync.remote import _peek_cookie_uid
from ..tidy.settings import get_tidy_paths
from ..vault import Vault, VaultDecryptError
from ..web.config_store import ConfigStore
from .remap import current_os_family
from .schema import (
    MODULE_META,
    MODULE_ORDER,
    PAYLOAD_SCHEMA_VERSION,
    REDACT_CONFIG_WHITELIST,
    normalize_modules,
    redact_url_userinfo,
)


class ExportDecryptError(RuntimeError):
    """导出时存在无法解封的 Vault 凭据（列出全部失败条目）。"""

    def __init__(self, items: Sequence[dict[str, str]]):
        self.items = [dict(x) for x in items]
        summary = "；".join(f"{x.get('scope')}:{x.get('name')} ({x.get('error')})" for x in self.items[:5])
        if len(self.items) > 5:
            summary += f" 等共 {len(self.items)} 项"
        super().__init__(f"存在 {len(self.items)} 项加密凭据无法解密，已中止导出以免生成残缺迁移包：{summary}")


def _mask_uid(uid: str) -> str:
    s = str(uid or "").strip()
    if len(s) <= 4:
        return "****" if s else ""
    return f"{s[:2]}***{s[-4:]}"


def _read_text_if_file(p: Optional[Path]) -> str:
    if p is None or not p.is_file():
        return ""
    try:
        return p.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _resolve_master_auth_cookie_path(cfg: HubConfig, raw_cfg: Mapping[str, Any]) -> tuple[Optional[Path], bool]:
    """
    解析续登母 Cookie 路径及显式禁用标志：
    返回 (path_or_none, explicitly_disabled)。
    """
    acc = raw_cfg.get("account") if isinstance(raw_cfg.get("account"), Mapping) else {}
    raw_auth = acc.get("auth_cookie_path", None)
    if raw_auth is False:
        return None, True
    if isinstance(cfg.account.auth_cookie_path, str) and cfg.account.auth_cookie_path.strip():
        return Path(cfg.account.auth_cookie_path), False
    # 兼容：auth_cookie_path 为空时，面板默认将其保存在工作 Cookie 同目录下
    ck_p = str(cfg.account.cookie_path or "").strip()
    if ck_p:
        cand = Path(ck_p).with_name("auth-cookie-115.txt")
        if cand.is_file():
            return cand, False
    return None, False


def _merge_telegram_upgraded_chats(cfg: HubConfig, tg_raw: Mapping[str, Any]) -> dict[str, Any]:
    """将 telegram_chats.json 中记录的超级群迁移新 ID 合并进导出 targets。"""
    out = copy.deepcopy(dict(tg_raw))
    chats_file = cfg.db_path.parent / "telegram_chats.json"
    if not chats_file.is_file():
        return out
    try:
        raw_map = json.loads(chats_file.read_text(encoding="utf-8"))
    except Exception:
        return out
    if not isinstance(raw_map, Mapping) or not raw_map:
        return out
    targets = out.get("targets")
    if isinstance(targets, list):
        new_targets: list[Any] = []
        for t in targets:
            if isinstance(t, Mapping):
                nt = dict(t)
                cid = str(nt.get("chat_id") or "").strip()
                if cid and cid in raw_map and str(raw_map[cid] or "").strip():
                    nt["chat_id"] = str(raw_map[cid]).strip()
                new_targets.append(nt)
            else:
                ts = str(t or "").strip()
                new_targets.append(str(raw_map.get(ts, t)))
        out["targets"] = new_targets
    return out


def _unseal_json_strict(
    vault: Vault,
    conn: sqlite3.Connection,
    secret_id: str,
    *,
    expected_aad: str,
    scope: str,
    name: str,
    errors: list[dict[str, str]],
) -> dict[str, Any]:
    sid = str(secret_id or "").strip()
    if not sid:
        return {}
    try:
        raw = vault.unseal_server(conn, sid, expected_aad=expected_aad)
        obj = json.loads(raw)
        if not isinstance(obj, Mapping):
            raise ValueError("凭据内容非 JSON 对象")
        return dict(obj)
    except Exception as exc:
        errors.append({"scope": scope, "name": name, "error": str(exc)[:180]})
        return {}


def _unseal_str_strict(
    vault: Vault,
    conn: sqlite3.Connection,
    secret_id: str,
    *,
    expected_aad: str,
    scope: str,
    name: str,
    errors: list[dict[str, str]],
) -> str:
    sid = str(secret_id or "").strip()
    if not sid:
        return ""
    try:
        return vault.unseal_server(conn, sid, expected_aad=expected_aad)
    except Exception as exc:
        errors.append({"scope": scope, "name": name, "error": str(exc)[:180]})
        return ""


def _safe_table_rows(conn: sqlite3.Connection, sql: str) -> list[dict[str, Any]]:
    try:
        return [dict(r) for r in conn.execute(sql).fetchall()]
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return []
        raise


def _export_tables(
    cfg: HubConfig,
    vault: Vault,
    conn: sqlite3.Connection,
    mod_set: set[str],
    *,
    redact: bool,
    errors: list[dict[str, str]],
) -> dict[str, list[dict[str, Any]]]:
    tables: dict[str, list[dict[str, Any]]] = {}

    if "cloud_drives" in mod_set:
        out_gd: list[dict[str, Any]] = []
        for r in _safe_table_rows(conn, "SELECT * FROM cloud_drives ORDER BY id ASC"):
            did = int(r["id"])
            nm = str(r.get("name") or f"GD #{did}")
            item: dict[str, Any] = {
                "id": did,
                "kind": str(r.get("kind") or "gdrive"),
                "name": nm,
                "auth_kind": str(r.get("auth_kind") or "oauth"),
                "proxy_type": str(r.get("proxy_type") or "direct"),
                "proxy_host": str(r.get("proxy_host") or ""),
                "proxy_port": int(r.get("proxy_port") or 0),
                "root_kind": str(r.get("root_kind") or "my_drive"),
                "root_id": str(r.get("root_id") or "root"),
                "account_email": "" if redact else str(r.get("account_email") or ""),
                "rate": float(r.get("rate") or 5.0),
                "enabled": bool(int(r.get("enabled") if r.get("enabled") is not None else 1)),
            }
            if not redact:
                item["cred"] = _unseal_json_strict(
                    vault,
                    conn,
                    str(r.get("cred_secret_id") or ""),
                    expected_aad=f"cloud:{did}:cred",
                    scope="cloud_drives",
                    name=nm,
                    errors=errors,
                )
                psid = str(r.get("proxy_secret_id") or "").strip()
                item["proxy_cred"] = (
                    _unseal_json_strict(
                        vault,
                        conn,
                        psid,
                        expected_aad=f"cloud:{did}:proxy",
                        scope="cloud_drives(proxy)",
                        name=nm,
                        errors=errors,
                    )
                    if psid
                    else {}
                )
            else:
                item["has_cred"] = bool(str(r.get("cred_secret_id") or "").strip())
                item["has_proxy_auth"] = bool(str(r.get("proxy_secret_id") or "").strip())
            out_gd.append(item)
        tables["cloud_drives"] = out_gd

    if "p115_accounts" in mod_set:
        out_p115: list[dict[str, Any]] = []
        for r in _safe_table_rows(conn, "SELECT * FROM p115_accounts ORDER BY id ASC"):
            aid = int(r["id"])
            nm = str(r.get("name") or f"115 #{aid}")
            item = {
                "id": aid,
                "name": nm,
                "uid": "" if redact else str(r.get("uid") or ""),
                "user_name": "" if redact else str(r.get("user_name") or ""),
                "vip_label": str(r.get("vip_label") or ""),
                "rate": float(r.get("rate") or 2.0),
                "enabled": bool(int(r.get("enabled") if r.get("enabled") is not None else 1)),
            }
            if not redact:
                cred = _unseal_json_strict(
                    vault,
                    conn,
                    str(r.get("cred_secret_id") or ""),
                    expected_aad=f"p115:{aid}:cred",
                    scope="p115_accounts",
                    name=nm,
                    errors=errors,
                )
                item["cookie"] = str(cred.get("cookie") or "")
                if not item["uid"] and item["cookie"]:
                    item["uid"] = parse_cookie_meta(item["cookie"])[0] or ""
            else:
                item["has_cred"] = bool(str(r.get("cred_secret_id") or "").strip())
            out_p115.append(item)
        tables["p115_accounts"] = out_p115

    if "storage_mounts" in mod_set:
        out_mt: list[dict[str, Any]] = []
        for r in _safe_table_rows(conn, "SELECT * FROM storage_mounts ORDER BY id ASC"):
            mid = int(r["id"])
            nm = str(r.get("name") or f"挂载 #{mid}")
            try:
                opts_obj = json.loads(str(r.get("options_json") or "{}"))
                if not isinstance(opts_obj, dict):
                    opts_obj = {}
            except Exception:
                opts_obj = {}
            if redact:
                opts_clean = {
                    k: v for k, v in opts_obj.items() if k in ("read_only", "domain", "timeout", "passive")
                }
            else:
                opts_clean = opts_obj
            item = {
                "id": mid,
                "kind": str(r.get("kind") or "local"),
                "name": nm,
                "host": str(r.get("host") or ""),
                "port": int(r.get("port") or 0),
                "share": str(r.get("share") or ""),
                "root_path": str(r.get("root_path") or "/"),
                "auth_kind": str(r.get("auth_kind") or "none"),
                "options": opts_clean,
                "enabled": bool(int(r.get("enabled") if r.get("enabled") is not None else 1)),
            }
            if not redact:
                csid = str(r.get("cred_secret_id") or "").strip()
                item["cred"] = (
                    _unseal_json_strict(
                        vault,
                        conn,
                        csid,
                        expected_aad=f"mount:{mid}:cred",
                        scope="storage_mounts",
                        name=nm,
                        errors=errors,
                    )
                    if csid
                    else {}
                )
            else:
                item["has_cred"] = bool(str(r.get("cred_secret_id") or "").strip())
            out_mt.append(item)
        tables["storage_mounts"] = out_mt

    if "backup_rules" in mod_set:
        out_br: list[dict[str, Any]] = []
        for r in _safe_table_rows(conn, "SELECT * FROM backup_rules ORDER BY id ASC"):
            try:
                opts_obj = json.loads(str(r.get("options_json") or "{}"))
                if not isinstance(opts_obj, dict):
                    opts_obj = {}
            except Exception:
                opts_obj = {}
            try:
                flt_obj = json.loads(str(r.get("filter_json") or "{}"))
                if not isinstance(flt_obj, dict):
                    flt_obj = {}
            except Exception:
                flt_obj = {}
            try:
                src_list = json.loads(str(r.get("src_json") or "[]"))
                if not isinstance(src_list, list):
                    src_list = []
            except Exception:
                src_list = []
            rule_view = dict(r)
            rule_view["options"] = opts_obj
            rule_view["src"] = src_list
            try:
                src_ep, dst_ep = extract_rule_endpoints(rule_view)
            except Exception:
                src_ep = opts_obj.get("src_endpoint") if isinstance(opts_obj.get("src_endpoint"), Mapping) else {}
                dst_ep = opts_obj.get("dst_endpoint") if isinstance(opts_obj.get("dst_endpoint"), Mapping) else {}
            opts_out = {
                "clean_empty_dirs": bool(opts_obj.get("clean_empty_dirs", True)),
                "concurrency": int(opts_obj.get("concurrency") or 4),
                "skip_if_running": bool(opts_obj.get("skip_if_running", True)),
                "src_endpoint": dict(src_ep),
                "dst_endpoint": dict(dst_ep),
            }
            out_br.append(
                {
                    "id": int(r["id"]),
                    "name": str(r.get("name") or ""),
                    "enabled": bool(int(r.get("enabled") if r.get("enabled") is not None else 1)),
                    "drive_id": r.get("drive_id"),
                    "drive_name": str(r.get("drive_name") or ""),
                    "src_path": str(r.get("src_path") or ""),
                    "dst_cid": str(r.get("dst_cid") or "0"),
                    "dst_path": str(r.get("dst_path") or "/"),
                    "transfer_mode": str(r.get("transfer_mode") or "rapid_then_upload"),
                    "sync_mode": str(r.get("sync_mode") or "copy"),
                    "conflict": str(r.get("conflict") or "replace"),
                    "dir_mode": str(r.get("dir_mode") or "contents"),
                    "filters": flt_obj,
                    "schedule_kind": str(r.get("schedule_kind") or "manual"),
                    "cron": str(r.get("cron") or ""),
                    "interval_min": int(r.get("interval_min") or 60),
                    "options": opts_out,
                }
            )
        tables["backup_rules"] = out_br

    if "drive_prefs" in mod_set:
        tables["dir_cache_policies"] = [
            {
                "provider": str(r.get("provider") or ""),
                "folder_id": str(r.get("folder_id") or ""),
                "ttl_sec": int(r.get("ttl_sec") or 0),
            }
            for r in _safe_table_rows(
                conn, "SELECT provider, folder_id, ttl_sec FROM dir_cache_policies ORDER BY provider, folder_id"
            )
        ]
        pins_out: list[dict[str, Any]] = []
        for r in _safe_table_rows(conn, "SELECT * FROM drive_pins ORDER BY sort_order ASC, id ASC"):
            try:
                p_list = json.loads(str(r.get("path_json") or "[]"))
                if not isinstance(p_list, list):
                    p_list = []
            except Exception:
                p_list = []
            pins_out.append(
                {
                    "provider": str(r.get("provider") or ""),
                    "drive_id": int(r.get("drive_id") or 0),
                    "corpus": str(r.get("corpus") or ""),
                    "shared_drive_id": str(r.get("shared_drive_id") or ""),
                    "folder_id": str(r.get("folder_id") or ""),
                    "name": str(r.get("name") or ""),
                    "path": p_list,
                    "sort_order": int(r.get("sort_order") or 0),
                }
            )
        tables["drive_pins"] = pins_out

    if "playback" in mod_set:
        out_acc: list[dict[str, Any]] = []
        for r in _safe_table_rows(conn, "SELECT * FROM accounts ORDER BY id ASC"):
            aid = int(r["id"])
            kind = str(r.get("kind") or "pool")
            nm = str(r.get("name") or f"账号 #{aid}")
            st_cur = str(r.get("state") or "active")
            # 仅保留 auth_failed / disabled，重置 cooldown / full 等临时状态
            st_exp = st_cur if st_cur in ("auth_failed", "disabled") else "active"
            item = {
                "id": aid,
                "kind": kind,
                "name": nm,
                "owner_emby_user_id": r.get("owner_emby_user_id"),
                "uid_masked": "" if redact else str(r.get("uid_masked") or ""),
                "uid_hash": "" if redact else str(r.get("uid_hash") or ""),
                "login_app": str(r.get("login_app") or ""),
                "cache_dir_path": str(r.get("cache_dir_path") or "/hub115_cache"),
                "cache_dir_cid": str(r.get("cache_dir_cid") or ""),
                "cache_quota_bytes": int(r.get("cache_quota_bytes") or 5497558138880),
                "max_concurrent": int(r.get("max_concurrent") or 5),
                "weight": int(r.get("weight") or 100),
                "rate": float(r.get("rate") or 2.5),
                "enabled": bool(int(r.get("enabled") if r.get("enabled") is not None else 1)),
                "state": st_exp,
            }
            if not redact:
                sid = str(r.get("secret_id") or "").strip()
                if kind == "user":
                    if sid:
                        try:
                            item["user_wrap"] = vault.export_user_wrap(conn, sid)
                        except Exception as exc:
                            errors.append({"scope": "accounts(user)", "name": nm, "error": str(exc)[:180]})
                    else:
                        item["user_wrap"] = None
                else:
                    uh = str(r.get("uid_hash") or "")
                    ck = _unseal_str_strict(
                        vault,
                        conn,
                        sid,
                        expected_aad=f"server:{kind}:{uh}",
                        scope=f"accounts({kind})",
                        name=nm,
                        errors=errors,
                    )
                    item["cookie"] = ck
                    item["uid"] = parse_cookie_meta(ck)[0] if ck else ""
            else:
                item["has_cred"] = bool(str(r.get("secret_id") or "").strip())
            out_acc.append(item)
        tables["accounts"] = out_acc

        tables["emby_users"] = [
            {
                "emby_user_id": "" if redact else str(r.get("emby_user_id") or ""),
                "name": str(r.get("name") or ""),
                "mode": str(r.get("mode") or "pool"),
                "assigned_account_id": r.get("assigned_account_id"),
                "max_streams": int(r.get("max_streams") or 3),
                "daily_transfer_limit": int(r.get("daily_transfer_limit") or 200),
                "allow_transcode": bool(int(r.get("allow_transcode") or 0)),
                "enabled": bool(int(r.get("enabled") if r.get("enabled") is not None else 1)),
                "expires_at": r.get("expires_at"),
                "note": str(r.get("note") or ""),
            }
            for r in _safe_table_rows(conn, "SELECT * FROM emby_users ORDER BY emby_user_id ASC")
        ]
        tables["ua_bans"] = [
            {
                "emby_user_id": "" if redact else str(r.get("emby_user_id") or ""),
                "ua_pattern": str(r.get("ua_pattern") or ""),
                "reason": str(r.get("reason") or ""),
            }
            for r in _safe_table_rows(conn, "SELECT emby_user_id, ua_pattern, reason FROM ua_bans ORDER BY id ASC")
        ]

    return tables


def _redact_section(raw_sec: Any, allowed: Sequence[str]) -> dict[str, Any]:
    if not isinstance(raw_sec, Mapping):
        return {}
    out: dict[str, Any] = {}
    for k in allowed:
        if k.endswith("_redacted"):
            orig_k = k[: -len("_redacted")]
            if orig_k in raw_sec:
                out[orig_k] = redact_url_userinfo(raw_sec.get(orig_k))
        elif k in raw_sec:
            out[k] = copy.deepcopy(raw_sec[k])
    return out


def _build_redacted_config(raw_cfg: Mapping[str, Any], mod_set: set[str]) -> dict[str, Any]:
    """严格白名单脱敏配置导出：未知字段、API Key、Token、URL 账号密码、Webhook URL 一律不导出。"""
    wl = REDACT_CONFIG_WHITELIST
    out: dict[str, Any] = {}
    if "sync_settings" in mod_set:
        if "base_url" in raw_cfg:
            out["base_url"] = redact_url_userinfo(raw_cfg.get("base_url"))
        for sec in ("account", "filters", "subtitles", "metadata", "safety", "emby", "life", "rapid", "backup", "mediainfo", "web"):
            if isinstance(raw_cfg.get(sec), Mapping):
                out[sec] = _redact_section(raw_cfg[sec], wl[sec])
        # 标注密钥是否已配置（布尔值，不泄露明文）
        if isinstance(raw_cfg.get("emby"), Mapping):
            out.setdefault("emby", {})["api_key_set"] = bool(str(raw_cfg["emby"].get("api_key") or "").strip())
    if "mappings" in mod_set:
        maps = []
        for m in raw_cfg.get("mappings") or []:
            if isinstance(m, Mapping):
                maps.append({k: copy.deepcopy(m[k]) for k in wl["mapping"] if k in m})
        out["mappings"] = maps
    if "tidy" in mod_set and isinstance(raw_cfg.get("tidy"), Mapping):
        td = _redact_section(raw_cfg["tidy"], wl["tidy"])
        td["tmdb_api_key_set"] = bool(str(raw_cfg["tidy"].get("tmdb_api_key") or "").strip())
        td["douban_api_key_set"] = bool(str(raw_cfg["tidy"].get("douban_api_key") or "").strip())
        if isinstance(raw_cfg["tidy"].get("metadb"), Mapping):
            td["metadb"] = _redact_section(raw_cfg["tidy"]["metadb"], wl["tidy_metadb"])
        if isinstance(raw_cfg["tidy"].get("defaults"), Mapping):
            td["defaults"] = _redact_section(raw_cfg["tidy"]["defaults"], wl["tidy_defaults"])
        if isinstance(raw_cfg["tidy"].get("merge"), Mapping):
            td["merge"] = _redact_section(raw_cfg["tidy"]["merge"], wl["tidy_merge"])
        out["tidy"] = td
    if "integrations" in mod_set:
        if isinstance(raw_cfg.get("webhook"), Mapping):
            wh = _redact_section(raw_cfg["webhook"], wl["webhook"])
            wh["url_set"] = bool(str(raw_cfg["webhook"].get("url") or "").strip())
            wh["header_value_set"] = bool(str(raw_cfg["webhook"].get("header_value") or "").strip())
            out["webhook"] = wh
        if isinstance(raw_cfg.get("emby_delete"), Mapping):
            ed = _redact_section(raw_cfg["emby_delete"], wl["emby_delete"])
            ed["token_set"] = bool(str(raw_cfg["emby_delete"].get("token") or "").strip())
            out["emby_delete"] = ed
        if isinstance(raw_cfg.get("telegram"), Mapping):
            tg = _redact_section(raw_cfg["telegram"], wl["telegram"])
            tg["bot_token_set"] = bool(str(raw_cfg["telegram"].get("bot_token") or "").strip())
            tg["targets_count"] = len(raw_cfg["telegram"].get("targets") or [])
            tg["users_count"] = len(raw_cfg["telegram"].get("users") or [])
            out["telegram"] = tg
    if "playback" in mod_set:
        if isinstance(raw_cfg.get("gateway"), Mapping):
            out["gateway"] = _redact_section(raw_cfg["gateway"], wl["gateway"])
        if isinstance(raw_cfg.get("proxy"), Mapping):
            px = _redact_section(raw_cfg["proxy"], wl["proxy"])
            px["emby_api_key_set"] = bool(str(raw_cfg["proxy"].get("emby_api_key") or "").strip())
            out["proxy"] = px
    return out


def _select_full_config(cfg: HubConfig, raw_cfg: Mapping[str, Any], mod_set: set[str]) -> dict[str, Any]:
    """按勾选模块提取完整原始配置（保留隐藏字段与未知字段）。"""
    out: dict[str, Any] = {}
    if "sync_settings" in mod_set:
        # 除明确划归其他模块的顶层键外，其余未知字段归入 sync_settings 随主配置保留
        reserved = {"mappings", "tidy", "webhook", "telegram", "emby_delete", "gateway", "proxy", "db_path", "log_dir"}
        for k, v in raw_cfg.items():
            if k in reserved:
                continue
            out[k] = copy.deepcopy(v)
        if isinstance(out.get("account"), dict):
            # 保留 auth_cookie_path=false 显式禁用语义，移除绝对路径
            auth_disabled = out["account"].get("auth_cookie_path") is False
            out["account"].pop("cookie_path", None)
            out["account"].pop("open_token_path", None)
            out["account"]["auth_cookie_path"] = False if auth_disabled else None
        if isinstance(out.get("web"), dict):
            out["web"].pop("host", None)
            out["web"].pop("port", None)
        if isinstance(out.get("mediainfo"), dict):
            out["mediainfo"].pop("bin", None)
        if isinstance(out.get("safety"), dict):
            out["safety"].pop("owner", None)
    if "mappings" in mod_set:
        out["mappings"] = copy.deepcopy(raw_cfg.get("mappings") or [])
    if "tidy" in mod_set and isinstance(raw_cfg.get("tidy"), Mapping):
        td = copy.deepcopy(dict(raw_cfg["tidy"]))
        if isinstance(td.get("metadb"), dict):
            for lk in ("mode", "external_path", "managed_file", "managed_fp_file"):
                td["metadb"].pop(lk, None)
        out["tidy"] = td
    if "integrations" in mod_set:
        if isinstance(raw_cfg.get("webhook"), Mapping):
            out["webhook"] = copy.deepcopy(dict(raw_cfg["webhook"]))
        if isinstance(raw_cfg.get("emby_delete"), Mapping):
            out["emby_delete"] = copy.deepcopy(dict(raw_cfg["emby_delete"]))
        if isinstance(raw_cfg.get("telegram"), Mapping):
            out["telegram"] = _merge_telegram_upgraded_chats(cfg, raw_cfg["telegram"])
    if "playback" in mod_set:
        if isinstance(raw_cfg.get("gateway"), Mapping):
            gw = copy.deepcopy(dict(raw_cfg["gateway"]))
            gw.pop("host", None)
            gw.pop("port", None)
            out["gateway"] = gw
        if isinstance(raw_cfg.get("proxy"), Mapping):
            px = copy.deepcopy(dict(raw_cfg["proxy"]))
            px.pop("host", None)
            px.pop("port", None)
            px.pop("vault_key_path", None)
            out["proxy"] = px
    return out


def build_payload(
    cfg: HubConfig,
    vault: Vault,
    modules: Optional[Sequence[str]] = None,
    *,
    redact: bool = False,
    include_open_token: bool = False,
    allow_decrypt_errors: bool = False,
) -> dict[str, Any]:
    """
    构建完整的配置迁移载荷字典。
    若 redact=False 且存在无法解密的 Vault 凭据，抛出 ExportDecryptError 列出全部问题条目。
    """
    mods = normalize_modules(modules)
    mod_set = set(mods)
    store = ConfigStore(cfg.config_path)
    raw_cfg = store.read_raw()

    config_part = _build_redacted_config(raw_cfg, mod_set) if redact else _select_full_config(cfg, raw_cfg, mod_set)

    credentials: dict[str, Any] = {}
    master_uid = _peek_cookie_uid(cfg.account.cookie_path) or ""
    if "master_cred" in mod_set and not redact:
        ck_txt = _read_text_if_file(Path(cfg.account.cookie_path) if cfg.account.cookie_path else None)
        auth_p, auth_disabled = _resolve_master_auth_cookie_path(cfg, raw_cfg)
        auth_txt = "" if auth_disabled else _read_text_if_file(auth_p)
        ot_txt = ""
        if include_open_token or not ck_txt:
            ot_txt = _read_text_if_file(Path(cfg.account.open_token_path) if cfg.account.open_token_path else None)
        if not master_uid and ck_txt:
            master_uid = parse_cookie_meta(ck_txt)[0] or ""
        credentials["master"] = {
            "uid": master_uid,
            "cookie": ck_txt,
            "auth_cookie": auth_txt,
            "auth_cookie_disabled": auth_disabled,
            "open_token_json": ot_txt,
        }

    files_part: dict[str, Any] = {}
    if "tidy" in mod_set:
        tp = get_tidy_paths(cfg)
        if tp.overrides_path.is_file():
            try:
                ov_obj = json.loads(tp.overrides_path.read_text(encoding="utf-8"))
                if isinstance(ov_obj, Mapping):
                    files_part["tidy_overrides"] = dict(ov_obj)
            except Exception:
                pass
    if "web_auth" in mod_set and not redact:
        wa_path = cfg.db_path.parent / "web_auth.json"
        if wa_path.is_file():
            try:
                wa_obj = json.loads(wa_path.read_text(encoding="utf-8"))
                if isinstance(wa_obj, Mapping) and str(wa_obj.get("password_hash") or "").strip():
                    # 仅迁移密码哈希，绝不迁移旧机签发会话的 secret
                    files_part["web_auth"] = {"password_hash": str(wa_obj["password_hash"])}
            except Exception:
                pass

    decrypt_errors: list[dict[str, str]] = []
    tables: dict[str, list[dict[str, Any]]] = {}
    if cfg.db_path.is_file():
        conn = connect(cfg.db_path, readonly=True)
        try:
            tables = _export_tables(cfg, vault, conn, mod_set, redact=redact, errors=decrypt_errors)
        finally:
            conn.close()

    if decrypt_errors and not redact and not allow_decrypt_errors:
        raise ExportDecryptError(decrypt_errors)

    counts = {
        "mappings": len(config_part.get("mappings") or []) if "mappings" in mod_set else 0,
        "schedules": len((config_part.get("web") or {}).get("schedules") or []) if "sync_settings" in mod_set else 0,
        "cloud_drives": len(tables.get("cloud_drives") or []),
        "p115_accounts": len(tables.get("p115_accounts") or []),
        "storage_mounts": len(tables.get("storage_mounts") or []),
        "backup_rules": len(tables.get("backup_rules") or []),
        "dir_cache_policies": len(tables.get("dir_cache_policies") or []),
        "drive_pins": len(tables.get("drive_pins") or []),
        "accounts": len(tables.get("accounts") or []),
        "emby_users": len(tables.get("emby_users") or []),
        "ua_bans": len(tables.get("ua_bans") or []),
        "has_master_cookie": bool((credentials.get("master") or {}).get("cookie")),
        "has_auth_cookie": bool((credentials.get("master") or {}).get("auth_cookie")),
        "has_open_token": bool((credentials.get("master") or {}).get("open_token_json")),
        "has_tidy_overrides": bool(files_part.get("tidy_overrides")),
        "has_web_auth": bool(files_part.get("web_auth")),
    }

    manifest: dict[str, Any] = {
        "payload_version": PAYLOAD_SCHEMA_VERSION,
        "app_version": APP_VERSION,
        "schema_version": SCHEMA_VERSION,
        "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source_os": current_os_family(),
        "redacted": bool(redact),
        "modules": mods,
        "master_uid": "" if redact else master_uid,
        "master_uid_masked": "" if redact else _mask_uid(master_uid),
        "counts": counts,
    }
    return {
        "manifest": manifest,
        "config": config_part,
        "credentials": credentials,
        "tables": tables,
        "files": files_part,
    }


def get_inventory(cfg: HubConfig, vault: Vault) -> dict[str, Any]:
    """返回本机可导出模块清单、各模块数量、无法解密的条目告警及是否为空白新机。"""
    store = ConfigStore(cfg.config_path)
    raw_cfg = store.read_raw()
    master_uid = _peek_cookie_uid(cfg.account.cookie_path) or ""
    ck_ok = bool(_read_text_if_file(Path(cfg.account.cookie_path) if cfg.account.cookie_path else None))
    auth_p, auth_disabled = _resolve_master_auth_cookie_path(cfg, raw_cfg)
    auth_ok = bool(not auth_disabled and _read_text_if_file(auth_p))
    tp = get_tidy_paths(cfg)
    wa_ok = (cfg.db_path.parent / "web_auth.json").is_file()

    decrypt_errors: list[dict[str, str]] = []
    tbl_counts: dict[str, int] = {
        "cloud_drives": 0,
        "p115_accounts": 0,
        "storage_mounts": 0,
        "backup_rules": 0,
        "dir_cache_policies": 0,
        "drive_pins": 0,
        "accounts": 0,
        "emby_users": 0,
        "ua_bans": 0,
    }
    if cfg.db_path.is_file():
        conn = connect(cfg.db_path, readonly=True)
        try:
            tables = _export_tables(
                cfg,
                vault,
                conn,
                {"cloud_drives", "p115_accounts", "storage_mounts", "backup_rules", "drive_prefs", "playback"},
                redact=False,
                errors=decrypt_errors,
            )
            for k in tbl_counts:
                tbl_counts[k] = len(tables.get(k) or [])
        finally:
            conn.close()

    maps_cnt = len(raw_cfg.get("mappings") or [])
    sched_cnt = len((raw_cfg.get("web") or {}).get("schedules") or [])
    ov_cnt = 0
    if tp.overrides_path.is_file():
        try:
            ov_obj = json.loads(tp.overrides_path.read_text(encoding="utf-8"))
            if isinstance(ov_obj, Mapping):
                ov_cnt = sum(len(v) for v in ov_obj.values() if isinstance(v, (list, dict)))
        except Exception:
            pass

    count_map = {
        "master_cred": 1 if ck_ok else 0,
        "mappings": maps_cnt,
        "sync_settings": sched_cnt,
        "tidy": ov_cnt,
        "integrations": sum(
            1
            for sec in ("telegram", "webhook", "emby_delete")
            if isinstance(raw_cfg.get(sec), Mapping) and raw_cfg[sec].get("enabled")
        ),
        "cloud_drives": tbl_counts["cloud_drives"],
        "p115_accounts": tbl_counts["p115_accounts"],
        "storage_mounts": tbl_counts["storage_mounts"],
        "backup_rules": tbl_counts["backup_rules"],
        "drive_prefs": tbl_counts["dir_cache_policies"] + tbl_counts["drive_pins"],
        "playback": tbl_counts["accounts"] + tbl_counts["emby_users"] + tbl_counts["ua_bans"],
        "web_auth": 1 if wa_ok else 0,
    }

    modules_info = []
    for k in MODULE_ORDER:
        spec = MODULE_META[k]
        modules_info.append(
            {
                "key": spec.key,
                "label": spec.label,
                "description": spec.description,
                "kind": spec.kind,
                "deps": list(spec.deps),
                "default_export": spec.default_export,
                "default_import": spec.default_import,
                "sensitive": spec.sensitive,
                "count": count_map.get(k, 0),
            }
        )

    is_fresh = (
        maps_cnt == 0
        and tbl_counts["cloud_drives"] == 0
        and tbl_counts["p115_accounts"] == 0
        and tbl_counts["storage_mounts"] == 0
        and tbl_counts["accounts"] == 0
    )
    return {
        "app_version": APP_VERSION,
        "schema_version": SCHEMA_VERSION,
        "os_family": current_os_family(),
        "master_uid_masked": _mask_uid(master_uid),
        "has_master_cookie": ck_ok,
        "has_auth_cookie": auth_ok,
        "is_fresh_machine": is_fresh,
        "modules": modules_info,
        "counts": {**tbl_counts, "mappings": maps_cnt, "schedules": sched_cnt, "tidy_overrides": ov_cnt},
        "decrypt_errors": decrypt_errors,
    }


__all__ = [
    "ExportDecryptError",
    "build_payload",
    "get_inventory",
]
