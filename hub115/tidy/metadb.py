# -*- coding: utf-8 -*-
"""
离线元数据主库（emby_meta.sqlite）全生命周期管理：
  - 状态检测（30 秒缓存 + 只读短连接 + PRAGMA trusted_schema=OFF + immutable 回退）
  - 完整性与安全白名单校验（魔数、PRAGMA quick_check、必需表、严禁恶意 TRIGGER/VIEW）
  - 一键新建空白库（内置完整 Schema v1.4 + FTS5 trigram 探测）
  - 本地沉淀迁移（导入新版共享库时，通过 ATTACH 保留旧库中本地积累的 TIDY 指纹、活别名与覆盖记录）
  - inbox 投递目录识别启用、托管版本列表、保留上一版回退与安全删除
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
from .engine.sha1_schema import DDL_ALL_SHA1_AND_SINK, SQL_UPSERT_MEDIA_FILE_SHA1, SRC_MASK_TIDY
from .guards import TidyError
from .metadb_ddl import OPTIONAL_SINK_TABLES, REQUIRED_CORE_TABLES, SCHEMA_V14_DDL, SCHEMA_VERSION_STR
from .settings import get_tidy_paths, is_safe_managed_filename, resolve_active_metadb_path

SQLITE_MAGIC = b"SQLite format 3\x00"

_STATUS_LOCK = threading.Lock()
_STATUS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_STATUS_TTL = 30.0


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
    source_url_masked: str = "",
    sha256: str = "",
    stats: Optional[dict[str, Any]] = None,
) -> None:
    paths = get_tidy_paths(cfg, ensure=True)
    m = _read_manifest(paths.manifest_path)
    m["versions"][filename] = {
        "file": filename,
        "origin": origin,
        "source_url": source_url_masked,
        "sha256": sha256,
        "created_at": _now_iso(),
        "counts": dict((stats or {}).get("counts") or {}),
        "schema": str((stats or {}).get("schema") or ""),
    }
    _write_manifest(paths.manifest_path, m)


def _set_defensive(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA trusted_schema=OFF;")
    if hasattr(conn, "setconfig") and hasattr(sqlite3, "SQLITE_DBCONFIG_DEFENSIVE"):
        try:
            conn.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
        except Exception:
            pass


def _safe_err_token(raw: Any, max_len: int = 64) -> str:
    s = "".join(ch if (ch.isprintable() and ch not in "<>\"'`") else "_" for ch in str(raw or ""))
    return s[:max_len]


def validate_external_metadb_path(raw_path: str, cfg: HubConfig) -> Path:
    """校验自有本地离线库路径：拒绝 UNC 路径、要求绝对路径且不能指向 hub115 自身数据库。"""
    s = str(raw_path or "").strip()
    if not s:
        raise TidyError("请填写本地离线数据库文件绝对路径", status=400)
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


def _open_ro_safe(path: Path) -> tuple[sqlite3.Connection, bool]:
    """以只读安全模式打开 SQLite（自动兼容 :ro 挂载目录的 WAL 库）。返回 (conn, is_immutable)。"""
    try:
        base_uri = path.resolve().as_uri()
    except Exception:
        base_uri = f"file:{path}"
    parent_writable = os.access(str(path.parent), os.W_OK)
    file_writable = os.access(str(path), os.W_OK)
    immut = (not parent_writable) or (not file_writable)
    suffix = "?mode=ro&immutable=1" if immut else "?mode=ro"
    try:
        conn = sqlite3.connect(base_uri + suffix, uri=True, timeout=15)
        _set_defensive(conn)
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return conn, immut
    except sqlite3.OperationalError:
        if not immut:
            conn = sqlite3.connect(base_uri + "?mode=ro&immutable=1", uri=True, timeout=15)
            _set_defensive(conn)
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            return conn, True
        raise


def compute_metadb_fingerprint(path: str, created_at: str = "") -> str:
    """生成稳定离线库实例指纹（真实路径 + inode + meta_build_info.created_at，不含会随写入/WAL 变化的文件体积）。"""
    p = Path(path)
    if not p.is_file():
        return ""
    try:
        st = p.stat()
        real_p = str(p.resolve())
        raw = f"{real_p}|{st.st_ino}|{created_at}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    except OSError:
        return ""


def verify_sqlite_file(
    path: Path | str,
    *,
    run_quick_check: bool = True,
    require_no_triggers: bool = True,
) -> dict[str, Any]:
    """
    校验离线元数据库文件的合法性、完整性与安全性，返回结构化统计。
    校验不通过直接抛出 TidyError(status=400)。
    """
    p = Path(path)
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
        conn, immut = _open_ro_safe(p)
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
                    f"安全拦截：检测到非预期的数据库触发器或视图（triggers={triggers[:3]}, views={views[:3]}），已拒绝导入",
                    status=400,
                )

            missing_core = [t for t in REQUIRED_CORE_TABLES if t not in tables]
            if missing_core:
                raise TidyError(f"缺少离线主库核心表: {', '.join(missing_core)}", status=400)

            mm_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(media_master)").fetchall()}
            for req_c in ("media_uid", "media_type", "tmdb_id", "title_best_zh"):
                if req_c not in mm_cols:
                    raise TidyError(f"media_master 缺少必需字段: {req_c}", status=400)

            has_fts = "media_aliases_fts" in tables
            missing_sink = [t for t in OPTIONAL_SINK_TABLES if t not in tables]
            schema_label = "v1.4" if not missing_sink else "v1.3（首次沉淀自动补齐四层表）"

            counts = {
                "master": int(conn.execute("SELECT COUNT(*) FROM media_master").fetchone()[0]),
                "aliases": int(conn.execute("SELECT COUNT(*) FROM media_aliases").fetchone()[0]),
                "sha1": int(conn.execute("SELECT COUNT(*) FROM media_file_sha1").fetchone()[0]) if "media_file_sha1" in tables else 0,
                "live_aliases": int(conn.execute("SELECT COUNT(*) FROM media_release_aliases_live").fetchone()[0]) if "media_release_aliases_live" in tables else 0,
            }
            build_info: dict[str, str] = {}
            if "meta_build_info" in tables:
                for k, v in conn.execute("SELECT key, value FROM meta_build_info").fetchall():
                    build_info[str(k)] = str(v)

            writable = (not immut) and os.access(str(p), os.W_OK) and os.access(str(p.parent), os.W_OK)
            warnings: list[str] = []
            if not writable:
                warnings.append("数据库文件或所在目录为只读，已自动关闭回写沉淀，仅用于加速查询")
            if not has_fts:
                warnings.append("未检测到 media_aliases_fts 全文索引，将仅使用精确别名查询")
            if missing_sink:
                warnings.append("当前库为 v1.3 结构，首次执行成功沉淀时将自动补建四层表")

            fp_val = compute_metadb_fingerprint(str(p), build_info.get("created_at", ""))
            return {
                "valid": True,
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
        except TidyError:
            raise
        except sqlite3.Error as exc:
            raise TidyError(f"校验 SQLite 结构失败: {exc}", status=400) from exc


def create_blank_metadb(cfg: HubConfig) -> tuple[str, dict[str, Any]]:
    """在 <data_dir>/tidy/metadb/ 一键创建完整 Schema v1.4 空白离线主库。"""
    ok_fts, sq_ver = check_fts5_trigram()
    if not ok_fts:
        raise TidyError(
            f"当前 SQLite ({sq_ver}) 不支持 FTS5 trigram 分词器（需 SQLite >= 3.34），无法新建空白离线库",
            status=501,
        )

    paths = get_tidy_paths(cfg, ensure=True)
    fname = f"emby_meta.{_ts_slug()}.sqlite"
    final_path = paths.metadb_dir / fname
    part_path = paths.metadb_dir / (fname + ".part")
    if final_path.exists():
        fname = f"emby_meta.{_ts_slug()}_{int(time.time() * 1000) % 1000:03d}.sqlite"
        final_path = paths.metadb_dir / fname
        part_path = paths.metadb_dir / (fname + ".part")

    try:
        if part_path.exists():
            part_path.unlink()
        with contextlib.closing(sqlite3.connect(str(part_path), timeout=30)) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.executescript(SCHEMA_V14_DDL)
            conn.executescript(DDL_ALL_SHA1_AND_SINK)
            now = _now_iso()
            for k, v in (
                ("schema_version", SCHEMA_VERSION_STR),
                ("created_by", "hub115"),
                ("created_at", now),
            ):
                conn.execute(
                    "INSERT OR REPLACE INTO meta_build_info (key, value, updated_at) VALUES (?,?,?)",
                    (k, v, now),
                )
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            qc = conn.execute("PRAGMA quick_check(5);").fetchone()
            if not qc or str(qc[0]).lower() != "ok":
                raise TidyError("新建空白库自检未通过", status=500)
        # 清理 .part 伴随 WAL/SHM 后原子重命名
        for suf in ("-wal", "-shm"):
            wp = Path(str(part_path) + suf)
            if wp.exists():
                try:
                    wp.unlink()
                except OSError:
                    pass
        os.replace(part_path, final_path)
    except Exception:
        for suf in ("", "-wal", "-shm"):
            wp = Path(str(part_path) + suf)
            if wp.exists():
                try:
                    wp.unlink()
                except OSError:
                    pass
        raise

    stats = verify_sqlite_file(final_path, run_quick_check=False)
    record_manifest_version(cfg, fname, origin="created", stats=stats)
    invalidate_metadb_status_cache()
    return fname, stats


def migrate_sink_data(
    src_db: Path | str,
    dst_db: Path | str,
    *,
    log: Callable[[str], None] = print,
) -> dict[str, int]:
    """
    将旧库中本地积累的四层沉淀数据（TIDY 位 SHA-1、双文件名、活别名、live_api_overrides、回滚账本）
    合并进新导入的离线库中，确保更新共享库不会丢失本地飞轮积累。
    """
    src = Path(src_db)
    dst = Path(dst_db)
    moved = {"sha1": 0, "file_names": 0, "live_aliases": 0, "overrides": 0, "journals": 0}
    if not src.is_file() or not dst.is_file():
        return moved
    try:
        if src.resolve() == dst.resolve():
            return moved
    except OSError:
        pass

    try:
        dst_uri = dst.resolve().as_uri()
    except Exception:
        dst_uri = f"file:{dst}"
    try:
        src_base_uri = src.resolve().as_uri()
    except Exception:
        src_base_uri = f"file:{src}"
    src_ro = (not os.access(str(src.parent), os.W_OK)) or (not os.access(str(src), os.W_OK))
    src_uri = src_base_uri + ("?mode=ro&immutable=1" if src_ro else "?mode=ro")

    with contextlib.closing(sqlite3.connect(dst_uri, uri=True, timeout=60)) as conn:
        _set_defensive(conn)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=30000;")
        conn.executescript(DDL_ALL_SHA1_AND_SINK)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS writeback_journal (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id              TEXT NOT NULL,
                override_key        TEXT NOT NULL,
                media_type          TEXT NOT NULL,
                tmdb_id             INTEGER,
                was_new_master      INTEGER NOT NULL DEFAULT 0,
                prev_master_json    TEXT,
                prev_override_json  TEXT,
                created_at          TEXT NOT NULL
            )
            """
        )
        try:
            conn.execute("ATTACH DATABASE ? AS old_db", (src_uri,))
        except sqlite3.OperationalError:
            conn.execute("ATTACH DATABASE ? AS old_db", (src_base_uri + "?mode=ro&immutable=1",))
        try:
            old_tables = {
                str(r[0]) for r in conn.execute("SELECT name FROM old_db.sqlite_master WHERE type='table'").fetchall()
            }
            if "media_file_sha1" in old_tables:
                rows = conn.execute(
                    "SELECT sha1, media_type, tmdb_id, title_best, year, folder_name, series_category, "
                    "season_num, ep_num, quality_dir, std_filename, file_size, sources_mask, updated_at "
                    "FROM old_db.media_file_sha1 WHERE (sources_mask & ?) != 0",
                    (SRC_MASK_TIDY,),
                ).fetchall()
                for r in rows:
                    conn.execute(SQL_UPSERT_MEDIA_FILE_SHA1, r)
                    moved["sha1"] += 1

            if "media_file_names" in old_tables and "media_file_sha1" in old_tables:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO media_file_names (file_size, name_lower, sha1)
                    SELECT n.file_size, n.name_lower, n.sha1
                    FROM old_db.media_file_names n
                    JOIN old_db.media_file_sha1 s ON s.sha1 = n.sha1
                    WHERE (s.sources_mask & ?) != 0
                    """,
                    (SRC_MASK_TIDY,),
                )
                moved["file_names"] = max(0, int(cur.rowcount or 0))

            if "media_release_aliases_live" in old_tables:
                cur = conn.execute(
                    """
                    INSERT INTO media_release_aliases_live (
                        norm_key, media_type, tmdb_id, sample_alias, origin,
                        n_confirm, trust, first_run_id, last_run_id, updated_at
                    )
                    SELECT norm_key, media_type, tmdb_id, sample_alias, origin,
                           n_confirm, trust, first_run_id, last_run_id, updated_at
                    FROM old_db.media_release_aliases_live
                    WHERE 1
                    ON CONFLICT(norm_key, media_type, tmdb_id) DO UPDATE SET
                        n_confirm = media_release_aliases_live.n_confirm + excluded.n_confirm,
                        trust = MAX(media_release_aliases_live.trust, excluded.trust),
                        last_run_id = excluded.last_run_id,
                        updated_at = excluded.updated_at
                    """
                )
                moved["live_aliases"] = max(0, int(cur.rowcount or 0))

            if "live_api_overrides" in old_tables:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO live_api_overrides (
                        override_key, media_type, tmdb_id, imdb_id, douban_id, tvdb_id,
                        title_tmdb_zh, title_douban_zh, title_en, title_original, year,
                        overview_zh, aliases_json, extra_json, locked, updated_at
                    )
                    SELECT override_key, media_type, tmdb_id, imdb_id, douban_id, tvdb_id,
                           title_tmdb_zh, title_douban_zh, title_en, title_original, year,
                           overview_zh, aliases_json, extra_json, locked, updated_at
                    FROM old_db.live_api_overrides
                    """
                )
                moved["overrides"] = max(0, int(cur.rowcount or 0))

            for jtbl, cols in (
                ("writeback_journal", "run_id, override_key, media_type, tmdb_id, was_new_master, prev_master_json, prev_override_json, created_at"),
                ("sink_journal", "run_id, tbl, pk_json, op, prev_json, delta, written_updated_at, created_at"),
            ):
                if jtbl in old_tables:
                    cur = conn.execute(f"INSERT INTO {jtbl} ({cols}) SELECT {cols} FROM old_db.{jtbl}")
                    moved["journals"] += max(0, int(cur.rowcount or 0))

            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            log(
                f"[离线库沉淀迁移] 已合并本地积累: SHA-1={moved['sha1']} / 文件名={moved['file_names']} / "
                f"活别名={moved['live_aliases']} / 覆盖记录={moved['overrides']}"
            )
        finally:
            try:
                conn.execute("DETACH DATABASE old_db")
            except sqlite3.Error:
                pass
    return moved


