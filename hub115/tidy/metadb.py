# -*- coding: utf-8 -*-
"""
离线元数据源（MetaDB v2：公共元数据包 + 可选指纹包 + 本机叠加层）全生命周期管理：
  - 状态检测（30 秒缓存 + 只读短连接 + PRAGMA trusted_schema=OFF + immutable 回退）
  - 完整性、防触发器与公开库防泄漏审计闸门（audit_public_db）
  - 支持 v2 目录布局（如 /mnt/ctmdb）与托管多版本切换（公共库更换永不触碰 ctmdb_local.sqlite，彻底取消 migrate_sink）
  - v1.x 单文件旧库只读兼容一个周期，面板提示转换为 v2
  - 内置轻量 Outbox 幂等导入器（供主机定时吸收 SMB 客户端投递的 outbox/*.jsonl）
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from ..core.config import HubConfig
from .engine.metadb_schema_v2 import (
    DEFAULT_LOCAL_FILENAME,
    EMPTY_FILE_SHA1,
    LOCAL_OVERLAY_DDL,
    LOCAL_OVERLAY_FTS_DDL,
    PUBLIC_FP_REQUIRED_TABLES,
    PUBLIC_META_REQUIRED_TABLES,
    ROLE_LOCAL_OVERLAY,
    ROLE_PUBLIC_FP,
    ROLE_PUBLIC_META,
    SCHEMA_VERSION_V2,
    SQLITE_MAGIC,
    audit_public_db,
    detect_db_schema_version,
    extract_quality_fields,
    iso_to_date,
    now_iso,
    open_sqlite_ro_safe,
    resolve_metadb_layout,
)
from .engine.textnorm import db_norm_key
from .guards import TidyError
from .settings import (
    get_tidy_paths,
    is_safe_managed_filename,
    resolve_active_metadb_args,
    resolve_active_metadb_path,
)

_STATUS_LOCK = threading.Lock()
_STATUS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_STATUS_TTL = 30.0
_OUTBOX_LOCK = threading.Lock()


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ts_slug() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def invalidate_metadb_status_cache() -> None:
    with _STATUS_LOCK:
        _STATUS_CACHE.clear()


def check_fts5_trigram() -> tuple[bool, str]:
    """探测当前 SQLite 编译版本是否支持 FTS5 trigram 分词器（需 SQLite >= 3.34）。"""
    ver = sqlite3.sqlite_version
    try:
        with contextlib.closing(sqlite3.connect(":memory:")) as conn:
            conn.execute("CREATE VIRTUAL TABLE _t USING fts5(x, tokenize='trigram')")
            return True, ver
    except sqlite3.Error:
        return False, ver


def _read_manifest(manifest_path: Path) -> dict[str, Any]:
    if not manifest_path.is_file():
        return {"versions": {}}
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("versions"), dict):
            return data
    except Exception:
        pass
    return {"versions": {}}


def _write_manifest(manifest_path: Path, data: dict[str, Any]) -> None:
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = manifest_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, manifest_path)


def record_manifest_version(
    cfg: HubConfig,
    filename: str,
    *,
    origin: str,
    dataset_role: str = ROLE_PUBLIC_META,
    source_url_masked: str = "",
    sha256: str = "",
    stats: Optional[dict[str, Any]] = None,
) -> None:
    paths = get_tidy_paths(cfg, ensure=True)
    m = _read_manifest(paths.manifest_path)
    m["versions"][filename] = {
        "file": filename,
        "origin": origin,
        "role": dataset_role,
        "source_url": source_url_masked,
        "sha256": sha256,
        "created_at": _now_iso(),
        "counts": dict((stats or {}).get("counts") or {}),
        "schema": str((stats or {}).get("schema") or ""),
    }
    _write_manifest(paths.manifest_path, m)


def _safe_err_token(raw: Any, max_len: int = 64) -> str:
    s = "".join(ch if (ch.isprintable() and ch not in "<>\"'`") else "_" for ch in str(raw or ""))
    return s[:max_len]


def validate_external_metadb_path(raw_path: str, cfg: HubConfig) -> Path:
    """校验自有本地离线库路径（支持 v2 目录或单个 .sqlite 文件；拒绝 UNC、相对路径与 hub115 自身库）。"""
    s = str(raw_path or "").strip()
    if not s:
        raise TidyError("请填写本地离线库目录或数据库文件绝对路径", status=400)
    if s.startswith(("\\\\", "//")):
        raise TidyError("安全拦截：不支持网络 UNC 共享路径作为离线库路径", status=400)
    p = Path(s).expanduser()
    if not p.is_absolute():
        raise TidyError("本地离线数据库路径必须为绝对路径", status=400)
    try:
        if p.resolve() == cfg.db_path.resolve():
            raise TidyError("离线元数据库不能指向 hub115 自身运行库", status=400)
    except OSError:
        pass
    return p


def compute_metadb_fingerprint(path: str, marker: str = "") -> str:
    """生成稳定离线库实例指纹（真实路径 + inode + 创建标记，不含随写入变化的体积）。"""
    if not path:
        return ""
    p = Path(path)
    if not p.exists():
        return ""
    try:
        st = p.stat()
        real_p = str(p.resolve())
        raw = f"{real_p}|{st.st_ino}|{marker}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    except OSError:
        return ""


def ensure_local_overlay_file(local_path: Path | str) -> Path:
    """确保本机叠加层 ctmdb_local.sqlite 已按 v2 Schema + journal_mode=DELETE 初始化。"""
    p = Path(local_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(str(p), timeout=30)) as conn:
        conn.execute("PRAGMA trusted_schema=OFF;")
        conn.execute("PRAGMA journal_mode=DELETE;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=30000;")
        conn.executescript(LOCAL_OVERLAY_DDL)
        ok_fts, _ = check_fts5_trigram()
        if ok_fts:
            try:
                conn.executescript(LOCAL_OVERLAY_FTS_DDL)
            except sqlite3.Error:
                pass
        ts = _now_iso()
        conn.execute(
            "INSERT OR IGNORE INTO local_info (key, value, updated_at) VALUES ('schema_version', ?, ?)",
            (SCHEMA_VERSION_V2, ts),
        )
        conn.execute(
            "INSERT OR IGNORE INTO local_info (key, value, updated_at) VALUES ('dataset_role', ?, ?)",
            (ROLE_LOCAL_OVERLAY, ts),
        )
        conn.execute(
            "INSERT OR IGNORE INTO local_info (key, value, updated_at) VALUES ('created_at', ?, ?)",
            (ts, ts),
        )
        conn.commit()
    return p


def _verify_single_sqlite(
    p: Path,
    *,
    run_quick_check: bool = True,
    require_no_triggers: bool = True,
    run_public_audit: bool = False,
) -> dict[str, Any]:
    if not p.is_file():
        raise TidyError(f"离线数据库文件不存在: {p}", status=400)
    size = p.stat().st_size
    if size < 4096:
        raise TidyError("文件过小，不是有效的 SQLite 数据库", status=400)
    with open(p, "rb") as fp:
        head = fp.read(16)
    if head != SQLITE_MAGIC:
        raise TidyError("文件头校验失败：不是有效的 SQLite 3 数据库", status=400)

    try:
        conn, immut = open_sqlite_ro_safe(p)
    except sqlite3.Error as exc:
        raise TidyError(f"无法打开 SQLite 数据库: {exc}", status=400) from exc

    with contextlib.closing(conn):
        try:
            if run_quick_check:
                qc_rows = conn.execute("PRAGMA quick_check(10);").fetchall()
                qc_vals = [_safe_err_token(r[0], 120) for r in qc_rows]
                if not qc_vals or qc_vals[0].lower() != "ok":
                    raise TidyError(f"SQLite 完整性校验失败: {'; '.join(qc_vals[:3])}", status=400)

            objs = conn.execute("SELECT type, name FROM sqlite_master").fetchall()
            tables = {str(r[1]) for r in objs if r[0] == "table"}
            triggers = [_safe_err_token(r[1]) for r in objs if r[0] == "trigger"]
            views = [_safe_err_token(r[1]) for r in objs if r[0] == "view"]
            if require_no_triggers and (triggers or views):
                raise TidyError(
                    f"安全拦截：检测到非预期的数据库触发器或视图（triggers={triggers[:3]}, views={views[:3]}），已拒绝",
                    status=400,
                )

            kind = detect_db_schema_version(conn)
            counts = {
                "master": 0,
                "aliases": 0,
                "sha1": 0,
                "live_aliases": 0,
                "local_overrides": 0,
                "local_sha1": 0,
                "public_sha1": 0,
            }
            build_info: dict[str, str] = {}
            warnings: list[str] = []

            if kind == "v2_meta":
                missing = [t for t in PUBLIC_META_REQUIRED_TABLES if t not in tables]
                if missing:
                    raise TidyError(f"v2 公共元数据包缺少核心表: {', '.join(missing)}", status=400)
                counts["master"] = int(conn.execute("SELECT COUNT(*) FROM media_master").fetchone()[0])
                counts["aliases"] = int(conn.execute("SELECT COUNT(*) FROM media_aliases").fetchone()[0])
                for k, v in conn.execute("SELECT key, value FROM dataset_info").fetchall():
                    build_info[str(k)] = str(v)
                has_fts = "media_aliases_fts" in tables
                if not has_fts:
                    warnings.append("未检测到 media_aliases_fts 全文索引，将仅使用精确别名查询")
                schema_label = f"v{build_info.get('schema_version', '2.0')} 公共元数据包"
                role = ROLE_PUBLIC_META
                writable = False  # 公共数据集始终只读
            elif kind == "v2_fp":
                missing = [t for t in PUBLIC_FP_REQUIRED_TABLES if t not in tables]
                if missing:
                    raise TidyError(f"v2 公共指纹包缺少核心表: {', '.join(missing)}", status=400)
                fp_n = int(conn.execute("SELECT COUNT(*) FROM file_fingerprint").fetchone()[0])
                counts["sha1"] = fp_n
                counts["public_sha1"] = fp_n
                for k, v in conn.execute("SELECT key, value FROM dataset_info").fetchall():
                    build_info[str(k)] = str(v)
                has_fts = True
                schema_label = f"v{build_info.get('schema_version', '2.0')} 公共指纹包"
                role = ROLE_PUBLIC_FP
                writable = False
            elif kind == "v2_local":
                if "local_overrides" in tables:
                    counts["local_overrides"] = int(conn.execute("SELECT COUNT(*) FROM local_overrides").fetchone()[0])
                if "local_fingerprint" in tables:
                    lfp = int(conn.execute("SELECT COUNT(*) FROM local_fingerprint WHERE deleted=0").fetchone()[0])
                    counts["local_sha1"] = lfp
                    counts["sha1"] = lfp
                if "local_release_aliases" in tables:
                    counts["live_aliases"] = int(conn.execute("SELECT COUNT(*) FROM local_release_aliases").fetchone()[0])
                if "local_info" in tables:
                    for k, v in conn.execute("SELECT key, value FROM local_info").fetchall():
                        build_info[str(k)] = str(v)
                has_fts = "local_aliases_fts" in tables
                schema_label = "v2.0 本机叠加层"
                role = ROLE_LOCAL_OVERLAY
                writable = (not immut) and os.access(str(p), os.W_OK) and os.access(str(p.parent), os.W_OK)
            elif kind == "v1":
                for req_t in ("media_master", "media_id_map", "media_aliases"):
                    if req_t not in tables:
                        raise TidyError(f"旧版离线库缺少核心表: {req_t}", status=400)
                counts["master"] = int(conn.execute("SELECT COUNT(*) FROM media_master").fetchone()[0])
                counts["aliases"] = int(conn.execute("SELECT COUNT(*) FROM media_aliases").fetchone()[0])
                if "media_file_sha1" in tables:
                    counts["sha1"] = int(conn.execute("SELECT COUNT(*) FROM media_file_sha1").fetchone()[0])
                if "media_release_aliases_live" in tables:
                    counts["live_aliases"] = int(conn.execute("SELECT COUNT(*) FROM media_release_aliases_live").fetchone()[0])
                if "meta_build_info" in tables:
                    for k, v in conn.execute("SELECT key, value FROM meta_build_info").fetchall():
                        build_info[str(k)] = str(v)
                has_fts = "media_aliases_fts" in tables
                schema_label = "v1.x（只读兼容）"
                role = "v1_legacy"
                writable = False
                warnings.append("检测到旧版 v1.x 离线库，当前以只读兼容模式运行（已关闭回写）；建议转换为 MetaDB v2")
            else:
                raise TidyError("无法识别的 SQLite 离线库结构（既非 MetaDB v2 也非兼容 v1.x）", status=400)

            fp_val = compute_metadb_fingerprint(
                str(p),
                build_info.get("content_sha256") or build_info.get("built_at") or build_info.get("created_at") or "",
            )
        except TidyError:
            raise
        except sqlite3.Error as exc:
            raise TidyError(f"校验 SQLite 结构失败: {exc}", status=400) from exc

    if run_public_audit:
        if role not in (ROLE_PUBLIC_META, ROLE_PUBLIC_FP):
            raise TidyError(
                f"安全拦截：公开导入仅接受 Schema v2.0 公共数据集（ctmdb.sqlite / ctmdb_fp.sqlite），实际识别为 {schema_label}",
                status=400,
            )
        rep = audit_public_db(
            p,
            full_text_scan=True,
            scan_json_blobs=True,
            json_blob_sample_limit=2000,
            run_integrity_check=False,  # 上方已按需跑过 quick_check
            verify_content_hash=True,
        )
        if not rep["ok"]:
            first = rep["violations"][0] if rep["violations"] else {"rule": "unknown", "table": "", "column": ""}
            raise TidyError(
                f"防泄漏审计未通过（{first.get('rule')} @ {first.get('table')}.{first.get('column')}），已拒绝导入",
                status=400,
            )

    return {
        "valid": True,
        "kind": kind,
        "role": role,
        "size": size,
        "writable": writable,
        "immutable": immut,
        "schema": schema_label,
        "has_fts": has_fts,
        "counts": counts,
        "build_info": build_info,
        "fingerprint": fp_val,
        "warnings": warnings,
    }


def verify_sqlite_file(
    path: Path | str,
    *,
    run_quick_check: bool = True,
    require_no_triggers: bool = True,
    run_public_audit: bool = False,
) -> dict[str, Any]:
    """
    校验离线元数据库文件或 v2 目录的合法性、完整性与安全性，返回结构化统计。
    校验不通过直接抛出 TidyError(status=400)。
    """
    p = Path(path)
    if p.is_dir():
        layout = resolve_metadb_layout(str(p))
        present = [x for x in (layout.meta_path, layout.fp_path, layout.local_path) if x and os.path.isfile(x)]
        if not present:
            raise TidyError(f"目录 {p} 中未找到 ctmdb.sqlite / ctmdb_fp.sqlite / ctmdb_local.sqlite", status=400)
        tot_size = 0
        agg_counts = {
            "master": 0, "aliases": 0, "sha1": 0, "live_aliases": 0,
            "local_overrides": 0, "local_sha1": 0, "public_sha1": 0,
        }
        warnings: list[str] = []
        has_fts = False
        local_writable = False
        parts_desc: list[str] = []
        fp_pieces: list[str] = []
        for sub_p in present:
            info = _verify_single_sqlite(
                Path(sub_p),
                run_quick_check=run_quick_check,
                require_no_triggers=require_no_triggers,
                run_public_audit=(run_public_audit and Path(sub_p).name != DEFAULT_LOCAL_FILENAME),
            )
            tot_size += info["size"]
            for k in agg_counts:
                agg_counts[k] += int(info["counts"].get(k, 0))
            warnings.extend(info["warnings"])
            has_fts = has_fts or info["has_fts"]
            if info["role"] == ROLE_LOCAL_OVERLAY:
                local_writable = info["writable"]
            parts_desc.append(Path(sub_p).name)
            fp_pieces.append(info["fingerprint"])
        # 若目录本身可写且尚未创建 ctmdb_local.sqlite，则本机叠加层按需自动创建且可写
        if not (layout.local_path and os.path.isfile(layout.local_path)) and os.access(str(p), os.W_OK):
            local_writable = True
        return {
            "valid": True,
            "kind": "v2_dir",
            "role": "v2_bundle",
            "size": tot_size,
            "writable": local_writable,
            "immutable": not local_writable,
            "schema": f"v2.0 ({' + '.join(parts_desc)})",
            "has_fts": has_fts,
            "counts": agg_counts,
            "build_info": {},
            "fingerprint": hashlib.sha256("|".join(fp_pieces).encode("utf-8")).hexdigest()[:24],
            "warnings": warnings,
        }

    return _verify_single_sqlite(
        p,
        run_quick_check=run_quick_check,
        require_no_triggers=require_no_triggers,
        run_public_audit=run_public_audit,
    )


def create_blank_metadb(cfg: HubConfig) -> tuple[str, dict[str, Any]]:
    """一键初始化 Schema v2.0 本机叠加层 ctmdb_local.sqlite（无公共库冷启动，整理自动沉淀成长）。"""
    ok_fts, sq_ver = check_fts5_trigram()
    if not ok_fts:
        raise TidyError(
            f"当前 SQLite ({sq_ver}) 不支持 FTS5 trigram 分词器（需 SQLite >= 3.34），无法初始化本机叠加层",
            status=501,
        )
    paths = get_tidy_paths(cfg, ensure=True)
    ensure_local_overlay_file(paths.local_metadb_path)
    stats = verify_sqlite_file(paths.local_metadb_path, run_quick_check=False)
    invalidate_metadb_status_cache()
    return "", stats


def prune_old_managed_versions(
    cfg: HubConfig,
    *,
    keep_files: set[str],
    max_extra_backups: int = 1,
) -> list[str]:
    """保留活动版本 + 最多 max_extra_backups 份历史公共包（永不删除 ctmdb_local.sqlite）。"""
    paths = get_tidy_paths(cfg, ensure=True)
    m = _read_manifest(paths.manifest_path)
    always_keep = set(keep_files) | {DEFAULT_LOCAL_FILENAME}
    files = sorted(
        [
            p for p in paths.metadb_dir.iterdir()
            if p.is_file() and is_safe_managed_filename(p.name) and p.name != DEFAULT_LOCAL_FILENAME
        ],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    removed: list[str] = []
    backups_kept = 0
    for p in files:
        if p.name in always_keep:
            continue
        if backups_kept < max_extra_backups:
            backups_kept += 1
            continue
        try:
            p.unlink()
            for suf in ("-wal", "-shm", "-journal"):
                wp = Path(str(p) + suf)
                if wp.exists():
                    wp.unlink()
            m["versions"].pop(p.name, None)
            removed.append(p.name)
        except OSError:
            pass
    if removed:
        _write_manifest(paths.manifest_path, m)
    return removed


def list_metadb_candidates(cfg: HubConfig) -> dict[str, Any]:
    """列出 inbox/ 待识别文件与 metadb/ 已托管公共包版本列表。"""
    paths = get_tidy_paths(cfg, ensure=True)
    active_mode, active_path = resolve_active_metadb_path(cfg)
    active_meta = cfg.tidy.metadb.managed_file if active_mode == "managed" else ""
    active_fp = cfg.tidy.metadb.managed_fp_file if active_mode == "managed" else ""
    manifest = _read_manifest(paths.manifest_path).get("versions") or {}

    managed_list: list[dict[str, Any]] = []
    for p in sorted(paths.metadb_dir.iterdir(), key=lambda x: x.stat().st_mtime if x.is_file() else 0, reverse=True):
        if not p.is_file() or not is_safe_managed_filename(p.name) or p.name == DEFAULT_LOCAL_FILENAME:
            continue
        st = p.stat()
        meta = manifest.get(p.name) or {}
        role = str(meta.get("role") or (ROLE_PUBLIC_FP if p.name.startswith("ctmdb_fp") else ROLE_PUBLIC_META))
        managed_list.append({
            "file": p.name,
            "role": role,
            "size": st.st_size,
            "mtime": int(st.st_mtime),
            "active": (p.name == active_meta or p.name == active_fp),
            "origin": str(meta.get("origin") or "managed"),
            "source_url": str(meta.get("source_url") or ""),
            "sha256": str(meta.get("sha256") or ""),
            "created_at": str(meta.get("created_at") or ""),
            "counts": meta.get("counts") or {},
            "schema": str(meta.get("schema") or ""),
        })

    inbox_list: list[dict[str, Any]] = []
    for p in sorted(paths.inbox_dir.iterdir(), key=lambda x: x.stat().st_mtime if x.is_file() else 0, reverse=True):
        if not p.is_file() or not is_safe_managed_filename(p.name):
            continue
        st = p.stat()
        inbox_list.append({
            "name": p.name,
            "size": st.st_size,
            "mtime": int(st.st_mtime),
        })

    return {
        "inbox_dir": str(paths.inbox_dir),
        "metadb_dir": str(paths.metadb_dir),
        "active_mode": active_mode,
        "active_path": active_path,
        "managed": managed_list,
        "inbox": inbox_list,
    }


def adopt_inbox_file(
    cfg: HubConfig,
    filename: str,
    *,
    log: Callable[[str], None] = print,
) -> tuple[str, str, dict[str, Any]]:
    """校验 inbox/ 中的 v2 公共包（含防泄漏审计），移入 metadb/ 并确保本机叠加层存在。返回 (new_name, role, stats)。"""
    if not is_safe_managed_filename(filename):
        raise TidyError("文件名非法（仅允许字母数字点划线且以 .sqlite/.db 结尾）", status=400)
    paths = get_tidy_paths(cfg, ensure=True)
    src = paths.inbox_dir / filename
    if not src.is_file():
        raise TidyError(f"inbox 中未找到文件: {filename}", status=404)

    log(f"[离线库识别] 正在执行完整性与防泄漏审计 {filename} ...")
    stats = verify_sqlite_file(src, run_quick_check=True, require_no_triggers=True, run_public_audit=True)
    role = str(stats.get("role") or ROLE_PUBLIC_META)
    prefix = "ctmdb_fp" if role == ROLE_PUBLIC_FP else "ctmdb"

    new_name = f"{prefix}.{_ts_slug()}.sqlite"
    final_dst = paths.metadb_dir / new_name
    if final_dst.exists():
        new_name = f"{prefix}.{_ts_slug()}_{int(time.time() * 1000) % 1000:03d}.sqlite"
        final_dst = paths.metadb_dir / new_name
    part_dst = paths.metadb_dir / (new_name + ".part")
    try:
        shutil.copyfile(src, part_dst)
        os.replace(part_dst, final_dst)
        ensure_local_overlay_file(paths.local_metadb_path)
        try:
            src.unlink()
        except OSError:
            pass
    except Exception:
        if part_dst.exists():
            try:
                part_dst.unlink()
            except OSError:
                pass
        raise

    final_stats = verify_sqlite_file(final_dst, run_quick_check=False)
    record_manifest_version(cfg, new_name, origin="inbox", dataset_role=role, stats=final_stats)
    keep_set = {new_name}
    if cfg.tidy.metadb.mode == "managed":
        if cfg.tidy.metadb.managed_file:
            keep_set.add(cfg.tidy.metadb.managed_file)
        if cfg.tidy.metadb.managed_fp_file:
            keep_set.add(cfg.tidy.metadb.managed_fp_file)
    prune_old_managed_versions(cfg, keep_files=keep_set, max_extra_backups=1)
    invalidate_metadb_status_cache()
    return new_name, role, final_stats


def delete_managed_version(cfg: HubConfig, filename: str) -> None:
    if not is_safe_managed_filename(filename) or filename == DEFAULT_LOCAL_FILENAME:
        raise TidyError("非法或受保护的托管库文件名", status=400)
    mode, _ = resolve_active_metadb_path(cfg)
    if mode == "managed" and filename in (cfg.tidy.metadb.managed_file, cfg.tidy.metadb.managed_fp_file):
        raise TidyError("不能删除当前正在启用的离线库版本，请先切换或停用", status=409)
    paths = get_tidy_paths(cfg, ensure=True)
    target = paths.metadb_dir / filename
    if not target.is_file():
        raise TidyError("未找到指定托管库版本", status=404)
    try:
        target.unlink()
    except PermissionError as exc:
        raise TidyError("数据库文件正被系统占用，请稍后重试删除", status=423) from exc
    except OSError as exc:
        raise TidyError(f"删除托管库失败: {exc}", status=500) from exc

    for suf in ("-wal", "-shm", "-journal"):
        wp = Path(str(target) + suf)
        if wp.exists():
            try:
                wp.unlink()
            except OSError:
                pass

    m = _read_manifest(paths.manifest_path)
    m["versions"].pop(filename, None)
    _write_manifest(paths.manifest_path, m)
    invalidate_metadb_status_cache()


def metadb_status(cfg: HubConfig, *, force: bool = False) -> dict[str, Any]:
    """返回当前生效离线库的完整状态（支持 v2 多层统计与 v1 只读提示，带 30 秒缓存）。"""
    m_args = resolve_active_metadb_args(cfg)
    mode = m_args["mode"]
    cache_key = (
        f"{mode}|{m_args['db_path']}|{m_args['fp_db_path']}|"
        f"{m_args['local_db_path']}|{cfg.tidy.metadb.writeback}"
    )
    now = time.monotonic()
    if not force:
        with _STATUS_LOCK:
            hit = _STATUS_CACHE.get(cache_key)
            if hit and (now - hit[0]) < _STATUS_TTL:
                return dict(hit[1])

    paths = get_tidy_paths(cfg, ensure=False)
    manifest = _read_manifest(paths.manifest_path).get("versions") or {}
    out: dict[str, Any] = {
        "mode": mode,
        "ready": False,
        "schema_family": "off" if mode == "off" else "",
        "path_display": "",
        "managed_file": cfg.tidy.metadb.managed_file if mode == "managed" else "",
        "managed_fp_file": cfg.tidy.metadb.managed_fp_file if mode == "managed" else "",
        "external_path": cfg.tidy.metadb.external_path,
        "local_path": "",
        "outbox_dir": "",
        "has_public_meta": False,
        "has_public_fp": False,
        "has_local": False,
        "size": 0,
        "writable": False,
        "writeback_enabled": False,
        "schema": "",
        "origin": "off",
        "counts": {
            "master": 0,
            "sha1": 0,
            "aliases": 0,
            "live_aliases": 0,
            "local_overrides": 0,
            "local_sha1": 0,
            "public_sha1": 0,
        },
        "fingerprint": "",
        "warnings": [],
        "error": "",
    }

    if mode != "off":
        layout = resolve_metadb_layout(
            m_args["db_path"],
            fp_db_path=m_args["fp_db_path"],
            local_db_path=m_args["local_db_path"],
            outbox_dir=m_args["outbox_dir"],
        )
        out["schema_family"] = layout.schema_family
        out["local_path"] = layout.local_path
        out["outbox_dir"] = layout.outbox_dir

        if mode == "external":
            out["origin"] = "external"
            out["path_display"] = m_args["db_path"]
        else:
            disp_parts = [x for x in (cfg.tidy.metadb.managed_file, cfg.tidy.metadb.managed_fp_file) if x]
            out["path_display"] = " + ".join(disp_parts) if disp_parts else DEFAULT_LOCAL_FILENAME
            if cfg.tidy.metadb.managed_file:
                out["origin"] = str((manifest.get(cfg.tidy.metadb.managed_file) or {}).get("origin") or "imported")
            else:
                out["origin"] = "created"

        if layout.schema_family == "none":
            out["error"] = (
                f"离线库路径不存在或无法识别: {m_args['db_path']}"
                if mode == "external"
                else "未初始化离线库"
            )
        elif layout.schema_family == "v1":
            try:
                info = _verify_single_sqlite(Path(layout.meta_path), run_quick_check=False, require_no_triggers=False)
                out["ready"] = True
                out["has_public_meta"] = True
                out["size"] = info["size"]
                out["writable"] = False
                out["writeback_enabled"] = False
                out["schema"] = info["schema"]
                out["counts"] = info["counts"]
                out["fingerprint"] = info["fingerprint"]
                out["warnings"] = list(info["warnings"])
            except Exception as exc:
                out["error"] = f"读取旧版离线库失败: {exc}"
        else:
            # v2 聚合三文件状态
            try:
                tot_size = 0
                agg_counts = dict(out["counts"])
                warnings: list[str] = []
                fp_parts: list[str] = []
                layers: list[str] = []
                local_writable = False

                if layout.meta_path and os.path.isfile(layout.meta_path):
                    im = _verify_single_sqlite(Path(layout.meta_path), run_quick_check=False, require_no_triggers=False)
                    out["has_public_meta"] = True
                    tot_size += im["size"]
                    agg_counts["master"] += im["counts"]["master"]
                    agg_counts["aliases"] += im["counts"]["aliases"]
                    warnings.extend(im["warnings"])
                    fp_parts.append(im["fingerprint"])
                    layers.append("元数据")

                if layout.fp_path and os.path.isfile(layout.fp_path):
                    ifp = _verify_single_sqlite(Path(layout.fp_path), run_quick_check=False, require_no_triggers=False)
                    out["has_public_fp"] = True
                    tot_size += ifp["size"]
                    agg_counts["public_sha1"] += ifp["counts"]["public_sha1"]
                    agg_counts["sha1"] += ifp["counts"]["sha1"]
                    warnings.extend(ifp["warnings"])
                    fp_parts.append(ifp["fingerprint"])
                    layers.append("指纹包")

                if layout.local_path and os.path.isfile(layout.local_path):
                    iloc = _verify_single_sqlite(Path(layout.local_path), run_quick_check=False, require_no_triggers=False)
                    out["has_local"] = True
                    tot_size += iloc["size"]
                    agg_counts["local_overrides"] += iloc["counts"]["local_overrides"]
                    agg_counts["local_sha1"] += iloc["counts"]["local_sha1"]
                    agg_counts["sha1"] += iloc["counts"]["local_sha1"]
                    agg_counts["live_aliases"] += iloc["counts"]["live_aliases"]
                    warnings.extend(iloc["warnings"])
                    fp_parts.append(iloc["fingerprint"])
                    local_writable = bool(iloc["writable"])
                    layers.append("本机层")
                elif layout.local_path:
                    lp = Path(layout.local_path)
                    if lp.parent.is_dir() and os.access(str(lp.parent), os.W_OK):
                        local_writable = True
                        layers.append("本机层(自动创建)")

                if not (out["has_public_meta"] or out["has_public_fp"] or out["has_local"] or local_writable):
                    out["error"] = "离线库目录中未找到有效 v2 数据库文件且不可写"
                else:
                    out["ready"] = True
                    out["size"] = tot_size
                    out["writable"] = local_writable
                    out["writeback_enabled"] = bool(cfg.tidy.metadb.writeback and local_writable)
                    out["schema"] = f"v2.0 ({' + '.join(layers)})"
                    out["counts"] = agg_counts
                    out["fingerprint"] = hashlib.sha256("|".join(fp_parts).encode("utf-8")).hexdigest()[:24] if fp_parts else ""
                    out["warnings"] = warnings
            except TidyError as exc:
                out["error"] = str(exc)
            except Exception as exc:
                out["error"] = f"读取 v2 离线库失败: {exc}"

    with _STATUS_LOCK:
        _STATUS_CACHE[cache_key] = (now, dict(out))
    return out


# =====================================================================
# 轻量内置 Outbox 幂等导入器（供 hub115-web 后台定时器定时吸收 PC SMB 投递）
# =====================================================================

def ingest_metadb_outbox(cfg: HubConfig, *, log: Callable[[str], None] = print) -> dict[str, int]:
    """扫描当前 v2 离线库同级 outbox/*.jsonl，幂等合入 ctmdb_local.sqlite（journal_mode=DELETE）。"""
    stats = {"files": 0, "applied": 0, "skipped_dup": 0, "invalid": 0}
    m_args = resolve_active_metadb_args(cfg)
    if m_args["mode"] == "off":
        return stats
    layout = resolve_metadb_layout(
        m_args["db_path"],
        fp_db_path=m_args["fp_db_path"],
        local_db_path=m_args["local_db_path"],
        outbox_dir=m_args["outbox_dir"],
    )
    if layout.schema_family != "v2" or not layout.outbox_dir or not layout.local_path:
        return stats
    ob_dir = Path(layout.outbox_dir)
    if not ob_dir.is_dir():
        return stats
    files = sorted(
        p for p in ob_dir.iterdir()
        if p.is_file() and p.name.endswith(".jsonl") and not p.name.endswith(".tmp")
    )
    if not files:
        return stats

    if not _OUTBOX_LOCK.acquire(blocking=False):
        return stats
    try:
        loc_p = ensure_local_overlay_file(layout.local_path)
        with contextlib.closing(sqlite3.connect(str(loc_p), timeout=30)) as conn:
            conn.execute("PRAGMA trusted_schema=OFF;")
            conn.execute("PRAGMA journal_mode=DELETE;")
            conn.execute("PRAGMA busy_timeout=30000;")
            tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            has_fts = "local_aliases_fts" in tables
            ts = now_iso()

            for fp in files:
                try:
                    raw_lines = fp.read_text(encoding="utf-8").splitlines()
                except OSError:
                    continue
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    for line in raw_lines:
                        s = line.strip()
                        if not s:
                            continue
                        try:
                            ev = json.loads(s)
                        except Exception:
                            stats["invalid"] += 1
                            continue
                        eid = str(ev.get("event_id") or "").strip()
                        kind = str(ev.get("kind") or "").strip()
                        payload = ev.get("payload")
                        run_id = str(ev.get("run_id") or "")
                        if not eid or not kind or not isinstance(payload, dict):
                            stats["invalid"] += 1
                            continue
                        if conn.execute("SELECT 1 FROM outbox_applied WHERE event_id=?", (eid,)).fetchone():
                            stats["skipped_dup"] += 1
                            continue
                        ok = _apply_outbox_event(conn, kind, payload, run_id, ts, has_fts)
                        if ok:
                            conn.execute(
                                "INSERT INTO outbox_applied (event_id, source_host, source_file, applied_at) VALUES (?,?,?,?)",
                                (eid, str(ev.get("host") or ""), fp.name, ts),
                            )
                            stats["applied"] += 1
                        else:
                            stats["invalid"] += 1
                    conn.execute(
                        "INSERT OR REPLACE INTO local_info (key, value, updated_at) VALUES ('last_outbox_ingest_at', ?, ?)",
                        (ts, ts),
                    )
                    conn.commit()
                except Exception as exc:
                    try:
                        conn.rollback()
                    except sqlite3.Error:
                        pass
                    log(f"[metadb-outbox] 导入 {fp.name} 失败: {exc}")
                    continue
                stats["files"] += 1
                try:
                    fp.unlink()
                except OSError:
                    pass
        if stats["files"] > 0:
            invalidate_metadb_status_cache()
            log(
                f"[metadb-outbox] 已自动吸收 {stats['files']} 个投递文件: "
                f"应用={stats['applied']} 重复跳过={stats['skipped_dup']} 无效={stats['invalid']}"
            )
    finally:
        _OUTBOX_LOCK.release()
    return stats


def _apply_outbox_event(
    conn: sqlite3.Connection,
    kind: str,
    payload: dict[str, Any],
    run_id: str,
    ts: str,
    has_fts: bool,
) -> bool:
    if kind == "negative_cache":
        ck = str(payload.get("cache_key") or "").strip()
        exp = str(payload.get("expires_at") or "").strip()
        if not ck or not exp:
            return False
        conn.execute(
            "INSERT OR REPLACE INTO api_miss_cache (cache_key, reason, expires_at) VALUES (?,?,?)",
            (ck, str(payload.get("reason") or "not_found"), exp),
        )
        return True
    if kind == "delete_fp":
        sha = str(payload.get("sha1") or "").strip().upper()
        if len(sha) != 40:
            return False
        conn.execute(
            "INSERT INTO local_fingerprint ("
            "sha1, file_size, kind, media_type, tmdb_id, title_best, release_name, "
            "deleted, origin, run_id, updated_on, updated_at"
            ") VALUES (?,0,'video','other',NULL,'','',1,'outbox',?,?,?) "
            "ON CONFLICT(sha1) DO UPDATE SET deleted=1, origin='outbox', run_id=excluded.run_id, updated_at=excluded.updated_at",
            (sha, run_id, iso_to_date(ts), ts),
        )
        conn.execute("DELETE FROM local_file_names WHERE sha1=?", (sha,))
        return True
    if kind == "upsert_override":
        ov_key = str(payload.get("override_key") or "").strip()
        mt = str(payload.get("media_type") or "").strip()
        if not ov_key or mt not in ("movie", "tv"):
            return False
        t_tz, t_dz, t_en, t_orig = payload.get("title_tmdb_zh"), payload.get("title_douban_zh"), payload.get("title_en"), payload.get("title_original")
        yr = payload.get("year")
        a_json = payload.get("aliases_json")
        conn.execute(
            "INSERT OR REPLACE INTO local_overrides ("
            "override_key, media_type, tmdb_id, imdb_id, douban_id, tvdb_id, "
            "title_tmdb_zh, title_douban_zh, title_en, title_original, title_best_zh, title_source, "
            "year, series_category, overview_zh, original_language, "
            "countries_json, genres_json, languages_json, aliases_json, extra_json, locked, updated_at"
            ") VALUES (" + ",".join("?" for _ in range(23)) + ")",
            (
                ov_key, mt, payload.get("tmdb_id"), payload.get("imdb_id"), payload.get("douban_id"), payload.get("tvdb_id"),
                t_tz, t_dz, t_en, t_orig, str(payload.get("title_best_zh") or t_tz or t_dz or t_en or t_orig or ov_key),
                str(payload.get("title_source") or "original"), yr, str(payload.get("series_category") or ""),
                payload.get("overview_zh"), payload.get("original_language"),
                payload.get("countries_json"), payload.get("genres_json"), payload.get("languages_json"),
                a_json, payload.get("extra_json"), int(payload.get("locked") or 0), ts,
            ),
        )
        conn.execute("DELETE FROM local_aliases WHERE override_key=?", (ov_key,))
        if has_fts:
            conn.execute("DELETE FROM local_aliases_fts WHERE override_key=?", (ov_key,))
        pairs: list[tuple[Optional[str], str]] = [(t_tz, "tmdb_zh"), (t_dz, "douban_zh"), (t_en, "en"), (t_orig, "original")]
        if a_json:
            try:
                for a in json.loads(a_json) or []:
                    pairs.append((str(a), "aka"))
            except Exception:
                pass
        seen: set[str] = set()
        for txt, atype in pairs:
            s = str(txt or "").strip()
            if not s or len(s) > 200:
                continue
            nk = db_norm_key(s, remove_diacritics=False)
            if not nk or nk in seen:
                continue
            seen.add(nk)
            conn.execute(
                "INSERT INTO local_aliases (override_key, media_type, year, alias, norm_key, alias_type) VALUES (?,?,?,?,?,?)",
                (ov_key, mt, yr, s, nk, atype),
            )
            if has_fts:
                conn.execute(
                    "INSERT INTO local_aliases_fts (alias, norm_key, override_key, media_type, year) VALUES (?,?,?,?,?)",
                    (s, nk, ov_key, mt, yr or 0),
                )
        return True
    if kind == "sink_fp":
        sha = str(payload.get("sha1") or "").strip().upper()
        mt = str(payload.get("media_type") or "").strip()
        tid = int(payload.get("tmdb_id") or 0)
        fsize = int(payload.get("file_size") or 0)
        if len(sha) != 40 or sha == EMPTY_FILE_SHA1 or fsize <= 0 or mt not in ("movie", "tv") or tid <= 0:
            return False
        rel_name = str(payload.get("release_name") or "").strip()
        qf = extract_quality_fields(rel_name, str(payload.get("quality_dir") or ""))
        conn.execute(
            "INSERT INTO local_fingerprint ("
            "sha1, file_size, kind, media_type, tmdb_id, title_best, year, series_category, "
            "season, episode, iso_role, release_name, resolution, hdr, dv, is_3d, is_diy, release_group, "
            "n_confirm, deleted, origin, run_id, updated_on, updated_at"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,0,'outbox',?,?,?) "
            "ON CONFLICT(sha1) DO UPDATE SET "
            "file_size = CASE WHEN excluded.file_size > 0 THEN excluded.file_size ELSE local_fingerprint.file_size END, "
            "media_type = excluded.media_type, tmdb_id = excluded.tmdb_id, "
            "title_best = excluded.title_best, year = COALESCE(excluded.year, local_fingerprint.year), "
            "series_category = CASE WHEN excluded.series_category != '' THEN excluded.series_category ELSE local_fingerprint.series_category END, "
            "season = COALESCE(excluded.season, local_fingerprint.season), "
            "episode = COALESCE(excluded.episode, local_fingerprint.episode), "
            "release_name = CASE WHEN excluded.release_name != '' THEN excluded.release_name ELSE local_fingerprint.release_name END, "
            "resolution = CASE WHEN excluded.resolution != '' THEN excluded.resolution ELSE local_fingerprint.resolution END, "
            "hdr = CASE WHEN excluded.hdr != '' THEN excluded.hdr ELSE local_fingerprint.hdr END, "
            "dv = MAX(local_fingerprint.dv, excluded.dv), "
            "n_confirm = local_fingerprint.n_confirm + 1, deleted = 0, "
            "origin = 'outbox', run_id = excluded.run_id, updated_on = excluded.updated_on, updated_at = excluded.updated_at",
            (
                sha, fsize, str(payload.get("kind") or "video"), mt, tid,
                str(payload.get("title_best") or ""), payload.get("year"),
                str(payload.get("series_category") or ""),
                payload.get("season"), payload.get("episode"), "",
                rel_name, payload.get("resolution") or qf["resolution"],
                payload.get("hdr") or qf["hdr"],
                int(payload.get("dv") if payload.get("dv") is not None else qf["dv"]),
                int(payload.get("is_3d") if payload.get("is_3d") is not None else qf["is_3d"]),
                int(payload.get("is_diy") if payload.get("is_diy") is not None else qf["is_diy"]),
                payload.get("release_group") or qf["release_group"],
                run_id, iso_to_date(ts), ts,
            ),
        )
        if fsize > 0:
            for nm in (payload.get("names") or ()):
                nl = str(nm or "").strip().lower()
                if nl:
                    conn.execute(
                        "INSERT OR IGNORE INTO local_file_names (file_size, name_lower, sha1) VALUES (?,?,?)",
                        (fsize, nl, sha),
                    )
        return True
    if kind == "sink_live_alias":
        nk = str(payload.get("norm_key") or "").strip()
        mt = str(payload.get("media_type") or "").strip()
        tid = int(payload.get("tmdb_id") or 0)
        sample = str(payload.get("sample_alias") or "").strip()
        origin = str(payload.get("origin") or "file")
        if not nk or mt not in ("movie", "tv") or tid <= 0 or origin not in ("file", "dir"):
            return False
        want_trust = int(payload.get("trust") or 0)
        other = conn.execute(
            "SELECT tmdb_id FROM local_release_aliases WHERE norm_key=? AND media_type=? AND tmdb_id!=?",
            (nk, mt, tid),
        ).fetchall()
        if other:
            want_trust = 0
            conn.execute(
                "UPDATE local_release_aliases SET trust=0, updated_at=? WHERE norm_key=? AND media_type=? AND tmdb_id!=?",
                (ts, nk, mt, tid),
            )
        conn.execute(
            "INSERT INTO local_release_aliases "
            "(norm_key, media_type, tmdb_id, sample_alias, origin, n_confirm, trust, first_run_id, last_run_id, updated_at) "
            "VALUES (?,?,?,?,?,1,?,?,?,?) "
            "ON CONFLICT(norm_key, media_type, tmdb_id) DO UPDATE SET "
            "n_confirm = local_release_aliases.n_confirm + 1, "
            "trust = CASE WHEN ? = 1 THEN 0 ELSE MAX(local_release_aliases.trust, excluded.trust) END, "
            "last_run_id = excluded.last_run_id, updated_at = excluded.updated_at",
            (nk, mt, tid, sample, origin, want_trust, run_id, run_id, ts, 1 if other else 0),
        )
        return True
    return False
