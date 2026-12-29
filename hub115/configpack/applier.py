# -*- coding: utf-8 -*-
"""
hub115 配置迁移单事务原子执行器与崩溃恢复（applier.py）：
  - 锁序：life_singleton_lock -> hub_write_lock；
  - 执行前校验 state_fingerprint 防并发漂移（不匹配抛 StateChangedError -> HTTP 409）；
  - 执行前自动生成本机 Vault 加密回滚快照（data/config_snapshots/）；
  - 写操作日志（config_transfer_journal.json）备份待替换文件；
  - 单 SQLite 事务写入全部表与 Vault 密文（SAVEPOINT 嵌套安全）、PRAGMA foreign_key_check、
    写入 config_imports 标记表（不升级 SCHEMA_VERSION）；
  - 事务提交前原子替换文件，出错时回滚事务并还原磁盘文件；恢复未完成时保留日志；
  - 重启前由 recover_pending() 检查提交标记自动收尾或重试恢复。
"""

from __future__ import annotations

import base64
import copy
import json
import secrets
import sqlite3
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from api115 import write_cookie_atomic, write_open_token_atomic

from ..backup.rules import _insert_rule_row, _update_rule_row, backup_rule_toggle
from ..core.config import ConfigError, HubConfig, _resolve_rel_path, load_config, resolve_config_path
from ..core.db import connect, transaction
from ..core.locks import WriteLockBusyError, acquire_lock_with_wait, hub_write_lock, life_singleton_lock
from ..tidy.settings import get_tidy_paths, save_overrides_rules
from ..vault import Vault
from ..web.config_store import ConfigStore
from ._files import write_atomic_0600 as _write_bytes_atomic_0600
from .planner import ImportPlan, compute_state_fingerprint
from .snapshots import create_snapshot

