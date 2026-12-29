# -*- coding: utf-8 -*-
"""
hub115 配置迁移只读预演器（planner.py）：
  - 全程只读，绝不写入数据库或修改任何磁盘文件；
  - 完成身份匹配、冲突重命名、严格递增 ID 分配与引用重映射、跨系统路径映射与受保护目录校验、
    主账号 UID 一致性与小号 UID 隔离校验、以及配置候选稿完整强校验；
  - 生成供前端展示的无密钥预演摘要，与供 applier 单事务执行的内部计划及防漂移 state_fingerprint。
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import sqlite3
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from api115 import parse_cookie_meta

from ..backup.endpoints import LocalBrowseService
from ..backup.rules import BackupRuleError, _validate_rule_fields
from ..core.config import ConfigError, HubConfig, load_config
from ..core.db import connect
from ..sync.remote import _peek_cookie_uid
from ..vault import Vault
from ..web.config_store import ConfigStore
from .remap import (
    IdMaps,
    PathRule,
    compute_next_safe_ids,
    current_os_family,
    extract_local_paths,
    map_path,
    parse_path_rules,
    path_os_family,
    remap_endpoint,
    remap_provider,
)
from .schema import (
    LOCAL_ONLY_SUB_KEYS,
    LOCAL_ONLY_TIDY_METADB_KEYS,
    LOCAL_ONLY_TOP_KEYS,
    MODULE_META,
    MODULE_ORDER,
    REVIEW_URL_SPECS,
    get_nested,
    normalize_modules,
    redact_url_userinfo,
    set_nested,
    validate_payload,
)

MAX_DRIVE_PINS = 50


@dataclass(slots=True)
class ImportOptions:
    modules: list[str]
    list_strategy: str = "merge"          # "merge" | "overwrite"
    param_strategy: str = "apply"         # "apply" | "keep"
    path_rules: list[PathRule] = field(default_factory=list)
    url_overrides: dict[str, str] = field(default_factory=dict)
    pause_automation: bool = True
    import_open_token: bool = False
    allow_uid_mismatch: bool = False
    is_snapshot_restore: bool = False

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any], available_modules: Sequence[str]) -> "ImportOptions":
        avail = set(available_modules)
        req_mods = raw.get("modules")
        if req_mods is None:
            mods = [k for k in MODULE_ORDER if k in avail and MODULE_META[k].default_import]
        else:
            mods = [k for k in normalize_modules(req_mods) if k in avail]
        ls = str(raw.get("list_strategy") or "merge").strip().lower()
        if ls not in ("merge", "overwrite"):
            raise ValueError("list_strategy 仅支持 merge 或 overwrite")
        ps = str(raw.get("param_strategy") or "apply").strip().lower()
        if ps not in ("apply", "keep"):
            raise ValueError("param_strategy 仅支持 apply 或 keep")
        url_ov: dict[str, str] = {}
        if isinstance(raw.get("url_overrides"), Mapping):
            allowed_u = {k for k, _ in REVIEW_URL_SPECS}
            for k, v in raw["url_overrides"].items():
                ks = str(k or "").strip()
                if ks in allowed_u:
                    url_ov[ks] = str(v or "").strip()
        return cls(
            modules=mods,
            list_strategy=ls,
            param_strategy=ps,
            path_rules=parse_path_rules(raw.get("path_rules")),
            url_overrides=url_ov,
            pause_automation=bool(raw.get("pause_automation", True)),
            import_open_token=bool(raw.get("import_open_token", False)),
            allow_uid_mismatch=bool(raw.get("allow_uid_mismatch", False)),
        )


@dataclass(slots=True)
class ImportPlan:
    options: ImportOptions
    state_fingerprint: str
    plan_digest: str
    preview: dict[str, Any]
    ops: dict[str, Any]


def _file_sig(p: Optional[Path]) -> str:
    if p is None or not p.is_file():
        return "missing"
    try:
        st = p.stat()
        return f"{st.st_size}:{st.st_mtime_ns}"
    except OSError:
        return "err"


def compute_state_fingerprint(cfg: HubConfig, conn: Optional[sqlite3.Connection] = None) -> str:
    """计算当前本机配置与核心表的轻量指纹，用于在 /plan -> /apply 之间检测并发变更。"""
    parts: list[str] = [
        f"cfg:{_file_sig(cfg.config_path)}",
        f"ck:{_file_sig(Path(cfg.account.cookie_path) if cfg.account.cookie_path else None)}",
        f"wa:{_file_sig(cfg.db_path.parent / 'web_auth.json')}",
    ]
    own_conn = False
    if conn is None and cfg.db_path.is_file():
        conn = connect(cfg.db_path, readonly=True)
        own_conn = True
    try:
        if conn is not None:
            for tbl, col in (
                ("cloud_drives", "updated_at"),
                ("p115_accounts", "updated_at"),
                ("storage_mounts", "updated_at"),
                ("backup_rules", "updated_at"),
                ("dir_cache_policies", "updated_at"),
                ("drive_pins", "created_at"),
                ("accounts", "updated_at"),
                ("emby_users", "updated_at"),
                ("ua_bans", "created_at"),
            ):
                try:
                    r = conn.execute(f"SELECT COUNT(*), COALESCE(MAX({col}), '') FROM {tbl}").fetchone()
                    parts.append(f"{tbl}:{r[0]}:{r[1]}")
                except sqlite3.Error:
                    parts.append(f"{tbl}:na")
    finally:
        if own_conn and conn is not None:
            conn.close()
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:32]


def _safe_rows(conn: Optional[sqlite3.Connection], sql: str) -> list[dict[str, Any]]:
    if conn is None:
        return []
    try:
        return [dict(r) for r in conn.execute(sql).fetchall()]
    except sqlite3.Error:
        return []


def _unique_import_name(base: str, used: set[str]) -> str:
    nm = str(base or "").strip() or "未命名"
    if nm not in used:
        return nm
    cand = f"{nm}（导入）"
    if cand not in used:
        return cand
    i = 2
    while f"{nm}（导入 {i}）" in used:
        i += 1
    return f"{nm}（导入 {i}）"


def _gd_identity(row: Mapping[str, Any], cred: Mapping[str, Any]) -> str:
    email = str(row.get("account_email") or "").strip().lower()
    rk = str(row.get("root_kind") or "my_drive").strip()
    rid = str(row.get("root_id") or "root").strip()
    if email:
        return f"email:{email}|{rk}|{rid}"
    cid = str(cred.get("client_id") or "").strip()
    rt = str(cred.get("refresh_token") or cred.get("client_email") or "").strip()
    if cid or rt:
        h = hashlib.sha256(f"{cid}|{rt}".encode("utf-8")).hexdigest()[:24]
        return f"cred:{h}|{rk}|{rid}"
    return f"name:{str(row.get('name') or '').strip().lower()}|{rk}|{rid}"


def _mount_identity(row: Mapping[str, Any], cred: Mapping[str, Any], root_path_override: Optional[str] = None) -> str:
    kind = str(row.get("kind") or "local").strip().lower()
    host = str(row.get("host") or "").strip().lower()
    port = int(row.get("port") or 0)
    share = str(row.get("share") or "").strip().lower()
    rp = str(root_path_override if root_path_override is not None else (row.get("root_path") or "/")).strip()
    if kind == "local":
        rp_norm = rp.replace("\\", "/").rstrip("/") or "/"
        if os.name == "nt":
            rp_norm = rp_norm.lower()
        return f"local:{rp_norm}"
    user = str(cred.get("user") or "").strip().lower()
    return f"{kind}:{host}:{port}:{share}:{rp}:{user}"


def _account_identity(row: Mapping[str, Any], uid: str) -> str:
    kind = str(row.get("kind") or "pool").strip().lower()
    if kind == "user":
        own = str(row.get("owner_emby_user_id") or "").strip()
        return f"user:{own}" if own else f"user_name:{str(row.get('name') or '').strip().lower()}"
    if uid:
        return f"{kind}:uid:{uid}"
    uh = str(row.get("uid_hash") or "").strip()
    return f"{kind}:hash:{uh}" if uh else f"{kind}:name:{str(row.get('name') or '').strip().lower()}"


def _unseal_local_json(vault: Vault, conn: sqlite3.Connection, sid: str, aad: str) -> dict[str, Any]:
    if not sid:
        return {}
    try:
        obj = json.loads(vault.unseal_server(conn, sid, expected_aad=aad))
        return dict(obj) if isinstance(obj, Mapping) else {}
    except Exception:
        return {}


def _unseal_local_str(vault: Vault, conn: sqlite3.Connection, sid: str, aad: str) -> str:
    if not sid:
        return ""
    try:
        return vault.unseal_server(conn, sid, expected_aad=aad)
    except Exception:
        return ""


def _validate_candidate_config(candidate_raw: Mapping[str, Any], orig_cfg_path: Path) -> Optional[str]:
    """在临时目录中调用真实 load_config() 验证候选配置（如映射重叠、Cron 语法等），零触碰正式目录。"""
    try:
        with tempfile.TemporaryDirectory(prefix="hub115_cfgplan_") as td:
            p = Path(td) / "config.json"
            # 构造绝对化副本避免相对路径基准变化影响校验，仅做语法与业务不变量检查
            test_raw = copy.deepcopy(dict(candidate_raw))
            if not test_raw.get("db_path"):
                test_raw["db_path"] = str(orig_cfg_path.parent / "data" / "hub115.db")
            p.write_text(json.dumps(test_raw, ensure_ascii=False, indent=2), encoding="utf-8")
            load_config(p)
        return None
    except (ConfigError, ValueError) as exc:
        return str(exc)
    except Exception as exc:
        return f"候选配置校验失败: {exc}"


def build_plan(
    cfg: HubConfig,
    vault: Vault,
    raw_payload: Mapping[str, Any],
    options: ImportOptions,
) -> ImportPlan:
    """基于校验过的迁移包与用户选项，生成完整只读预演与可执行计划。"""
    payload = validate_payload(raw_payload)
    manifest = payload["manifest"]
    cfg_in = payload["config"]
    creds_in = payload["credentials"]
    tables_in = payload["tables"]
    files_in = payload["files"]

    mod_set = set(options.modules)
    overwrite = options.list_strategy == "overwrite"
    apply_params = options.param_strategy == "apply"

    store = ConfigStore(cfg.config_path)
    local_raw = store.read_raw()
    lbs = LocalBrowseService(lambda: cfg)
    tgt_os = current_os_family()
    src_os = str(manifest.get("source_os") or "")

    warnings: list[str] = []
    blocking_errors: list[str] = []
    actions_by_mod: dict[str, list[dict[str, Any]]] = {m: [] for m in options.modules}
    paused_automation: dict[str, Any] = {
        "schedules": [],
        "backup_rules": [],
        "life": False,
        "emby_delete": False,
        "metadata_upload": False,
        "telegram_commands": False,
    }

    # 依赖提示（未勾选被依赖模块）
    for mkey in options.modules:
        spec = MODULE_META[mkey]
        missing_deps = [d for d in spec.deps if d not in mod_set and d in set(manifest.get("modules") or [])]
        if missing_deps:
            lbls = "、".join(MODULE_META[d].label for d in missing_deps)
            warnings.append(f"已勾选「{spec.label}」，但未勾选其可能依赖的「{lbls}」；缺失依赖的条目将自动跳过")

    # 跨操作系统路径检查
    local_paths_info = extract_local_paths(payload, options.modules)
    cross_os_unmapped = []
    for lp in local_paths_info:
        mapped = map_path(lp["path"], options.path_rules, target_os=tgt_os)
        lp["mapped_path"] = mapped
        lp["changed"] = mapped != lp["path"]
        mfam = path_os_family(mapped)
        if mfam and mfam != tgt_os:
            cross_os_unmapped.append(f"{lp['source']} ({lp['path']})")
    if cross_os_unmapped:
        blocking_errors.append(
            f"检测到跨操作系统路径（来源 {src_os or '异构系统'} -> 本机 {tgt_os}），"
            f"以下路径尚未填写有效的前缀替换规则：{', '.join(cross_os_unmapped[:5])}"
            + (f" 等共 {len(cross_os_unmapped)} 项" if len(cross_os_unmapped) > 5 else "")
        )

    conn: Optional[sqlite3.Connection] = connect(cfg.db_path, readonly=True) if cfg.db_path.is_file() else None
    try:
        state_fp = compute_state_fingerprint(cfg, conn)
        next_ids = compute_next_safe_ids(conn, cfg) if conn is not None else {"gd": 1, "p115": 1, "mount": 1, "rule": 1, "account": 1}

        local_master_uid = _peek_cookie_uid(cfg.account.cookie_path) or ""
        src_master_uid = str(manifest.get("master_uid") or "")
        master_cred_in = creds_in.get("master") if isinstance(creds_in.get("master"), Mapping) else {}
        if not src_master_uid and master_cred_in.get("uid"):
            src_master_uid = str(master_cred_in["uid"])

        # 1) 115 主账号凭据规划
        master_op: Optional[dict[str, Any]] = None
        effective_master_uid = local_master_uid
        if "master_cred" in mod_set:
            ck_new = str(master_cred_in.get("cookie") or "").strip()
            auth_new = str(master_cred_in.get("auth_cookie") or "").strip()
            auth_disabled = bool(master_cred_in.get("auth_cookie_disabled", False))
            ot_new = str(master_cred_in.get("open_token_json") or "").strip()
            write_ot = bool(ot_new and (options.import_open_token or not ck_new))
            if ck_new or auth_new or write_ot or auth_disabled or options.is_snapshot_restore:
                new_uid = parse_cookie_meta(ck_new)[0] if ck_new else src_master_uid
                effective_master_uid = new_uid if (ck_new or options.is_snapshot_restore) else local_master_uid
                master_op = {
                    "uid": new_uid,
                    "cookie": ck_new,
                    "auth_cookie": "" if auth_disabled else auth_new,
                    "auth_cookie_disabled": auth_disabled,
                    "open_token_json": ot_new if write_ot else "",
                    "delete_cookie": bool(options.is_snapshot_restore and not ck_new),
                    "delete_auth_cookie": bool(options.is_snapshot_restore and (auth_disabled or not auth_new)),
                    "delete_open_token": bool(options.is_snapshot_restore and not write_ot),
                }
                desc = "写入工作 Cookie" + (" + 续登母 Cookie" if master_op["auth_cookie"] else "")
                if ot_new and not write_ot:
                    desc += "（跳过旧 OpenToken 防双机互顶，新机将自动签发）"
                elif write_ot:
                    desc += " + OpenToken"
                actions_by_mod["master_cred"].append(
                    {"action": "update" if local_master_uid else "add", "name": "115 主账号凭据", "detail": desc}
                )
            else:
                actions_by_mod["master_cred"].append(
                    {"action": "skip", "name": "115 主账号凭据", "detail": "迁移包中不含主账号 Cookie"}
                )

        master_uid_mismatch = bool(
            "master_cred" not in mod_set
            and src_master_uid
            and local_master_uid
            and src_master_uid != local_master_uid
        )
        if master_uid_mismatch and not options.allow_uid_mismatch:
            warnings.append(
                "本机与迁移包的 115 主账号 UID 不一致且未导入主账号凭据：依赖原主账号目录 CID 的映射、备份规则、快捷入口和目录缓存策略已自动禁用/跳过"
            )

        id_maps = IdMaps()
        # 汇总本机已有名称与身份，构造精确 CRUD 计划
        existing_gd_rows = _safe_rows(conn, "SELECT * FROM cloud_drives ORDER BY id ASC")
        existing_p115_rows = _safe_rows(conn, "SELECT * FROM p115_accounts ORDER BY id ASC")
        existing_mount_rows = _safe_rows(conn, "SELECT * FROM storage_mounts ORDER BY id ASC")
        existing_acc_rows = _safe_rows(conn, "SELECT * FROM accounts ORDER BY id ASC")
        existing_rule_rows = _safe_rows(conn, "SELECT * FROM backup_rules ORDER BY id ASC")
        existing_pol_rows = _safe_rows(conn, "SELECT * FROM dir_cache_policies")
        existing_pin_rows = _safe_rows(conn, "SELECT * FROM drive_pins ORDER BY sort_order ASC, id ASC")
        existing_eu_rows = _safe_rows(conn, "SELECT * FROM emby_users")
        existing_ua_rows = _safe_rows(conn, "SELECT * FROM ua_bans")

        existing_gd_map: dict[int, str] = {int(r["id"]): str(r["name"]) for r in existing_gd_rows}
        existing_p115_map: dict[int, str] = {int(r["id"]): str(r["name"]) for r in existing_p115_rows}
        existing_mount_map: dict[int, tuple[str, str]] = {
            int(r["id"]): (str(r["name"]), str(r["kind"])) for r in existing_mount_rows
        }
        existing_acc_ids: set[int] = {int(r["id"]) for r in existing_acc_rows}

        # 2) cloud_drives
        gd_ops: dict[str, Any] = {"insert": [], "update": [], "delete": []}
        if "cloud_drives" in mod_set:
            local_by_ident: dict[str, dict[str, Any]] = {}
            used_names: set[str] = set()
            for r in existing_gd_rows:
                did = int(r["id"])
                lcred = _unseal_local_json(vault, conn, str(r.get("cred_secret_id") or ""), f"cloud:{did}:cred") if conn else {}
                ident = _gd_identity(r, lcred)
                local_by_ident[ident] = r
                if not overwrite:
                    used_names.add(str(r["name"]))
            matched_local_ids: set[int] = set()
            for src in tables_in.get("cloud_drives") or []:
                old_id = int(src.get("id") or 0)
                cred = src.get("cred") if isinstance(src.get("cred"), Mapping) else {}
                pcred = src.get("proxy_cred") if isinstance(src.get("proxy_cred"), Mapping) else {}
                ident = _gd_identity(src, cred)
                hit = local_by_ident.get(ident)
                if hit is not None:
                    hid = int(hit["id"])
                    matched_local_ids.add(hid)
                    id_maps.gd[old_id] = hid
                    if overwrite:
                        final_nm = _unique_import_name(str(src.get("name") or hit["name"]), used_names)
                        used_names.add(final_nm)
                        id_maps.gd_names[hid] = final_nm
                        gd_ops["update"].append({"id": hid, "row": {**src, "name": final_nm}, "cred": dict(cred), "proxy_cred": dict(pcred)})
                        actions_by_mod["cloud_drives"].append({"action": "update", "name": final_nm, "detail": "覆盖更新同账号云盘配置与凭据"})
                    else:
                        id_maps.gd_names[hid] = str(hit["name"])
                        actions_by_mod["cloud_drives"].append({"action": "keep", "name": str(hit["name"]), "detail": "本机已存在相同云盘，保留本机"})
                else:
                    new_id = next_ids["gd"]
                    next_ids["gd"] += 1
                    final_nm = _unique_import_name(str(src.get("name") or f"GD #{new_id}"), used_names)
                    used_names.add(final_nm)
                    id_maps.gd[old_id] = new_id
                    id_maps.gd_names[new_id] = final_nm
                    gd_ops["insert"].append({"id": new_id, "row": {**src, "name": final_nm}, "cred": dict(cred), "proxy_cred": dict(pcred)})
                    note = f"新增云盘 (ID {old_id} → {new_id})" if old_id and old_id != new_id else "新增云盘"
                    if final_nm != str(src.get("name") or ""):
                        note += f"，同名已改名为「{final_nm}」"
                    actions_by_mod["cloud_drives"].append({"action": "add", "name": final_nm, "detail": note})
            if overwrite:
                for r in existing_gd_rows:
                    if int(r["id"]) not in matched_local_ids:
                        gd_ops["delete"].append({"id": int(r["id"]), "cred_secret_id": str(r.get("cred_secret_id") or ""), "proxy_secret_id": str(r.get("proxy_secret_id") or "")})
                        existing_gd_map.pop(int(r["id"]), None)
                        actions_by_mod["cloud_drives"].append({"action": "delete", "name": str(r["name"]), "detail": "覆盖模式：删除本机多余云盘并销毁密文"})

        # 3) p115_accounts（强制 UID 隔离：不可与主账号或其他副号同 UID）
        p115_ops: dict[str, Any] = {"insert": [], "update": [], "delete": []}
        claimed_p115_uids: set[str] = set()
        if "p115_accounts" in mod_set:
            local_by_uid: dict[str, dict[str, Any]] = {}
            used_names = set()
            for r in existing_p115_rows:
                u = str(r.get("uid") or "").strip()
                if u:
                    local_by_uid[u] = r
                    if not overwrite:
                        claimed_p115_uids.add(u)
                if not overwrite:
                    used_names.add(str(r["name"]))
            matched_local_ids = set()
            for src in tables_in.get("p115_accounts") or []:
                old_id = int(src.get("id") or 0)
                ck = str(src.get("cookie") or "").strip()
                uid = str(src.get("uid") or "").strip() or (parse_cookie_meta(ck)[0] if ck else "")
                nm_src = str(src.get("name") or f"115 副号 #{old_id}")
                hit = local_by_uid.get(uid) if uid else None
                if hit is not None:
                    matched_local_ids.add(int(hit["id"]))
                if effective_master_uid and uid and uid == effective_master_uid:
                    actions_by_mod["p115_accounts"].append({"action": "skip", "name": nm_src, "detail": "与 115 主账号 UID 相同，按隔离红线跳过"})
                    continue
                if not ck:
                    actions_by_mod["p115_accounts"].append({"action": "skip", "name": nm_src, "detail": "缺少有效 Cookie 凭据，跳过"})
                    continue
                if hit is not None:
                    hid = int(hit["id"])
                    id_maps.p115[old_id] = hid
                    if uid:
                        claimed_p115_uids.add(uid)
                    if overwrite:
                        final_nm = _unique_import_name(nm_src, used_names)
                        used_names.add(final_nm)
                        id_maps.p115_names[hid] = final_nm
                        p115_ops["update"].append({"id": hid, "row": {**src, "name": final_nm, "uid": uid}, "cookie": ck})
                        actions_by_mod["p115_accounts"].append({"action": "update", "name": final_nm, "detail": "覆盖更新同 UID 115 副号"})
                    else:
                        id_maps.p115_names[hid] = str(hit["name"])
                        actions_by_mod["p115_accounts"].append({"action": "keep", "name": str(hit["name"]), "detail": "本机已存在同 UID 副号，保留本机"})
                else:
                    if uid and uid in claimed_p115_uids:
                        actions_by_mod["p115_accounts"].append({"action": "skip", "name": nm_src, "detail": "迁移包内存在重复 UID 副号，跳过"})
                        continue
                    new_id = next_ids["p115"]
                    next_ids["p115"] += 1
                    final_nm = _unique_import_name(nm_src, used_names)
                    used_names.add(final_nm)
                    if uid:
                        claimed_p115_uids.add(uid)
                    id_maps.p115[old_id] = new_id
                    id_maps.p115_names[new_id] = final_nm
                    p115_ops["insert"].append({"id": new_id, "row": {**src, "name": final_nm, "uid": uid}, "cookie": ck})
                    actions_by_mod["p115_accounts"].append({"action": "add", "name": final_nm, "detail": f"新增 115 副号 (ID {old_id} → {new_id})"})
            if overwrite:
                for r in existing_p115_rows:
                    if int(r["id"]) not in matched_local_ids:
                        p115_ops["delete"].append({"id": int(r["id"]), "cred_secret_id": str(r.get("cred_secret_id") or "")})
                        existing_p115_map.pop(int(r["id"]), None)
                        actions_by_mod["p115_accounts"].append({"action": "delete", "name": str(r["name"]), "detail": "覆盖模式：删除本机多余 115 副号并销毁密文"})

        # 4) storage_mounts（本地路径替换 + 受保护目录检查 + 不存在则停用导入）
        mount_ops: dict[str, Any] = {"insert": [], "update": [], "delete": []}
        if "storage_mounts" in mod_set:
            local_by_ident = {}
            used_names = set()
            for r in existing_mount_rows:
                mid = int(r["id"])
                lcred = _unseal_local_json(vault, conn, str(r.get("cred_secret_id") or ""), f"mount:{mid}:cred") if conn else {}
                local_by_ident[_mount_identity(r, lcred)] = r
                if not overwrite:
                    used_names.add(str(r["name"]))
            matched_local_ids = set()
            for src in tables_in.get("storage_mounts") or []:
                old_id = int(src.get("id") or 0)
                kind = str(src.get("kind") or "local").strip().lower()
                nm_src = str(src.get("name") or f"存储 #{old_id}")
                cred = src.get("cred") if isinstance(src.get("cred"), Mapping) else {}
                rp = str(src.get("root_path") or "/")
                enabled = bool(src.get("enabled", True))
                extra_note = ""
                if kind == "local":
                    rp = map_path(rp, options.path_rules, target_os=tgt_os)
                ident = _mount_identity(src, cred, root_path_override=rp)
                hit = local_by_ident.get(ident)
                if hit is not None:
                    matched_local_ids.add(int(hit["id"]))
                if kind == "local":
                    blocked, why_b = lbs.is_blocked(rp)
                    if blocked:
                        actions_by_mod["storage_mounts"].append({"action": "skip", "name": nm_src, "detail": f"路径命中受保护目录拦截 ({rp}): {why_b}"})
                        continue
                    if not Path(rp).is_dir():
                        enabled = False
                        extra_note = f"（路径 {rp} 暂不存在，已自动停用导入）"
                row_clean = {**src, "root_path": rp, "enabled": enabled}
                if hit is not None:
                    hid = int(hit["id"])
                    id_maps.mount[old_id] = hid
                    id_maps.mount_kinds[hid] = kind
                    if overwrite:
                        final_nm = _unique_import_name(nm_src, used_names)
                        used_names.add(final_nm)
                        id_maps.mount_names[hid] = final_nm
                        mount_ops["update"].append({"id": hid, "row": {**row_clean, "name": final_nm}, "cred": dict(cred)})
                        actions_by_mod["storage_mounts"].append({"action": "update", "name": final_nm, "detail": f"覆盖更新 {kind.upper()} 挂载{extra_note}"})
                    else:
                        id_maps.mount_names[hid] = str(hit["name"])
                        actions_by_mod["storage_mounts"].append({"action": "keep", "name": str(hit["name"]), "detail": "本机已存在相同挂载，保留本机"})
                else:
                    new_id = next_ids["mount"]
                    next_ids["mount"] += 1
                    final_nm = _unique_import_name(nm_src, used_names)
                    used_names.add(final_nm)
                    id_maps.mount[old_id] = new_id
                    id_maps.mount_names[new_id] = final_nm
                    id_maps.mount_kinds[new_id] = kind
                    mount_ops["insert"].append({"id": new_id, "row": {**row_clean, "name": final_nm}, "cred": dict(cred)})
                    actions_by_mod["storage_mounts"].append({"action": "add", "name": final_nm, "detail": f"新增 {kind.upper()} 挂载 (ID {old_id} → {new_id}){extra_note}"})
            if overwrite:
                for r in existing_mount_rows:
                    if int(r["id"]) not in matched_local_ids:
                        mount_ops["delete"].append({"id": int(r["id"]), "cred_secret_id": str(r.get("cred_secret_id") or "")})
                        existing_mount_map.pop(int(r["id"]), None)
                        actions_by_mod["storage_mounts"].append({"action": "delete", "name": str(r["name"]), "detail": "覆盖模式：删除本机多余存储挂载并销毁密文"})

        # 5) playback: accounts / emby_users / ua_bans
        acc_ops: dict[str, Any] = {"insert": [], "update": [], "delete": []}
        eu_ops: dict[str, Any] = {"upsert": [], "delete": []}
        ua_ops: dict[str, Any] = {"insert": [], "replace_all": overwrite}
        if "playback" in mod_set:
            local_acc_by_ident: dict[str, dict[str, Any]] = {}
            used_acc_names: set[str] = set()
            for r in existing_acc_rows:
                kind_r = str(r.get("kind") or "pool")
                uid_r = ""
                if kind_r != "user" and conn is not None:
                    ck_l = _unseal_local_str(vault, conn, str(r.get("secret_id") or ""), f"server:{kind_r}:{r.get('uid_hash') or ''}")
                    uid_r = parse_cookie_meta(ck_l)[0] if ck_l else ""
                local_acc_by_ident[_account_identity(r, uid_r)] = r
                if not overwrite:
                    used_acc_names.add(str(r["name"]))
            matched_acc_ids: set[int] = set()
            seen_pool_uids: set[str] = set()
            for src in tables_in.get("accounts") or []:
                old_id = int(src.get("id") or 0)
                kind = str(src.get("kind") or "pool").strip().lower()
                nm_src = str(src.get("name") or f"播放账号 #{old_id}")
                ck = str(src.get("cookie") or "").strip()
                uwrap = src.get("user_wrap") if isinstance(src.get("user_wrap"), Mapping) else None
                uid = str(src.get("uid") or "").strip() or (parse_cookie_meta(ck)[0] if ck else "")
                ident = _account_identity(src, uid)
                hit = local_acc_by_ident.get(ident)
                if hit is not None:
                    matched_acc_ids.add(int(hit["id"]))
                if kind != "user":
                    if not ck:
                        actions_by_mod["playback"].append({"action": "skip", "name": f"账号:{nm_src}", "detail": "缺少 Cookie，跳过"})
                        continue
                    if effective_master_uid and uid and uid == effective_master_uid:
                        actions_by_mod["playback"].append({"action": "skip", "name": f"账号:{nm_src}", "detail": "与 115 主账号 UID 相同，按隔离红线跳过"})
                        continue
                    if uid and uid in claimed_p115_uids:
                        actions_by_mod["playback"].append({"action": "skip", "name": f"账号:{nm_src}", "detail": "与 115 副号 UID 冲突，跳过"})
                        continue
                    if uid and uid in seen_pool_uids:
                        actions_by_mod["playback"].append({"action": "skip", "name": f"账号:{nm_src}", "detail": "重复 UID 小号，跳过"})
                        continue
                    if uid:
                        seen_pool_uids.add(uid)
                else:
                    if not uwrap:
                        actions_by_mod["playback"].append({"action": "skip", "name": f"自备号:{nm_src}", "detail": "缺少用户密码封装包，跳过"})
                        continue
                if hit is not None:
                    hid = int(hit["id"])
                    id_maps.account[old_id] = hid
                    if overwrite:
                        final_nm = _unique_import_name(nm_src, used_acc_names)
                        used_acc_names.add(final_nm)
                        acc_ops["update"].append({"id": hid, "row": {**src, "name": final_nm}, "uid": uid, "cookie": ck, "user_wrap": dict(uwrap) if uwrap else None, "old_secret_id": str(hit.get("secret_id") or "")})
                        note = "覆盖更新（用户需用原 Emby 密码重登一次恢复设备令牌）" if kind == "user" else "覆盖更新小号配置与凭据"
                        actions_by_mod["playback"].append({"action": "update", "name": f"账号:{final_nm}", "detail": note})
                    else:
                        actions_by_mod["playback"].append({"action": "keep", "name": f"账号:{hit['name']}", "detail": "本机已存在相同播放账号，保留本机"})
                else:
                    new_id = next_ids["account"]
                    next_ids["account"] += 1
                    final_nm = _unique_import_name(nm_src, used_acc_names)
                    used_acc_names.add(final_nm)
                    id_maps.account[old_id] = new_id
                    acc_ops["insert"].append({"id": new_id, "row": {**src, "name": final_nm}, "uid": uid, "cookie": ck, "user_wrap": dict(uwrap) if uwrap else None})
                    note = f"新增自备号（换机后用户需用原 Emby 密码重登一次解锁）" if kind == "user" else f"新增 {kind} 账号 (ID {old_id} → {new_id})"
                    actions_by_mod["playback"].append({"action": "add", "name": f"账号:{final_nm}", "detail": note})
            if overwrite:
                for r in existing_acc_rows:
                    if int(r["id"]) not in matched_acc_ids:
                        acc_ops["delete"].append({"id": int(r["id"]), "secret_id": str(r.get("secret_id") or "")})
                        existing_acc_ids.discard(int(r["id"]))
                        actions_by_mod["playback"].append({"action": "delete", "name": f"账号:{r['name']}", "detail": "覆盖模式：删除本机多余播放账号并销毁密文"})

            # emby_users（assigned 缺账号时严格跳过，绝不静默降级为 pool）
            local_eu_by_id = {str(r["emby_user_id"]): r for r in existing_eu_rows}
            matched_eu_ids: set[str] = set()
            for u in tables_in.get("emby_users") or []:
                euid = str(u.get("emby_user_id") or "").strip()
                if not euid:
                    continue
                if euid in local_eu_by_id:
                    matched_eu_ids.add(euid)
                mode = str(u.get("mode") or "pool")
                old_aid = u.get("assigned_account_id")
                new_aid: Optional[int] = None
                if old_aid is not None and str(old_aid).strip() != "":
                    oa = int(old_aid)
                    if oa in id_maps.account:
                        new_aid = id_maps.account[oa]
                    elif options.is_snapshot_restore and oa in existing_acc_ids:
                        new_aid = oa
                if mode == "assigned" and new_aid is None:
                    actions_by_mod["playback"].append({"action": "skip", "name": f"用户:{u.get('name') or euid}", "detail": f"assigned 模式缺少绑定账号 (原 ID={old_aid})，跳过不降级"})
                    continue
                if euid in local_eu_by_id and not overwrite:
                    actions_by_mod["playback"].append({"action": "keep", "name": f"用户:{u.get('name') or euid}", "detail": "本机已存在该 Emby 用户策略，保留本机"})
                else:
                    eu_ops["upsert"].append({**u, "assigned_account_id": new_aid})
                    actions_by_mod["playback"].append({"action": "update" if euid in local_eu_by_id else "add", "name": f"用户:{u.get('name') or euid}", "detail": f"策略={mode}"})
            if overwrite:
                for euid, r in local_eu_by_id.items():
                    if euid not in matched_eu_ids:
                        eu_ops["delete"].append(euid)
                        actions_by_mod["playback"].append({"action": "delete", "name": f"用户:{r.get('name') or euid}", "detail": "覆盖模式：删除本机多余用户策略"})

            # ua_bans
            existing_ua_set = {(str(r.get("emby_user_id") or ""), str(r.get("ua_pattern") or "")) for r in existing_ua_rows}
            for ub in tables_in.get("ua_bans") or []:
                pat = str(ub.get("ua_pattern") or "").strip()
                euid = str(ub.get("emby_user_id") or "").strip()
                if not pat:
                    continue
                if not overwrite and (euid, pat) in existing_ua_set:
                    continue
                ua_ops["insert"].append({"emby_user_id": euid, "ua_pattern": pat, "reason": str(ub.get("reason") or "")})

        # 6) backup_rules（重映射端点 ID + 路径检查 + 暂停自动任务 + _validate_rule_fields 强校验）
        rule_ops: dict[str, Any] = {"insert": [], "update": [], "delete": []}
        if "backup_rules" in mod_set:
            local_by_name = {str(r["name"]): r for r in existing_rule_rows}
            matched_rule_ids: set[int] = set()
            for src in tables_in.get("backup_rules") or []:
                nm = str(src.get("name") or "").strip()
                if not nm:
                    continue
                hit = local_by_name.get(nm)
                if hit is not None:
                    matched_rule_ids.add(int(hit["id"]))
                opts_r = src.get("options") if isinstance(src.get("options"), Mapping) else {}
                src_ep_raw = opts_r.get("src_endpoint")
                dst_ep_raw = opts_r.get("dst_endpoint")
                src_ep, err_s = remap_endpoint(
                    src_ep_raw, id_maps, options.path_rules,
                    existing_gd=existing_gd_map, existing_p115=existing_p115_map, existing_mounts=existing_mount_map,
                    allow_existing_fallback=options.is_snapshot_restore,
                )
                if src_ep is None:
                    actions_by_mod["backup_rules"].append({"action": "skip", "name": nm, "detail": f"源端点依赖缺失：{err_s}"})
                    continue
                dst_ep, err_d = remap_endpoint(
                    dst_ep_raw, id_maps, options.path_rules,
                    existing_gd=existing_gd_map, existing_p115=existing_p115_map, existing_mounts=existing_mount_map,
                    allow_existing_fallback=options.is_snapshot_restore,
                )
                if dst_ep is None:
                    actions_by_mod["backup_rules"].append({"action": "skip", "name": nm, "detail": f"目标端点依赖缺失：{err_d}"})
                    continue

                # 若源/目标直指本机路径，校验受保护目录与存在性
                orig_enabled = bool(src.get("enabled", True))
                eff_enabled = orig_enabled
                extra_notes: list[str] = []
                blocked_local = False
                for role_lbl, ep_chk in (("源", src_ep), ("目标", dst_ep)):
                    if ep_chk.get("kind") == "local" and int(ep_chk.get("mount_id") or 0) <= 0:
                        lp_str = str(ep_chk.get("path") or ep_chk.get("id") or "")
                        blk, why_b = lbs.is_blocked(lp_str)
                        if blk:
                            actions_by_mod["backup_rules"].append({"action": "skip", "name": nm, "detail": f"{role_lbl}目录受保护拦截 ({lp_str}): {why_b}"})
                            blocked_local = True
                            break
                        if role_lbl == "源" and not Path(lp_str).exists():
                            eff_enabled = False
                            extra_notes.append(f"源目录 {lp_str} 暂不存在，已停用")
                if blocked_local:
                    continue

                uses_master = (
                    (src_ep.get("kind") == "115" and int(src_ep.get("account_id") or 0) == 0)
                    or (dst_ep.get("kind") == "115" and int(dst_ep.get("account_id") or 0) == 0)
                )
                if uses_master and master_uid_mismatch and not options.allow_uid_mismatch:
                    eff_enabled = False
                    extra_notes.append("115 主账号 UID 不一致，已停用待核对目标 CID")
                elif eff_enabled and options.pause_automation:
                    eff_enabled = False
                    paused_automation["backup_rules"].append(nm)
                    extra_notes.append("已按安全策略默认暂停")

                rule_payload = {
                    "name": nm,
                    "enabled": eff_enabled,
                    "src_endpoint": src_ep,
                    "dst_endpoint": dst_ep,
                    "transfer_mode": src.get("transfer_mode") or "rapid_then_upload",
                    "sync_mode": src.get("sync_mode") or "copy",
                    "conflict": src.get("conflict") or "replace",
                    "dir_mode": src.get("dir_mode") or "contents",
                    "filters": src.get("filters") or {},
                    "schedule_kind": src.get("schedule_kind") or "manual",
                    "cron": src.get("cron") or "",
                    "interval_min": int(src.get("interval_min") or 60),
                    "options": {
                        "clean_empty_dirs": bool(opts_r.get("clean_empty_dirs", True)),
                        "concurrency": int(opts_r.get("concurrency") or 4),
                        "skip_if_running": bool(opts_r.get("skip_if_running", True)),
                    },
                }
                try:
                    _validate_rule_fields(rule_payload)
                except BackupRuleError as exc:
                    actions_by_mod["backup_rules"].append({"action": "skip", "name": nm, "detail": f"规则校验未通过：{exc}"})
                    continue

                hit = local_by_name.get(nm)
                if hit is not None:
                    matched_rule_ids.add(int(hit["id"]))
                    if overwrite:
                        rule_ops["update"].append({"id": int(hit["id"]), "payload": rule_payload})
                        actions_by_mod["backup_rules"].append({"action": "update", "name": nm, "detail": "覆盖更新规则" + (f"（{'；'.join(extra_notes)}）" if extra_notes else "")})
                    else:
                        actions_by_mod["backup_rules"].append({"action": "keep", "name": nm, "detail": "本机已存在同名规则，保留本机"})
                else:
                    new_rid = next_ids["rule"]
                    next_ids["rule"] += 1
                    rule_ops["insert"].append({"id": new_rid, "payload": rule_payload})
                    actions_by_mod["backup_rules"].append({"action": "add", "name": nm, "detail": "新增备份规则" + (f"（{'；'.join(extra_notes)}）" if extra_notes else "")})
            if overwrite:
                for r in existing_rule_rows:
                    if int(r["id"]) not in matched_rule_ids:
                        rule_ops["delete"].append(int(r["id"]))
                        actions_by_mod["backup_rules"].append({"action": "delete", "name": str(r["name"]), "detail": "覆盖模式：删除本机多余备份规则"})

        # 7) drive_prefs (dir_cache_policies & drive_pins)
        pol_ops: dict[str, Any] = {"upsert": [], "replace_all": overwrite}
        pin_ops: dict[str, Any] = {"upsert": [], "replace_all": overwrite}
        if "drive_prefs" in mod_set:
            local_pol_keys = {(str(r["provider"]), str(r["folder_id"])) for r in existing_pol_rows}
            for pol in tables_in.get("dir_cache_policies") or []:
                prov_old = str(pol.get("provider") or "")
                fid = str(pol.get("folder_id") or "")
                if prov_old == "115" and master_uid_mismatch and not options.allow_uid_mismatch:
                    actions_by_mod["drive_prefs"].append({"action": "skip", "name": f"缓存策略:{fid}", "detail": "115 主账号 UID 不一致，跳过旧 CID 缓存策略"})
                    continue
                prov_new = remap_provider(
                    prov_old, id_maps,
                    existing_gd=existing_gd_map, existing_p115=existing_p115_map, existing_mounts=existing_mount_map,
                    allow_existing_fallback=options.is_snapshot_restore,
                )
                if not prov_new:
                    actions_by_mod["drive_prefs"].append({"action": "skip", "name": f"缓存策略:{prov_old}/{fid}", "detail": "所依赖云盘未导入，跳过"})
                    continue
                if not overwrite and (prov_new, fid) in local_pol_keys:
                    actions_by_mod["drive_prefs"].append({"action": "keep", "name": f"缓存策略:{prov_new}/{fid}", "detail": "保留本机策略"})
                else:
                    pol_ops["upsert"].append({"provider": prov_new, "folder_id": fid, "ttl_sec": max(0, int(pol.get("ttl_sec") or 0))})
                    actions_by_mod["drive_prefs"].append({"action": "update" if (prov_new, fid) in local_pol_keys else "add", "name": f"缓存策略:{prov_new}/{fid}", "detail": f"TTL={pol.get('ttl_sec')}s"})

            local_pin_keys = {(str(r["provider"]), str(r["folder_id"])) for r in existing_pin_rows}
            pin_budget = MAX_DRIVE_PINS if overwrite else max(0, MAX_DRIVE_PINS - len(existing_pin_rows))
            for pin in tables_in.get("drive_pins") or []:
                prov_old = str(pin.get("provider") or "")
                fid = str(pin.get("folder_id") or "")
                pnm = str(pin.get("name") or fid)
                if prov_old == "115" and master_uid_mismatch and not options.allow_uid_mismatch:
                    actions_by_mod["drive_prefs"].append({"action": "skip", "name": f"快捷目录:{pnm}", "detail": "115 主账号 UID 不一致，跳过"})
                    continue
                prov_new = remap_provider(
                    prov_old, id_maps,
                    existing_gd=existing_gd_map, existing_p115=existing_p115_map, existing_mounts=existing_mount_map,
                    allow_existing_fallback=options.is_snapshot_restore,
                )
                if not prov_new:
                    actions_by_mod["drive_prefs"].append({"action": "skip", "name": f"快捷目录:{pnm}", "detail": "所依赖存储未导入，跳过"})
                    continue
                # 本地挂载快捷目录同步应用路径映射
                if prov_new.startswith("local:") and fid:
                    # drive_pins 对挂载存的是相对 root_path 的相对路径，无需替换盘符前缀
                    pass
                new_did = 0
                if prov_new.startswith("gd:"):
                    new_did = int(prov_new.split(":", 1)[1])
                if not overwrite and (prov_new, fid) in local_pin_keys:
                    actions_by_mod["drive_prefs"].append({"action": "keep", "name": f"快捷目录:{pnm}", "detail": "保留本机快捷目录"})
                else:
                    if (prov_new, fid) not in local_pin_keys:
                        if pin_budget <= 0:
                            actions_by_mod["drive_prefs"].append({"action": "skip", "name": f"快捷目录:{pnm}", "detail": f"已达 {MAX_DRIVE_PINS} 条快捷目录上限，跳过"})
                            continue
                        pin_budget -= 1
                    pin_ops["upsert"].append({
                        "provider": prov_new,
                        "drive_id": new_did,
                        "corpus": str(pin.get("corpus") or ""),
                        "shared_drive_id": str(pin.get("shared_drive_id") or ""),
                        "folder_id": fid,
                        "name": pnm,
                        "path": pin.get("path") if isinstance(pin.get("path"), list) else [],
                        "sort_order": int(pin.get("sort_order") or 0),
                    })
                    actions_by_mod["drive_prefs"].append({"action": "update" if (prov_new, fid) in local_pin_keys else "add", "name": f"快捷目录:{pnm}", "detail": prov_new})

        # 8) config.json 候选构建（严格保留本机绑定字段 + 路径映射 + URL 覆写 + 自动任务暂停）
        candidate_raw = copy.deepcopy(local_raw)
        config_touched = False
        changed_mapping_names: list[str] = []

        if "sync_settings" in mod_set and apply_params:
            config_touched = True
            reserved = {"mappings", "tidy", "webhook", "telegram", "emby_delete", "gateway", "proxy", "db_path", "log_dir"}
            for k, v in cfg_in.items():
                if k in reserved or k in LOCAL_ONLY_TOP_KEYS:
                    continue
                if isinstance(v, Mapping):
                    cur_sub = copy.deepcopy(candidate_raw.get(k)) if isinstance(candidate_raw.get(k), Mapping) else {}
                    keep_keys = LOCAL_ONLY_SUB_KEYS.get(k, frozenset())
                    merged_sub = copy.deepcopy(dict(v))
                    for lk in keep_keys:
                        if lk in cur_sub:
                            merged_sub[lk] = cur_sub[lk]
                        else:
                            merged_sub.pop(lk, None)
                    if k == "account":
                        # 保留本机 auth_cookie_path（除非包里显式禁用或正在导入续登母 Cookie）
                        if merged_sub.get("auth_cookie_path") is False:
                            pass
                        elif "auth_cookie_path" in cur_sub:
                            merged_sub["auth_cookie_path"] = cur_sub["auth_cookie_path"]
                        else:
                            merged_sub.pop("auth_cookie_path", None)
                    elif k == "web":
                        # 定时计划按 list_strategy 合并或覆盖
                        inc_scheds = [copy.deepcopy(x) for x in (v.get("schedules") or []) if isinstance(x, Mapping)]
                        cur_scheds = [copy.deepcopy(x) for x in (cur_sub.get("schedules") or []) if isinstance(x, Mapping)]
                        final_scheds: list[dict[str, Any]] = []
                        if overwrite:
                            for sc in inc_scheds:
                                if sc.get("enabled", True) and options.pause_automation:
                                    sc["enabled"] = False
                                    paused_automation["schedules"].append(str(sc.get("name") or sc.get("id") or ""))
                                final_scheds.append(sc)
                        else:
                            cur_names = {str(s.get("name") or "") for s in cur_scheds}
                            final_scheds.extend(cur_scheds)
                            for sc in inc_scheds:
                                sn = str(sc.get("name") or "")
                                if sn and sn in cur_names:
                                    continue
                                if sc.get("enabled", True) and options.pause_automation:
                                    sc["enabled"] = False
                                    paused_automation["schedules"].append(sn)
                                final_scheds.append(sc)
                        merged_sub["schedules"] = final_scheds
                    elif k == "life":
                        if merged_sub.get("enabled") and options.pause_automation:
                            merged_sub["enabled"] = False
                            paused_automation["life"] = True
                    elif k == "metadata":
                        if merged_sub.get("upload_enabled") and options.pause_automation:
                            merged_sub["upload_enabled"] = False
                            paused_automation["metadata_upload"] = True
                    candidate_raw[k] = merged_sub
                else:
                    candidate_raw[k] = copy.deepcopy(v)
            actions_by_mod["sync_settings"].append(
                {"action": "update", "name": "核心同步/Emby/限额/实时增量参数", "detail": "采用迁移包参数（本机路径与端口保留）"}
            )
        elif "sync_settings" in mod_set:
            actions_by_mod["sync_settings"].append({"action": "keep", "name": "核心参数", "detail": "策略为保留本机参数"})

        # 主账号续登母 Cookie 路径显式写回（修复 auth_cookie_path 为空时客户端读不到的既有问题）
        if master_op is not None:
            config_touched = True
            acc_sec = dict(candidate_raw.get("account") or {}) if isinstance(candidate_raw.get("account"), Mapping) else {}
            if master_op["auth_cookie_disabled"]:
                acc_sec["auth_cookie_path"] = False
            elif master_op["auth_cookie"]:
                cur_auth = acc_sec.get("auth_cookie_path")
                if not isinstance(cur_auth, str) or not cur_auth.strip():
                    ck_raw_p = str(acc_sec.get("cookie_path") or "cookies-115.txt")
                    acc_sec["auth_cookie_path"] = str(Path(ck_raw_p).with_name("auth-cookie-115.txt"))
            candidate_raw["account"] = acc_sec

        if "mappings" in mod_set:
            config_touched = True
            cur_maps = [copy.deepcopy(m) for m in (candidate_raw.get("mappings") or []) if isinstance(m, Mapping)]
            cur_by_name = {str(m.get("name") or ""): m for m in cur_maps}
            inc_maps = [copy.deepcopy(m) for m in (cfg_in.get("mappings") or []) if isinstance(m, Mapping)]
            final_maps: list[dict[str, Any]] = []
            matched_mnames: set[str] = set()
            if not overwrite:
                final_maps.extend(cur_maps)
            for m in inc_maps:
                mn = str(m.get("name") or "").strip()
                if not mn:
                    continue
                if mn in cur_by_name:
                    matched_mnames.add(mn)
                lr = map_path(str(m.get("local_root") or ""), options.path_rules, target_os=tgt_os)
                m["local_root"] = lr
                blk, why_b = lbs.is_blocked(lr)
                if blk:
                    if overwrite and mn in cur_by_name:
                        final_maps.append(cur_by_name[mn])
                    actions_by_mod["mappings"].append({"action": "skip", "name": mn, "detail": f"本地路径命中受保护目录 ({lr}): {why_b}"})
                    continue
                cloud_v = str(m.get("cloud") or "").strip()
                extra = ""
                if master_uid_mismatch and not options.allow_uid_mismatch and cloud_v.isdigit():
                    m["enabled"] = False
                    extra = "（115 主账号 UID 不一致且为数字 CID，已停用导入）"
                if mn in cur_by_name:
                    matched_mnames.add(mn)
                    if overwrite:
                        final_maps.append(m)
                        if str(cur_by_name[mn].get("cloud") or "") != cloud_v:
                            changed_mapping_names.append(mn)
                        actions_by_mod["mappings"].append({"action": "update", "name": mn, "detail": f"覆盖映射 → {lr}{extra}"})
                    else:
                        actions_by_mod["mappings"].append({"action": "keep", "name": mn, "detail": "本机已存在同名映射，保留本机"})
                else:
                    final_maps.append(m)
                    changed_mapping_names.append(mn)
                    actions_by_mod["mappings"].append({"action": "add", "name": mn, "detail": f"新增映射 → {lr}{extra}"})
            if overwrite:
                for mn in cur_by_name:
                    if mn not in matched_mnames:
                        changed_mapping_names.append(mn)
                        actions_by_mod["mappings"].append({"action": "delete", "name": mn, "detail": "覆盖模式：删除本机多余映射"})
            candidate_raw["mappings"] = final_maps

        tidy_overrides_op: Optional[dict[str, Any]] = None
        if "tidy" in mod_set and apply_params:
            if isinstance(cfg_in.get("tidy"), Mapping):
                config_touched = True
                cur_td = copy.deepcopy(candidate_raw.get("tidy")) if isinstance(candidate_raw.get("tidy"), Mapping) else {}
                new_td = copy.deepcopy(dict(cfg_in["tidy"]))
                cur_mdb = cur_td.get("metadb") if isinstance(cur_td.get("metadb"), Mapping) else {}
                new_mdb = dict(new_td.get("metadb") or {}) if isinstance(new_td.get("metadb"), Mapping) else {}
                for mk in LOCAL_ONLY_TIDY_METADB_KEYS:
                    if mk in cur_mdb:
                        new_mdb[mk] = copy.deepcopy(cur_mdb[mk])
                    else:
                        new_mdb.pop(mk, None)
                new_td["metadb"] = new_mdb
                candidate_raw["tidy"] = new_td
                actions_by_mod["tidy"].append({"action": "update", "name": "媒体整理设置与合并路由", "detail": "采用迁移包参数（本机离线元数据库路径保留，请按需重选离线库）"})
            elif options.is_snapshot_restore and "tidy" in candidate_raw:
                config_touched = True
                candidate_raw.pop("tidy", None)
            if isinstance(files_in.get("tidy_overrides"), Mapping):
                tidy_overrides_op = copy.deepcopy(dict(files_in["tidy_overrides"]))
                actions_by_mod["tidy"].append({"action": "update", "name": "人工别名规则 (overrides.json)", "detail": "导入别名映射规则"})
            elif options.is_snapshot_restore:
                tidy_overrides_op = {"__delete__": True}
        elif "tidy" in mod_set:
            actions_by_mod["tidy"].append({"action": "keep", "name": "媒体智能整理配置", "detail": "策略为保留本机参数"})

        if "integrations" in mod_set and apply_params:
            config_touched = True
            for sec in ("webhook", "emby_delete", "telegram"):
                if isinstance(cfg_in.get(sec), Mapping):
                    val = copy.deepcopy(dict(cfg_in[sec]))
                    if sec == "emby_delete" and val.get("enabled") and options.pause_automation:
                        val["enabled"] = False
                        paused_automation["emby_delete"] = True
                    if sec == "telegram" and val.get("commands") and options.pause_automation:
                        val["commands"] = False
                        paused_automation["telegram_commands"] = True
                    candidate_raw[sec] = val
                elif options.is_snapshot_restore:
                    candidate_raw.pop(sec, None)
            actions_by_mod["integrations"].append(
                {"action": "update", "name": "Telegram / Webhook / Emby 删片联动", "detail": "采用迁移包配置" + ("（删片联动与机器人命令已默认暂停）" if (paused_automation["emby_delete"] or paused_automation["telegram_commands"]) else "")}
            )
        elif "integrations" in mod_set:
            actions_by_mod["integrations"].append({"action": "keep", "name": "通知与联动", "detail": "策略为保留本机参数"})

        if "playback" in mod_set and apply_params:
            for sec in ("gateway", "proxy"):
                if isinstance(cfg_in.get(sec), Mapping):
                    config_touched = True
                    cur_s = copy.deepcopy(candidate_raw.get(sec)) if isinstance(candidate_raw.get(sec), Mapping) else {}
                    new_s = copy.deepcopy(dict(cfg_in[sec]))
                    for lk in LOCAL_ONLY_SUB_KEYS.get(sec, frozenset()):
                        if lk in cur_s:
                            new_s[lk] = cur_s[lk]
                        else:
                            new_s.pop(lk, None)
                    candidate_raw[sec] = new_s
                elif options.is_snapshot_restore:
                    config_touched = True
                    candidate_raw.pop(sec, None)
            actions_by_mod["playback"].append({"action": "update", "name": "网关与播放反代业务参数", "detail": "采用迁移包参数（监听 host/port 与 vault_key_path 保留本机）"})

        # 仅在参数策略为 apply 且所属模块已勾选时，才应用用户在预演向导中显式改写的 URL 字段
        _url_owner = {
            "base_url": "sync_settings",
            "emby.url": "sync_settings",
            "web.gateway_url": "sync_settings",
            "proxy.emby_url": "playback",
            "proxy.external_emby_url": "playback",
            "proxy.proxy_url": "playback",
            "tidy.proxy": "tidy",
            "telegram.api_base": "integrations",
            "telegram.proxy": "integrations",
        }
        if apply_params:
            for dotted, new_val in options.url_overrides.items():
                owner_m = _url_owner.get(dotted)
                if owner_m and owner_m not in mod_set:
                    continue
                config_touched = True
                set_nested(candidate_raw, dotted, new_val)

        # 强校验候选 config.json（映射重叠、Cron、Emby/Webhook/Telegram 等全部规则）
        if config_touched and not blocking_errors:
            cfg_err = _validate_candidate_config(candidate_raw, cfg.config_path)
            if cfg_err:
                blocking_errors.append(f"合并后配置未通过校验：{cfg_err}")

        # web_auth
        web_auth_op: Optional[dict[str, Any]] = None
        if "web_auth" in mod_set:
            wa_in = files_in.get("web_auth") if isinstance(files_in.get("web_auth"), Mapping) else {}
            ph = str(wa_in.get("password_hash") or "").strip()
            if ph.startswith("pbkdf2_sha256$"):
                web_auth_op = {"password_hash": ph}
                actions_by_mod["web_auth"].append({"action": "update", "name": "面板管理员登录密码", "detail": "导入旧机密码哈希（导入后当前会话将失效，需用旧机密码重登）"})
            else:
                actions_by_mod["web_auth"].append({"action": "skip", "name": "面板管理员登录密码", "detail": "迁移包中未包含有效密码哈希"})

        # 汇总待核对 URL（严格脱敏 user:pass@，绝不向浏览器回传代理明文密码）
        review_urls = []
        for dotted, label in REVIEW_URL_SPECS:
            owner_m = _url_owner.get(dotted)
            if owner_m and owner_m not in mod_set:
                continue
            val_cand = str(get_nested(candidate_raw, dotted, "") or "").strip()
            val_local = str(get_nested(local_raw, dotted, "") or "").strip()
            red_cand = redact_url_userinfo(val_cand)
            red_local = redact_url_userinfo(val_local)
            if red_cand or red_local:
                review_urls.append({
                    "key": dotted,
                    "label": label,
                    "value": red_cand,
                    "local_value": red_local,
                    "display_value": red_cand,
                    "has_auth": bool(val_cand and red_cand != val_cand),
                    "changed": red_cand != red_local,
                })

        # 判断哪些服务在导入后需要重启才能 100% 生效
        restart_reasons: list[str] = []
        if master_op is not None or ("playback" in mod_set and apply_params) or ("sync_settings" in mod_set and apply_params):
            old_gw = local_raw.get("gateway") or {}
            new_gw = candidate_raw.get("gateway") or {}
            if master_op is not None or old_gw != new_gw or (local_raw.get("account") or {}).get("rate") != (candidate_raw.get("account") or {}).get("rate"):
                restart_reasons.append("8098 MediaInfo 网关（主账号凭据、限速或缓存参数已变更，需重启网关进程）")
        if "playback" in mod_set and apply_params:
            old_lcm = (local_raw.get("proxy") or {}).get("link_cache_max")
            new_lcm = (candidate_raw.get("proxy") or {}).get("link_cache_max")
            if old_lcm != new_lcm:
                restart_reasons.append("8097 播放反代服务（link_cache_max 仅启动时读取，需重启反代进程）")

        summary_counts = {"add": 0, "update": 0, "keep": 0, "delete": 0, "skip": 0}
        for acts in actions_by_mod.values():
            for a in acts:
                k = str(a.get("action") or "")
                if k in summary_counts:
                    summary_counts[k] += 1

        plan_ops = {
            "modules": list(options.modules),
            "list_strategy": options.list_strategy,
            "param_strategy": options.param_strategy,
            "config_touched": config_touched,
            "candidate_config_raw": candidate_raw if config_touched else None,
            "master_cred": master_op,
            "tidy_overrides": tidy_overrides_op,
            "web_auth": web_auth_op,
            "cloud_drives": gd_ops,
            "p115_accounts": p115_ops,
            "storage_mounts": mount_ops,
            "backup_rules": rule_ops,
            "dir_cache_policies": pol_ops,
            "drive_pins": pin_ops,
            "accounts": acc_ops,
            "emby_users": eu_ops,
            "ua_bans": ua_ops,
            "changed_mapping_names": changed_mapping_names,
            "master_uid_changed": bool(master_op is not None and master_op.get("uid") and master_op.get("uid") != local_master_uid),
            "paused_automation": paused_automation,
            "restart_reasons": restart_reasons,
            "blocking_errors": blocking_errors,
        }

        digest_src = json.dumps(
            {"fp": state_fp, "opts": options.modules, "ls": options.list_strategy, "ps": options.param_strategy, "summary": summary_counts, "actions": actions_by_mod},
            ensure_ascii=False,
            sort_keys=True,
        )
        plan_digest = hashlib.sha256(digest_src.encode("utf-8")).hexdigest()[:24]

        has_paused_any = bool(
            paused_automation["schedules"]
            or paused_automation["backup_rules"]
            or paused_automation["life"]
            or paused_automation["emby_delete"]
            or paused_automation["metadata_upload"]
            or paused_automation["telegram_commands"]
        )
        preview = {
            "plan_digest": plan_digest,
            "state_fingerprint": state_fp,
            "can_apply": len(blocking_errors) == 0,
            "blocking_errors": blocking_errors,
            "warnings": warnings,
            "summary": summary_counts,
            "actions_by_module": actions_by_mod,
            "local_paths": local_paths_info,
            "review_urls": review_urls,
            "master_uid_mismatch": master_uid_mismatch,
            "paused_automation": paused_automation,
            "has_paused_automation": has_paused_any,
            "restart_reasons": restart_reasons,
            "source_os": src_os,
            "target_os": tgt_os,
        }
        return ImportPlan(
            options=options,
            state_fingerprint=state_fp,
            plan_digest=plan_digest,
            preview=preview,
            ops=plan_ops,
        )
    finally:
        if conn is not None:
            conn.close()


__all__ = [
    "ImportOptions",
    "ImportPlan",
    "compute_state_fingerprint",
    "build_plan",
]