def prune_old_managed_versions(cfg: HubConfig, *, keep_files: set[str], max_extra_backups: int = 1) -> list[str]:
    """保留当前活动版本 + 最多 max_extra_backups 份历史托管库（供一键回退），清理更旧的托管库。"""
    paths = get_tidy_paths(cfg, ensure=True)
    m = _read_manifest(paths.manifest_path)
    files = sorted(
        [p for p in paths.metadb_dir.iterdir() if p.is_file() and is_safe_managed_filename(p.name)],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    removed: list[str] = []
    backups_kept = 0
    for p in files:
        if p.name in keep_files:
            continue
        if backups_kept < max_extra_backups:
            backups_kept += 1
            continue
        try:
            p.unlink()
            for suf in ("-wal", "-shm"):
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
    """列出 inbox/ 待识别文件与 metadb/ 已托管版本列表。"""
    paths = get_tidy_paths(cfg, ensure=True)
    active_mode, active_path = resolve_active_metadb_path(cfg)
    active_managed = cfg.tidy.metadb.managed_file if active_mode == "managed" else ""
    manifest = _read_manifest(paths.manifest_path).get("versions") or {}

    managed_list: list[dict[str, Any]] = []
    for p in sorted(paths.metadb_dir.iterdir(), key=lambda x: x.stat().st_mtime if x.is_file() else 0, reverse=True):
        if not p.is_file() or not is_safe_managed_filename(p.name):
            continue
        st = p.stat()
        meta = manifest.get(p.name) or {}
        managed_list.append({
            "file": p.name,
            "size": st.st_size,
            "mtime": int(st.st_mtime),
            "active": (p.name == active_managed),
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
    migrate_sink: bool = True,
    log: Callable[[str], None] = print,
) -> tuple[str, dict[str, Any], dict[str, int]]:
    """校验 inbox/ 中的离线库文件，迁移旧沉淀后移入 metadb/ 并返回版本化文件名。"""
    if not is_safe_managed_filename(filename):
        raise TidyError("文件名非法（仅允许字母数字点划线且以 .sqlite/.db 结尾）", status=400)
    paths = get_tidy_paths(cfg, ensure=True)
    src = paths.inbox_dir / filename
    if not src.is_file():
        raise TidyError(f"inbox 中未找到文件: {filename}", status=404)

    log(f"[离线库识别] 正在校验 {filename} ...")
    verify_sqlite_file(src, run_quick_check=True, require_no_triggers=True)

    new_name = f"emby_meta.{_ts_slug()}.sqlite"
    final_dst = paths.metadb_dir / new_name
    if final_dst.exists():
        new_name = f"emby_meta.{_ts_slug()}_{int(time.time() * 1000) % 1000:03d}.sqlite"
        final_dst = paths.metadb_dir / new_name
    part_dst = paths.metadb_dir / (new_name + ".part")
    try:
        shutil.copyfile(src, part_dst)
        mig_stats = {"sha1": 0, "file_names": 0, "live_aliases": 0, "overrides": 0, "journals": 0}
        if migrate_sink:
            _, cur_active = resolve_active_metadb_path(cfg)
            if cur_active and os.path.isfile(cur_active):
                mig_stats = migrate_sink_data(cur_active, part_dst, log=log)
        for suf in ("-wal", "-shm"):
            wp = Path(str(part_dst) + suf)
            if wp.exists():
                wp.unlink()
        os.replace(part_dst, final_dst)
        # 成功后移除 inbox 源文件
        try:
            src.unlink()
        except OSError:
            pass
    except Exception:
        for suf in ("", "-wal", "-shm"):
            wp = Path(str(part_dst) + suf)
            if wp.exists():
                try:
                    wp.unlink()
                except OSError:
                    pass
        raise

    stats = verify_sqlite_file(final_dst, run_quick_check=False)
    record_manifest_version(cfg, new_name, origin="inbox", stats=stats)
    keep_set = {new_name}
    if cfg.tidy.metadb.mode == "managed" and cfg.tidy.metadb.managed_file:
        keep_set.add(cfg.tidy.metadb.managed_file)
    prune_old_managed_versions(cfg, keep_files=keep_set, max_extra_backups=1)
    invalidate_metadb_status_cache()
    return new_name, stats, mig_stats


def delete_managed_version(cfg: HubConfig, filename: str) -> None:
    if not is_safe_managed_filename(filename):
        raise TidyError("非法托管库文件名", status=400)
    mode, _ = resolve_active_metadb_path(cfg)
    if mode == "managed" and cfg.tidy.metadb.managed_file == filename:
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

    for suf in ("-wal", "-shm"):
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
    """返回当前生效离线库的完整状态（带 30 秒缓存）。"""
    mode, active_path = resolve_active_metadb_path(cfg)
    cache_key = f"{mode}|{active_path}|{cfg.tidy.metadb.writeback}"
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
        "path_display": active_path if mode == "external" else (cfg.tidy.metadb.managed_file if mode == "managed" else ""),
        "managed_file": cfg.tidy.metadb.managed_file if mode == "managed" else "",
        "external_path": cfg.tidy.metadb.external_path,
        "size": 0,
        "writable": False,
        "writeback_enabled": False,
        "schema": "",
        "origin": "off" if mode == "off" else ("external" if mode == "external" else str((manifest.get(cfg.tidy.metadb.managed_file) or {}).get("origin") or "managed")),
        "counts": {"master": 0, "sha1": 0, "aliases": 0, "live_aliases": 0},
        "fingerprint": "",
        "warnings": [],
        "error": "",
    }
    if mode != "off":
        if not active_path:
            out["error"] = "未指定离线库路径" if mode == "external" else "未选择托管库版本"
        elif not os.path.isfile(active_path):
            out["error"] = f"离线库文件不存在: {active_path}"
        else:
            try:
                info = verify_sqlite_file(active_path, run_quick_check=False, require_no_triggers=False)
                out["ready"] = True
                out["size"] = info["size"]
                out["writable"] = info["writable"]
                out["writeback_enabled"] = bool(cfg.tidy.metadb.writeback and info["writable"])
                out["schema"] = info["schema"]
                out["counts"] = info["counts"]
                out["fingerprint"] = info["fingerprint"]
                out["warnings"] = list(info["warnings"])
            except TidyError as exc:
                out["error"] = str(exc)
            except Exception as exc:
                out["error"] = f"读取离线库失败: {exc}"

    with _STATUS_LOCK:
        _STATUS_CACHE[cache_key] = (now, dict(out))
    return out