_CREATE_IMPORTS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS config_imports (
  id           TEXT PRIMARY KEY,
  applied_at   TEXT NOT NULL,
  summary_json TEXT NOT NULL DEFAULT '{}'
);
"""


class StateChangedError(RuntimeError):
    """自预演生成以来本机配置已发生变更，拒绝执行以防误覆盖（对应 HTTP 409）。"""


class ApplyFailedError(RuntimeError):
    """执行导入失败（已自动回滚数据库与磁盘文件）。"""


class RecoveryPendingError(RuntimeError):
    pass


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _mask_uid(uid: str) -> str:
    s = str(uid or "").strip()
    if len(s) <= 4:
        return "****" if s else ""
    return f"{s[:2]}***{s[-4:]}"


def _journal_path(db_path: Path) -> Path:
    return db_path.parent / "config_transfer_journal.json"


def _journal_exists(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise RecoveryPendingError(f"配置导入恢复未完成，无法检查恢复日志 {path}，请修复后重试") from exc
    return True


def _snapshot_files_for_journal(paths: list[Path]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    for p in paths:
        ps = str(p)
        if ps in seen:
            continue
        seen.add(ps)
        if p.is_file():
            raw = p.read_bytes()
            records.append({"path": ps, "existed": True, "content_b64": base64.b64encode(raw).decode("ascii")})
        else:
            records.append({"path": ps, "existed": False, "content_b64": ""})
    return records


def _restore_files_from_journal(records: list[Mapping[str, Any]]) -> bool:
    all_ok = True
    for rec in reversed(records):
        p = Path(rec["path"])
        try:
            if rec["existed"]:
                raw = base64.b64decode(rec["content_b64"])
                _write_bytes_atomic_0600(p, raw)
            else:
                p.unlink(missing_ok=True)
        except OSError:
            all_ok = False
    return all_ok


def _read_recovery_journal(path: Path) -> tuple[str, list[dict[str, Any]]]:
    try:
        job = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(job, dict) or job.get("state") != "applying":
            raise ValueError("invalid journal state")
        import_id, files = job.get("import_id"), job.get("files")
        if not isinstance(import_id, str) or not import_id.strip() or not isinstance(files, list):
            raise ValueError("invalid journal metadata")
        for rec in files:
            if (
                not isinstance(rec, dict)
                or not isinstance(rec.get("path"), str)
                or not rec["path"]
                or "\x00" in rec["path"]
                or not isinstance(rec.get("existed"), bool)
                or not isinstance(rec.get("content_b64"), str)
                or (not rec["existed"] and rec["content_b64"])
            ):
                raise ValueError("invalid journal file record")
            base64.b64decode(rec["content_b64"], validate=True)
    except OSError as exc:
        raise RecoveryPendingError(f"配置导入恢复未完成，无法读取恢复日志 {path}，请修复后重试") from exc
    except ValueError as exc:
        raise RecoveryPendingError(f"配置导入恢复未完成，恢复日志 {path} 已损坏，请修复后重试") from exc
    return import_id, files


def _clear_recovery_journal(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        raise RecoveryPendingError(f"配置导入恢复未完成，无法清理恢复日志 {path}，请修复后重试") from exc


def _restore_and_clear_journal(path: Path, files: list[dict[str, Any]]) -> None:
    if not _restore_files_from_journal(files):
        raise RecoveryPendingError(f"配置导入恢复未完成，无法还原原配置文件，已保留恢复日志 {path}，请修复后重试")
    _clear_recovery_journal(path)


def _require_clean_journal(path: Path) -> None:
    if _journal_exists(path):
        raise RecoveryPendingError(f"配置导入恢复未完成，已保留恢复日志 {path}，请重启 Hub115 重试恢复")


def recover_pending(config_path: str | Path) -> str:
    cfg_p = resolve_config_path(str(config_path))
    try:
        raw = json.loads(cfg_p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "clean"
    except (OSError, ValueError) as exc:
        raise ConfigError(f"配置文件 JSON 解析失败 ({cfg_p}): {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"配置文件顶层必须为 JSON 对象: {cfg_p}")
    db_p = _resolve_rel_path(str(raw.get("db_path") or "data/hub115.db"), cfg_p.parent)

    jp = _journal_path(db_p)
    if not _journal_exists(jp):
        return "clean"

    # 非阻塞抢占与 hub_write_lock 同一把文件锁，避免并发 CLI 进程误滚正在进行中的导入
    try:
        proc_lock = acquire_lock_with_wait(
            "hub115-write",
            lock_dir=db_p.parent,
            wait_seconds=0.0,
            busy_exc_cls=WriteLockBusyError,
            label="本地写锁",
        )
    except WriteLockBusyError as exc:
        raise RecoveryPendingError("配置导入恢复未完成，本地写锁正忙，请稍候重试") from exc

    try:
        if not _journal_exists(jp):
            return "clean"
        import_id, files = _read_recovery_journal(jp)
        try:
            conn = connect(db_p, readonly=True)
            try:
                table = conn.execute("SELECT 1 FROM main.sqlite_master WHERE type = 'table' AND name = 'config_imports'").fetchone()
                committed = table is not None and conn.execute(
                    "SELECT 1 FROM main.config_imports WHERE id = ?", (import_id,)
                ).fetchone() is not None
            finally:
                conn.close()
        except Exception as exc:
            raise RecoveryPendingError(f"配置导入恢复未完成，无法判断数据库是否已提交，已保留恢复日志 {jp}，请修复后重试") from exc

        if committed:
            _clear_recovery_journal(jp)
            return "committed"
        _restore_and_clear_journal(jp, files)
        return "rolled_back"
    finally:
        proc_lock.__exit__(None, None, None)


def _apply_db_ops(
    conn: sqlite3.Connection,
    vault: Vault,
    ops: Mapping[str, Any],
    import_id: str,
    summary: Mapping[str, Any],
) -> dict[str, Any]:
    """在调用方已开启的单个 SQLite 事务内执行全部表变更与 Vault 密文重封。"""
    now_i = int(time.time())
    now_iso = _utc_now()
    touched = {
        "gd_ids": set(),
        "gd_deleted_ids": set(),
        "p115_ids": set(),
        "p115_deleted_ids": set(),
        "mount_ids": set(),
        "account_ids": set(),
    }

    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(_CREATE_IMPORTS_TABLE_SQL)

    # 1) cloud_drives
    gd = ops.get("cloud_drives") or {}
    for item in gd.get("delete") or []:
        did = int(item["id"])
        conn.execute("DELETE FROM cloud_drives WHERE id = ?", (did,))
        if item.get("cred_secret_id"):
            vault.shred(conn, str(item["cred_secret_id"]))
        if item.get("proxy_secret_id"):
            vault.shred(conn, str(item["proxy_secret_id"]))
        touched["gd_deleted_ids"].add(did)
    for item in gd.get("insert") or []:
        did = int(item["id"])
        r = item["row"]
        cred = item.get("cred") or {}
        pcred = item.get("proxy_cred") or {}
        csid = vault.seal_server(conn, json.dumps(cred, ensure_ascii=False), aad=f"cloud:{did}:cred") if cred else ""
        psid = vault.seal_server(conn, json.dumps(pcred, ensure_ascii=False), aad=f"cloud:{did}:proxy") if (pcred.get("user") or pcred.get("pass")) else ""
        conn.execute(
            "INSERT INTO cloud_drives("
            "id, kind, name, auth_kind, cred_secret_id, proxy_type, proxy_host, proxy_port, proxy_secret_id, "
            "root_kind, root_id, account_email, quota_json, status, last_error, rate, enabled, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', 'unknown', '', ?, ?, ?, ?)",
            (
                did, str(r.get("kind") or "gdrive"), str(r["name"]), str(r.get("auth_kind") or "oauth"),
                csid, str(r.get("proxy_type") or "direct"), str(r.get("proxy_host") or ""), int(r.get("proxy_port") or 0),
                psid, str(r.get("root_kind") or "my_drive"), str(r.get("root_id") or "root"),
                str(r.get("account_email") or ""), float(r.get("rate") or 5.0),
                1 if r.get("enabled", True) else 0, now_i, now_i,
            ),
        )
        touched["gd_ids"].add(did)
    for item in gd.get("update") or []:
        did = int(item["id"])
        r = item["row"]
        cred = item.get("cred") or {}
        pcred = item.get("proxy_cred") or {}
        old_r = conn.execute("SELECT cred_secret_id, proxy_secret_id FROM cloud_drives WHERE id = ?", (did,)).fetchone()
        old_csid = str(old_r["cred_secret_id"] or "") if old_r else ""
        old_psid = str(old_r["proxy_secret_id"] or "") if old_r else ""
        csid = vault.seal_server(conn, json.dumps(cred, ensure_ascii=False), aad=f"cloud:{did}:cred", secret_id=old_csid or None) if cred else old_csid
        if pcred.get("user") or pcred.get("pass"):
            psid = vault.seal_server(conn, json.dumps(pcred, ensure_ascii=False), aad=f"cloud:{did}:proxy", secret_id=old_psid or None)
        else:
            if old_psid:
                vault.shred(conn, old_psid)
            psid = ""
        conn.execute(
            "UPDATE cloud_drives SET name=?, auth_kind=?, cred_secret_id=?, proxy_type=?, proxy_host=?, proxy_port=?, "
            "proxy_secret_id=?, root_kind=?, root_id=?, account_email=?, rate=?, enabled=?, status='unknown', last_error='', updated_at=? WHERE id=?",
            (
                str(r["name"]), str(r.get("auth_kind") or "oauth"), csid,
                str(r.get("proxy_type") or "direct"), str(r.get("proxy_host") or ""), int(r.get("proxy_port") or 0),
                psid, str(r.get("root_kind") or "my_drive"), str(r.get("root_id") or "root"),
                str(r.get("account_email") or ""), float(r.get("rate") or 5.0),
                1 if r.get("enabled", True) else 0, now_i, did,
            ),
        )
        touched["gd_ids"].add(did)

    # 2) p115_accounts
    p115 = ops.get("p115_accounts") or {}
    for item in p115.get("delete") or []:
        aid = int(item["id"])
        conn.execute("DELETE FROM p115_accounts WHERE id = ?", (aid,))
        if item.get("cred_secret_id"):
            vault.shred(conn, str(item["cred_secret_id"]))
        touched["p115_deleted_ids"].add(aid)
    for item in p115.get("insert") or []:
        aid = int(item["id"])
        r = item["row"]
        ck = str(item.get("cookie") or "")
        csid = vault.seal_server(conn, json.dumps({"cookie": ck}, ensure_ascii=False), aad=f"p115:{aid}:cred")
        conn.execute(
            "INSERT INTO p115_accounts("
            "id, name, uid, user_name, vip_label, cred_secret_id, space_total, space_remain, rate, "
            "status, last_error, enabled, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, 0, 0, ?, 'unknown', '', ?, ?, ?)",
            (
                aid, str(r["name"]), str(r.get("uid") or ""), str(r.get("user_name") or ""),
                str(r.get("vip_label") or ""), csid, float(r.get("rate") or 2.0),
                1 if r.get("enabled", True) else 0, now_i, now_i,
            ),
        )
        touched["p115_ids"].add(aid)
    for item in p115.get("update") or []:
        aid = int(item["id"])
        r = item["row"]
        ck = str(item.get("cookie") or "")
        old_r = conn.execute("SELECT cred_secret_id FROM p115_accounts WHERE id = ?", (aid,)).fetchone()
        old_sid = str(old_r["cred_secret_id"] or "") if old_r else ""
        csid = vault.seal_server(conn, json.dumps({"cookie": ck}, ensure_ascii=False), aad=f"p115:{aid}:cred", secret_id=old_sid or None)
        conn.execute(
            "UPDATE p115_accounts SET name=?, uid=?, user_name=?, vip_label=?, cred_secret_id=?, rate=?, "
            "status='unknown', last_error='', enabled=?, updated_at=? WHERE id=?",
            (
                str(r["name"]), str(r.get("uid") or ""), str(r.get("user_name") or ""),
                str(r.get("vip_label") or ""), csid, float(r.get("rate") or 2.0),
                1 if r.get("enabled", True) else 0, now_i, aid,
            ),
        )
        touched["p115_ids"].add(aid)

    # 3) storage_mounts
    mt = ops.get("storage_mounts") or {}
    for item in mt.get("delete") or []:
        mid = int(item["id"])
        conn.execute("DELETE FROM storage_mounts WHERE id = ?", (mid,))
        if item.get("cred_secret_id"):
            vault.shred(conn, str(item["cred_secret_id"]))
        touched["mount_ids"].add(mid)
    for item in mt.get("insert") or []:
        mid = int(item["id"])
        r = item["row"]
        cred = item.get("cred") or {}
        csid = vault.seal_server(conn, json.dumps(cred, ensure_ascii=False), aad=f"mount:{mid}:cred") if any(cred.values()) else ""
        opts_j = json.dumps(r.get("options") if isinstance(r.get("options"), Mapping) else {}, ensure_ascii=False)
        conn.execute(
            "INSERT INTO storage_mounts("
            "id, kind, name, host, port, share, root_path, auth_kind, cred_secret_id, options_json, "
            "status, last_error, quota_json, enabled, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'unknown', '', '{}', ?, ?, ?)",
            (
                mid, str(r.get("kind") or "local"), str(r["name"]), str(r.get("host") or ""),
                int(r.get("port") or 0), str(r.get("share") or ""), str(r.get("root_path") or "/"),
                str(r.get("auth_kind") or "none"), csid, opts_j,
                1 if r.get("enabled", True) else 0, now_i, now_i,
            ),
        )
        touched["mount_ids"].add(mid)
    for item in mt.get("update") or []:
        mid = int(item["id"])
        r = item["row"]
        cred = item.get("cred") or {}
        old_r = conn.execute("SELECT cred_secret_id FROM storage_mounts WHERE id = ?", (mid,)).fetchone()
        old_sid = str(old_r["cred_secret_id"] or "") if old_r else ""
        if any(cred.values()):
            csid = vault.seal_server(conn, json.dumps(cred, ensure_ascii=False), aad=f"mount:{mid}:cred", secret_id=old_sid or None)
        else:
            if old_sid:
                vault.shred(conn, old_sid)
            csid = ""
        opts_j = json.dumps(r.get("options") if isinstance(r.get("options"), Mapping) else {}, ensure_ascii=False)
        conn.execute(
            "UPDATE storage_mounts SET kind=?, name=?, host=?, port=?, share=?, root_path=?, auth_kind=?, "
            "cred_secret_id=?, options_json=?, status='unknown', last_error='', enabled=?, updated_at=? WHERE id=?",
            (
                str(r.get("kind") or "local"), str(r["name"]), str(r.get("host") or ""),
                int(r.get("port") or 0), str(r.get("share") or ""), str(r.get("root_path") or "/"),
                str(r.get("auth_kind") or "none"), csid, opts_j,
                1 if r.get("enabled", True) else 0, now_i, mid,
            ),
        )
        touched["mount_ids"].add(mid)

    # 4) playback: accounts / emby_users / ua_bans
    acc = ops.get("accounts") or {}
    for item in acc.get("delete") or []:
        aid = int(item["id"])
        conn.execute("DELETE FROM accounts WHERE id = ?", (aid,))
        if item.get("secret_id"):
            vault.shred(conn, str(item["secret_id"]))
        touched["account_ids"].add(aid)
    for item in acc.get("insert") or []:
        aid = int(item["id"])
        r = item["row"]
        kind = str(r.get("kind") or "pool")
        if kind == "user":
            uwrap = item["user_wrap"]
            sid = vault.import_user_wrap(conn, uwrap)
            uid_masked = str(r.get("uid_masked") or "")
            uid_hash = str(r.get("uid_hash") or "")
        else:
            uid = str(item.get("uid") or "")
            uid_masked = _mask_uid(uid) if uid else str(r.get("uid_masked") or "")
            uid_hash = vault.hash_lookup(uid) if uid else str(r.get("uid_hash") or "")
            sid = vault.seal_server(conn, str(item["cookie"]), aad=f"server:{kind}:{uid_hash}")
        conn.execute(
            "INSERT INTO accounts("
            "id, kind, name, owner_emby_user_id, uid_masked, uid_hash, login_app, secret_id, "
            "cache_dir_path, cache_dir_cid, cache_quota_bytes, max_concurrent, weight, rate, "
            "enabled, state, space_total, space_used, fail_streak, total_dispatches, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 0, ?, ?)",
            (
                aid, kind, str(r["name"]), r.get("owner_emby_user_id"), uid_masked, uid_hash,
                str(r.get("login_app") or ""), sid,
                str(r.get("cache_dir_path") or "/hub115_cache"), str(r.get("cache_dir_cid") or ""),
                int(r.get("cache_quota_bytes") or 5497558138880), int(r.get("max_concurrent") or 5),
                int(r.get("weight") or 100), float(r.get("rate") or 2.5),
                1 if r.get("enabled", True) else 0, str(r.get("state") or "active"),
                now_iso, now_iso,
            ),
        )
        touched["account_ids"].add(aid)
    for item in acc.get("update") or []:
        aid = int(item["id"])
        r = item["row"]
        kind = str(r.get("kind") or "pool")
        old_sid = str(item.get("old_secret_id") or "")
        if kind == "user":
            sid = vault.import_user_wrap(conn, item["user_wrap"])
            if old_sid and old_sid != sid:
                vault.shred(conn, old_sid)
            uid_masked = str(r.get("uid_masked") or "")
            uid_hash = str(r.get("uid_hash") or "")
        else:
            uid = str(item.get("uid") or "")
            uid_masked = _mask_uid(uid) if uid else str(r.get("uid_masked") or "")
            uid_hash = vault.hash_lookup(uid) if uid else str(r.get("uid_hash") or "")
            sid = vault.seal_server(conn, str(item["cookie"]), aad=f"server:{kind}:{uid_hash}", secret_id=None)
            if old_sid and old_sid != sid:
                vault.shred(conn, old_sid)
        conn.execute(
            "UPDATE accounts SET kind=?, name=?, owner_emby_user_id=?, uid_masked=?, uid_hash=?, login_app=?, "
            "secret_id=?, cache_dir_path=?, cache_dir_cid=?, cache_quota_bytes=?, max_concurrent=?, weight=?, rate=?, "
            "enabled=?, state=?, fail_streak=0, cooldown_until=NULL, last_error='', updated_at=? WHERE id=?",
            (
                kind, str(r["name"]), r.get("owner_emby_user_id"), uid_masked, uid_hash,
                str(r.get("login_app") or ""), sid,
                str(r.get("cache_dir_path") or "/hub115_cache"), str(r.get("cache_dir_cid") or ""),
                int(r.get("cache_quota_bytes") or 5497558138880), int(r.get("max_concurrent") or 5),
                int(r.get("weight") or 100), float(r.get("rate") or 2.5),
                1 if r.get("enabled", True) else 0, str(r.get("state") or "active"),
                now_iso, aid,
            ),
        )
        touched["account_ids"].add(aid)

    eu = ops.get("emby_users") or {}
    for euid in eu.get("delete") or []:
        conn.execute("DELETE FROM emby_users WHERE emby_user_id = ?", (str(euid),))
    for u in eu.get("upsert") or []:
        conn.execute(
            "INSERT INTO emby_users("
            "emby_user_id, name, mode, assigned_account_id, last_account_id, max_streams, daily_transfer_limit, "
            "allow_transcode, enabled, expires_at, note, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(emby_user_id) DO UPDATE SET "
            "name=excluded.name, mode=excluded.mode, assigned_account_id=excluded.assigned_account_id, "
            "last_account_id=NULL, max_streams=excluded.max_streams, daily_transfer_limit=excluded.daily_transfer_limit, "
            "allow_transcode=excluded.allow_transcode, enabled=excluded.enabled, expires_at=excluded.expires_at, "
            "note=excluded.note, updated_at=excluded.updated_at",
            (
                str(u["emby_user_id"]), str(u.get("name") or ""), str(u.get("mode") or "pool"),
                u.get("assigned_account_id"), int(u.get("max_streams") or 3),
                int(u.get("daily_transfer_limit") or 200), 1 if u.get("allow_transcode") else 0,
                1 if u.get("enabled", True) else 0, u.get("expires_at"), str(u.get("note") or ""),
                now_iso, now_iso,
            ),
        )

    ua = ops.get("ua_bans") or {}
    if "playback" in (ops.get("modules") or []):
        if ua.get("replace_all"):
            conn.execute("DELETE FROM ua_bans")
        for b in ua.get("insert") or []:
            conn.execute(
                "INSERT INTO ua_bans(emby_user_id, ua_pattern, reason, created_at) VALUES (?, ?, ?, ?)",
                (str(b.get("emby_user_id") or ""), str(b["ua_pattern"]), str(b.get("reason") or ""), now_iso),
            )

    # 5) backup_rules（依赖已就位，通过无事务 _insert_rule_row / _update_rule_row 写入）
    br = ops.get("backup_rules") or {}
    for rid in br.get("delete") or []:
        conn.execute("DELETE FROM backup_rules WHERE id = ?", (int(rid),))
    for item in br.get("update") or []:
        _update_rule_row(conn, int(item["id"]), item["payload"], now=now_i)
    for item in br.get("insert") or []:
        _insert_rule_row(conn, item["payload"], rule_id=int(item["id"]), now=now_i)

    # 6) dir_cache_policies & drive_pins
    if "drive_prefs" in (ops.get("modules") or []):
        pol = ops.get("dir_cache_policies") or {}
        if pol.get("replace_all"):
            conn.execute("DELETE FROM dir_cache_policies")
        for p in pol.get("upsert") or []:
            conn.execute(
                "INSERT INTO dir_cache_policies(provider, folder_id, ttl_sec, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(provider, folder_id) DO UPDATE SET ttl_sec=excluded.ttl_sec, updated_at=excluded.updated_at",
                (str(p["provider"]), str(p["folder_id"]), int(p["ttl_sec"]), now_i),
            )
        pins = ops.get("drive_pins") or {}
        if pins.get("replace_all"):
            conn.execute("DELETE FROM drive_pins")
        for pin in pins.get("upsert") or []:
            conn.execute(
                "INSERT INTO drive_pins(provider, drive_id, corpus, shared_drive_id, folder_id, name, path_json, sort_order, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(provider, folder_id) DO UPDATE SET "
                "drive_id=excluded.drive_id, corpus=excluded.corpus, shared_drive_id=excluded.shared_drive_id, "
                "name=excluded.name, path_json=excluded.path_json, sort_order=excluded.sort_order",
                (
                    str(pin["provider"]), int(pin.get("drive_id") or 0), str(pin.get("corpus") or ""),
                    str(pin.get("shared_drive_id") or ""), str(pin["folder_id"]), str(pin["name"]),
                    json.dumps(pin.get("path") or [], ensure_ascii=False), int(pin.get("sort_order") or 0), now_i,
                ),
            )

    # 7) 外键完整性校验 + 提交标记
    fk_bad = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk_bad:
        raise ApplyFailedError(f"数据库外键约束检查未通过 ({len(fk_bad)} 条异常)")
    conn.execute(
        "INSERT INTO config_imports(id, applied_at, summary_json) VALUES (?, ?, ?)",
        (import_id, now_iso, json.dumps(dict(summary), ensure_ascii=False)),
    )
    return {k: sorted(v) for k, v in touched.items()}


def apply_plan(
    cfg: HubConfig,
    vault: Vault,
    store: ConfigStore,
    plan: ImportPlan,
    *,
    create_auto_snapshot: bool = True,
    snapshot_reason: str = "before_import",
) -> dict[str, Any]:
    """
    在跨进程锁保护下原子执行已预演的导入计划。
    回滚未完成时保留恢复日志供重启后重试。
    """
    ops = plan.ops
    if ops.get("blocking_errors"):
        raise ApplyFailedError("；".join(str(x) for x in ops["blocking_errors"]))

    cfg.db_path.parent.mkdir(parents=True, exist_ok=True)
    with life_singleton_lock(cfg, wait_seconds=5.0), hub_write_lock(cfg, wait_seconds=5.0):
        jp = _journal_path(cfg.db_path)
        _require_clean_journal(jp)
        # 1) 再次验证本机指纹，防止 /plan 与 /apply 之间发生并发修改
        live_fp = compute_state_fingerprint(cfg)
        if plan.state_fingerprint and live_fp != plan.state_fingerprint:
            raise StateChangedError("本机配置在预演后已发生变化，请重新生成预演后再执行导入")

        # 2) 自动创建回滚快照
        snap_meta: Optional[dict[str, Any]] = None
        if create_auto_snapshot:
            snap_meta = create_snapshot(cfg, vault, reason=snapshot_reason)

        # 3) 确定待修改磁盘文件清单并写恢复日志
        candidate_raw = ops.get("candidate_config_raw")
        master_op = ops.get("master_cred")
        ov_op = ops.get("tidy_overrides")
        wa_op = ops.get("web_auth")

        ck_path = Path(cfg.account.cookie_path) if cfg.account.cookie_path else (cfg.config_path.parent / "cookies-115.txt")
        auth_ck_path: Optional[Path] = None
        if master_op is not None and (
            (not master_op.get("auth_cookie_disabled") and master_op.get("auth_cookie"))
            or master_op.get("delete_auth_cookie")
        ):
            cand_acc = (candidate_raw or {}).get("account") if isinstance(candidate_raw, Mapping) else {}
            raw_ap = cand_acc.get("auth_cookie_path") if isinstance(cand_acc, Mapping) else None
            if isinstance(raw_ap, str) and raw_ap.strip():
                p_ap = Path(raw_ap)
                auth_ck_path = p_ap if p_ap.is_absolute() else (cfg.config_path.parent / p_ap).resolve()
            elif isinstance(cfg.account.auth_cookie_path, str) and cfg.account.auth_cookie_path.strip():
                auth_ck_path = Path(cfg.account.auth_cookie_path)
            else:
                auth_ck_path = ck_path.with_name("auth-cookie-115.txt")
        ot_path = Path(cfg.account.open_token_path) if cfg.account.open_token_path else (cfg.config_path.parent / "open-token-115.json")
        tp = get_tidy_paths(cfg)
        wa_path = cfg.db_path.parent / "web_auth.json"

        files_to_guard: list[Path] = []
        if candidate_raw is not None:
            files_to_guard.append(cfg.config_path)
        if master_op is not None:
            if master_op.get("cookie") or master_op.get("delete_cookie"):
                files_to_guard.append(ck_path)
            if auth_ck_path is not None:
                files_to_guard.append(auth_ck_path)
            if master_op.get("open_token_json") or master_op.get("delete_open_token"):
                files_to_guard.append(ot_path)
        if ov_op is not None:
            files_to_guard.append(tp.overrides_path)
        if wa_op is not None:
            files_to_guard.append(wa_path)

        import_id = f"imp_{int(time.time())}_{secrets.token_hex(6)}"
        journal_files = _snapshot_files_for_journal(files_to_guard)
        conn = connect(cfg.db_path, readonly=False)
        try:
            conn.execute("BEGIN IMMEDIATE")
            _write_bytes_atomic_0600(
                jp,
                json.dumps(
                    {"import_id": import_id, "state": "applying", "created_at": _utc_now(), "files": journal_files},
                    ensure_ascii=False,
                ).encode("utf-8"),
            )
            committing = False
            try:
                touched_db = _apply_db_ops(conn, vault, ops, import_id, plan.preview.get("summary") or {})

                # 写入凭据文件与配置（此时 SQLite 尚未 COMMIT，任一步失败均可回滚）
                if master_op is not None:
                    if master_op.get("cookie"):
                        write_cookie_atomic(ck_path, str(master_op["cookie"]))
                    elif master_op.get("delete_cookie"):
                        ck_path.unlink(missing_ok=True)
                    if auth_ck_path is not None:
                        if master_op.get("auth_cookie"):
                            write_cookie_atomic(auth_ck_path, str(master_op["auth_cookie"]))
                        elif master_op.get("delete_auth_cookie"):
                            auth_ck_path.unlink(missing_ok=True)
                    if master_op.get("open_token_json"):
                        try:
                            ot_obj = json.loads(str(master_op["open_token_json"]))
                        except Exception as exc_ot:
                            raise ApplyFailedError(f"OpenToken JSON 解析失败: {exc_ot}") from exc_ot
                        if isinstance(ot_obj, Mapping):
                            write_open_token_atomic(ot_path, dict(ot_obj))
                    elif master_op.get("delete_open_token"):
                        ot_path.unlink(missing_ok=True)
                if ov_op is not None:
                    if ov_op.get("__delete__"):
                        tp.overrides_path.unlink(missing_ok=True)
                    else:
                        save_overrides_rules(cfg, ov_op)
                if wa_op is not None:
                    cur_wa: dict[str, Any] = {}
                    if wa_path.is_file():
                        try:
                            raw_wa = json.loads(wa_path.read_text(encoding="utf-8"))
                            if isinstance(raw_wa, dict):
                                cur_wa = raw_wa
                        except Exception:
                            cur_wa = {}
                    if not cur_wa.get("secret"):
                        cur_wa["secret"] = secrets.token_hex(32)
                    cur_wa["password_hash"] = str(wa_op["password_hash"])
                    cur_wa["pwd_version"] = int(cur_wa.get("pwd_version") or 0) + 1
                    _write_bytes_atomic_0600(wa_path, (json.dumps(cur_wa, indent=2) + "\n").encode("utf-8"))

                if candidate_raw is not None:
                    new_cfg = store.replace_raw(lambda _cur: copy.deepcopy(candidate_raw))
                else:
                    new_cfg = load_config(cfg.config_path)

                committing = True
                conn.execute("COMMIT")
            except BaseException as exc:
                vault.clear_dek_cache()
                if committing and not conn.in_transaction:
                    raise RecoveryPendingError(f"配置导入恢复未完成，无法判断数据库是否已提交，已保留恢复日志 {jp}，请重启后重试") from exc
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                except sqlite3.Error as exc_rollback:
                    raise RecoveryPendingError(f"配置导入恢复未完成，无法回滚数据库，已保留恢复日志 {jp}，请重启后重试") from exc_rollback
                _restore_and_clear_journal(jp, journal_files)
                if isinstance(exc, (ApplyFailedError, StateChangedError)):
                    raise
                raise ApplyFailedError(f"写入配置失败，已完整回滚：{exc}") from exc
        finally:
            conn.close()

        # 提交成功，移除恢复日志
        _clear_recovery_journal(jp)

        # 若主账号 UID 发生切换，清理旧 OpenToken 与缓存摘要文件（避免旧号缓存污染新号）
        if ops.get("master_uid_changed"):
            if not (master_op and master_op.get("open_token_json")):
                try:
                    ot_path.unlink(missing_ok=True)
                except OSError:
                    pass
            try:
                (cfg.db_path.parent / "master_profile.json").unlink(missing_ok=True)
            except OSError:
                pass

        return {
            "ok": True,
            "import_id": import_id,
            "snapshot": snap_meta,
            "summary": plan.preview.get("summary") or {},
            "actions_by_module": plan.preview.get("actions_by_module") or {},
            "warnings": plan.preview.get("warnings") or [],
            "paused_automation": ops.get("paused_automation") or {},
            "has_paused_automation": bool(plan.preview.get("has_paused_automation")),
            "restart_reasons": ops.get("restart_reasons") or [],
            "web_auth_changed": wa_op is not None,
            "reload_hints": {
                **touched_db,
                "master_changed": master_op is not None,
                "master_uid_changed": bool(ops.get("master_uid_changed")),
                "new_master_uid": str((master_op or {}).get("uid") or ""),
                "changed_mapping_names": list(ops.get("changed_mapping_names") or []),
                "drive_prefs_changed": "drive_prefs" in (ops.get("modules") or []),
                "new_cfg": new_cfg,
            },
        }


def resume_paused_automation(
    cfg: HubConfig,
    store: ConfigStore,
    paused: Mapping[str, Any],
) -> dict[str, Any]:
    """一键恢复在配置导入时被默认暂停的自动任务与联动开关。"""
    sched_names = {str(x).strip() for x in (paused.get("schedules") or []) if str(x).strip()}
    rule_names = {str(x).strip() for x in (paused.get("backup_rules") or []) if str(x).strip()}
    want_life = bool(paused.get("life"))
    want_ed = bool(paused.get("emby_delete"))
    want_mu = bool(paused.get("metadata_upload"))
    want_tg = bool(paused.get("telegram_commands"))

    resumed_cfg: list[str] = []
    resumed_rules: list[str] = []

    with life_singleton_lock(cfg, wait_seconds=5.0), hub_write_lock(cfg, wait_seconds=5.0):
        _require_clean_journal(_journal_path(cfg.db_path))
        if sched_names or want_life or want_ed or want_mu or want_tg:
            def _patch(raw: dict[str, Any]) -> dict[str, Any]:
                if sched_names and isinstance(raw.get("web"), dict):
                    for sc in raw["web"].get("schedules") or []:
                        if isinstance(sc, dict) and str(sc.get("name") or "") in sched_names:
                            sc["enabled"] = True
                            resumed_cfg.append(f"定时计划:{sc.get('name')}")
                if want_life and isinstance(raw.get("life"), dict):
                    raw["life"]["enabled"] = True
                    resumed_cfg.append("115 实时增量")
                if want_ed and isinstance(raw.get("emby_delete"), dict):
                    raw["emby_delete"]["enabled"] = True
                    resumed_cfg.append("Emby 删片联动")
                if want_mu and isinstance(raw.get("metadata"), dict):
                    raw["metadata"]["upload_enabled"] = True
                    resumed_cfg.append("元数据自动回传")
                if want_tg and isinstance(raw.get("telegram"), dict):
                    raw["telegram"]["commands"] = True
                    resumed_cfg.append("Telegram 机器人命令")
                return raw

            new_cfg = store.replace_raw(_patch)
        else:
            new_cfg = load_config(cfg.config_path)

        if rule_names and cfg.db_path.is_file():
            conn = connect(cfg.db_path, readonly=False)
            try:
                for nm in sorted(rule_names):
                    row = conn.execute("SELECT id FROM backup_rules WHERE name = ?", (nm,)).fetchone()
                    if row is not None:
                        backup_rule_toggle(conn, int(row["id"]), True)
                        resumed_rules.append(nm)
            finally:
                conn.close()

    return {
        "ok": True,
        "resumed_config": resumed_cfg,
        "resumed_rules": resumed_rules,
        "new_cfg": new_cfg,
    }


__all__ = [
    "StateChangedError",
    "ApplyFailedError",
    "RecoveryPendingError",
    "recover_pending",
    "apply_plan",
    "resume_paused_automation",
]
