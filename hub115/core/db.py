# -*- coding: utf-8 -*-
"""
hub115 SQLite WAL 数据库连接、版本迁移（PRAGMA user_version）与数据访问层。

表划分：
  - Phase 1（本期读写）：mappings / sync_runs / master_dirs / master_files
  - Phase 2（本期预留建表）：worker_accounts / worker_files / transfer_jobs
  - 直链缓存不落库（Phase 2 仅放进程内存 LRU）
"""

from __future__ import annotations

import json
import sqlite3
import urllib.parse
from collections.abc import Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from .contracts import MasterFileRef

SCHEMA_VERSION = 2
_VERIFIED_DB_KEYS: set[tuple[str, int]] = set()

_MIGRATION_V1 = """
-- ========== Phase 1 核心表 ==========
CREATE TABLE IF NOT EXISTS mappings (
  id           INTEGER PRIMARY KEY,
  name         TEXT NOT NULL UNIQUE,
  cloud_cid    TEXT NOT NULL,
  cloud_path   TEXT NOT NULL DEFAULT '',
  local_root   TEXT NOT NULL,
  emby_root    TEXT NOT NULL DEFAULT '',
  last_run_id  INTEGER,
  last_ok_at   TEXT,
  created_at   TEXT NOT NULL,
  updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_runs (
  id           INTEGER PRIMARY KEY,
  started_at   TEXT NOT NULL,
  finished_at  TEXT,
  mappings     TEXT NOT NULL,
  status       TEXT NOT NULL DEFAULT 'running'
               CHECK (status IN ('running','ok','partial','tripped','failed')),
  stats_json   TEXT NOT NULL DEFAULT '{}',
  api_calls    INTEGER NOT NULL DEFAULT 0,
  error        TEXT
);

CREATE TABLE IF NOT EXISTS master_dirs (
  cid           TEXT PRIMARY KEY,
  mapping_id    INTEGER NOT NULL REFERENCES mappings(id) ON DELETE CASCADE,
  parent_cid    TEXT NOT NULL,
  name          TEXT NOT NULL,
  rel_path      TEXT NOT NULL,
  local_rel     TEXT NOT NULL,
  local_key     TEXT NOT NULL,
  last_seen_run INTEGER NOT NULL
);
CREATE INDEX        IF NOT EXISTS idx_dirs_mapping ON master_dirs(mapping_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_dirs_local    ON master_dirs(mapping_id, local_key);

CREATE TABLE IF NOT EXISTS master_files (
  fid            TEXT PRIMARY KEY,
  mapping_id     INTEGER NOT NULL REFERENCES mappings(id) ON DELETE CASCADE,
  parent_cid     TEXT NOT NULL,
  pickcode       TEXT NOT NULL,
  sha1           TEXT NOT NULL DEFAULT ''
                 CHECK (sha1 = '' OR (length(sha1) = 40 AND sha1 = upper(sha1))),
  size           INTEGER NOT NULL,
  name           TEXT NOT NULL,
  ext            TEXT NOT NULL,
  rel_path       TEXT NOT NULL,
  mtime          INTEGER NOT NULL DEFAULT 0,
  file_type      TEXT NOT NULL CHECK (file_type IN ('video','subtitle')),
  local_rel      TEXT,
  local_key      TEXT,
  local_size     INTEGER,
  local_mtime_ns INTEGER,
  state          TEXT NOT NULL DEFAULT 'pending'
                 CHECK (state IN ('synced','legacy','pending','deferred','error','conflict','skipped')),
  state_detail   TEXT,
  attempts       INTEGER NOT NULL DEFAULT 0,
  first_seen_run INTEGER NOT NULL,
  last_seen_run  INTEGER NOT NULL,
  updated_at     TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_files_local  ON master_files(mapping_id, local_key) WHERE local_key IS NOT NULL;
CREATE INDEX        IF NOT EXISTS idx_files_map   ON master_files(mapping_id, file_type, state);
CREATE INDEX        IF NOT EXISTS idx_files_sha1  ON master_files(sha1) WHERE sha1 <> '';
CREATE UNIQUE INDEX IF NOT EXISTS uq_files_pc     ON master_files(pickcode) WHERE pickcode <> '';
CREATE INDEX        IF NOT EXISTS idx_files_parent ON master_files(parent_cid);

-- ========== Phase 2 预留表（本期建空表，后续按需 user_version 演进） ==========
CREATE TABLE IF NOT EXISTS worker_accounts (
  id                    INTEGER PRIMARY KEY,
  name                  TEXT NOT NULL UNIQUE,
  user_id               TEXT NOT NULL UNIQUE,
  cookie_path           TEXT NOT NULL,
  open_token_path       TEXT NOT NULL,
  auth_cookie_path      TEXT,
  enabled               INTEGER NOT NULL DEFAULT 1,
  weight                INTEGER NOT NULL DEFAULT 100,
  max_concurrent_xfer   INTEGER NOT NULL DEFAULT 1,
  rate                  REAL NOT NULL DEFAULT 2.0,
  transfer_dir_cid      TEXT NOT NULL DEFAULT '',
  space_total           INTEGER,
  space_used            INTEGER,
  space_checked_at      TEXT,
  space_high_watermark  REAL NOT NULL DEFAULT 0.90,
  state                 TEXT NOT NULL DEFAULT 'active'
                        CHECK (state IN ('active','cooldown','full','auth_failed','disabled')),
  cooldown_until        TEXT,
  fail_streak           INTEGER NOT NULL DEFAULT 0,
  last_error            TEXT,
  created_at            TEXT NOT NULL,
  updated_at            TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS worker_files (
  account_id      INTEGER NOT NULL REFERENCES worker_accounts(id) ON DELETE CASCADE,
  sha1            TEXT NOT NULL CHECK (length(sha1) = 40 AND sha1 = upper(sha1)),
  worker_fid      TEXT NOT NULL,
  worker_pickcode TEXT NOT NULL,
  size            INTEGER NOT NULL,
  name            TEXT NOT NULL DEFAULT '',
  source_fid      TEXT,
  method          TEXT NOT NULL CHECK (method IN ('share','rapid','existing')),
  state           TEXT NOT NULL DEFAULT 'ready' CHECK (state IN ('ready','missing','evicting')),
  created_at      TEXT NOT NULL,
  last_used_at    TEXT,
  hit_count       INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (account_id, sha1)
) WITHOUT ROWID;
CREATE INDEX        IF NOT EXISTS idx_wf_sha1 ON worker_files(sha1, state);
CREATE UNIQUE INDEX IF NOT EXISTS uq_wf_pc    ON worker_files(account_id, worker_pickcode);
CREATE INDEX        IF NOT EXISTS idx_wf_lru  ON worker_files(account_id, last_used_at);

CREATE TABLE IF NOT EXISTS transfer_jobs (
  id            INTEGER PRIMARY KEY,
  sha1          TEXT NOT NULL,
  source_fid    TEXT NOT NULL,
  account_id    INTEGER REFERENCES worker_accounts(id),
  method        TEXT NOT NULL,
  state         TEXT NOT NULL CHECK (state IN
                ('queued','sharing','receiving','verifying','done','failed','cleanup_pending')),
  share_code    TEXT,
  receive_code  TEXT,
  attempts      INTEGER NOT NULL DEFAULT 0,
  error         TEXT,
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_job_active  ON transfer_jobs(sha1) WHERE state NOT IN ('done','failed');
CREATE INDEX        IF NOT EXISTS idx_job_cleanup ON transfer_jobs(state) WHERE state = 'cleanup_pending';
"""

_MIGRATION_V2 = """
-- ========== Phase 2 完整播放中枢 + 加密保险箱 + 用户邀请（v1 -> v2 无损升级） ==========
ALTER TABLE master_files ADD COLUMN preid TEXT NOT NULL DEFAULT '';

CREATE TABLE IF NOT EXISTS vault_secrets (
  id          TEXT PRIMARY KEY,
  alg         TEXT NOT NULL,
  nonce       TEXT NOT NULL,
  ciphertext  TEXT NOT NULL,
  aad         TEXT NOT NULL,
  kek_version INTEGER NOT NULL DEFAULT 1,
  created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vault_wraps (
  id           INTEGER PRIMARY KEY,
  secret_id    TEXT NOT NULL REFERENCES vault_secrets(id) ON DELETE CASCADE,
  kind         TEXT NOT NULL CHECK (kind IN ('server','password','token')),
  lookup_hash  TEXT NOT NULL DEFAULT '',
  salt         TEXT NOT NULL DEFAULT '',
  kdf_params   TEXT NOT NULL DEFAULT '{}',
  wrapped_dek  TEXT NOT NULL,
  created_at   TEXT NOT NULL,
  last_used_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vwrap_sec    ON vault_wraps(secret_id, kind);
CREATE INDEX IF NOT EXISTS idx_vwrap_lookup ON vault_wraps(secret_id, kind, lookup_hash);

CREATE TABLE IF NOT EXISTS accounts (
  id                   INTEGER PRIMARY KEY,
  kind                 TEXT NOT NULL CHECK (kind IN ('pool','relay','user')),
  name                 TEXT NOT NULL,
  owner_emby_user_id   TEXT,
  uid_masked           TEXT NOT NULL DEFAULT '',
  uid_hash             TEXT NOT NULL DEFAULT '',
  login_app            TEXT NOT NULL DEFAULT '',
  secret_id            TEXT NOT NULL DEFAULT '',
  cache_dir_path       TEXT NOT NULL DEFAULT '/hub115_cache',
  cache_dir_cid        TEXT NOT NULL DEFAULT '',
  cache_quota_bytes    INTEGER NOT NULL DEFAULT 5497558138880,
  max_concurrent       INTEGER NOT NULL DEFAULT 5,
  weight               INTEGER NOT NULL DEFAULT 100,
  rate                 REAL NOT NULL DEFAULT 2.5,
  enabled              INTEGER NOT NULL DEFAULT 1,
  state                TEXT NOT NULL DEFAULT 'active'
                       CHECK (state IN ('active','cooldown','full','auth_failed','disabled')),
  cooldown_until       TEXT,
  space_total          INTEGER NOT NULL DEFAULT 0,
  space_used           INTEGER NOT NULL DEFAULT 0,
  space_checked_at     TEXT,
  fail_streak          INTEGER NOT NULL DEFAULT 0,
  last_error           TEXT,
  total_dispatches     INTEGER NOT NULL DEFAULT 0,
  created_at           TEXT NOT NULL,
  updated_at           TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_accounts_owner ON accounts(owner_emby_user_id) WHERE kind = 'user' AND owner_emby_user_id IS NOT NULL;
CREATE INDEX        IF NOT EXISTS idx_accounts_kind ON accounts(kind, enabled, state);

CREATE TABLE IF NOT EXISTS emby_users (
  emby_user_id         TEXT PRIMARY KEY,
  name                 TEXT NOT NULL DEFAULT '',
  mode                 TEXT NOT NULL DEFAULT 'pool'
                       CHECK (mode IN ('own','assigned','pool','master','local','deny')),
  assigned_account_id  INTEGER REFERENCES accounts(id) ON DELETE SET NULL,
  last_account_id      INTEGER,
  max_streams          INTEGER NOT NULL DEFAULT 3,
  daily_transfer_limit INTEGER NOT NULL DEFAULT 200,
  allow_transcode      INTEGER NOT NULL DEFAULT 0,
  enabled              INTEGER NOT NULL DEFAULT 1,
  expires_at           TEXT,
  note                 TEXT NOT NULL DEFAULT '',
  created_at           TEXT NOT NULL,
  updated_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS invites (
  id                INTEGER PRIMARY KEY,
  token_hash        TEXT NOT NULL UNIQUE,
  token_prefix      TEXT NOT NULL DEFAULT '',
  max_uses          INTEGER NOT NULL DEFAULT 1,
  used              INTEGER NOT NULL DEFAULT 0,
  expires_at        TEXT,
  bind_emby_user_id TEXT NOT NULL DEFAULT '',
  bind_emby_name    TEXT NOT NULL DEFAULT '',
  revoked           INTEGER NOT NULL DEFAULT 0,
  note              TEXT NOT NULL DEFAULT '',
  used_by_json      TEXT NOT NULL DEFAULT '[]',
  created_at        TEXT NOT NULL,
  updated_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS account_files (
  account_id    INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  sha1          TEXT NOT NULL CHECK (length(sha1) = 40 AND sha1 = upper(sha1)),
  file_id       TEXT NOT NULL,
  pickcode      TEXT NOT NULL,
  size          INTEGER NOT NULL DEFAULT 0,
  name          TEXT NOT NULL DEFAULT '',
  source_kind   TEXT NOT NULL DEFAULT 'master' CHECK (source_kind IN ('master','relay','scan')),
  state         TEXT NOT NULL DEFAULT 'ready' CHECK (state IN ('ready','missing','evicting')),
  created_at    TEXT NOT NULL,
  last_used_at  TEXT NOT NULL,
  hit_count     INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (account_id, sha1)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_af_sha1 ON account_files(sha1, state);
CREATE INDEX IF NOT EXISTS idx_af_lru  ON account_files(account_id, last_used_at);

CREATE TABLE IF NOT EXISTS play_events (
  id              INTEGER PRIMARY KEY,
  ts              INTEGER NOT NULL,
  emby_user_id    TEXT NOT NULL DEFAULT '',
  emby_user_name  TEXT NOT NULL DEFAULT '',
  account_id      INTEGER,
  account_name    TEXT NOT NULL DEFAULT '',
  tier            TEXT NOT NULL DEFAULT '',
  sha1            TEXT NOT NULL DEFAULT '',
  pickcode        TEXT NOT NULL DEFAULT '',
  item_id         TEXT NOT NULL DEFAULT '',
  name            TEXT NOT NULL DEFAULT '',
  ua              TEXT NOT NULL DEFAULT '',
  client_type     TEXT NOT NULL DEFAULT '',
  ip              TEXT NOT NULL DEFAULT '',
  status          INTEGER NOT NULL DEFAULT 302,
  ms              INTEGER NOT NULL DEFAULT 0,
  detail          TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_pe_ts   ON play_events(ts);
CREATE INDEX IF NOT EXISTS idx_pe_user ON play_events(emby_user_id, ts);

CREATE TABLE IF NOT EXISTS ua_bans (
  id           INTEGER PRIMARY KEY,
  emby_user_id TEXT NOT NULL DEFAULT '',
  ua_pattern   TEXT NOT NULL,
  reason       TEXT NOT NULL DEFAULT '',
  created_at   TEXT NOT NULL
);
"""

MIGRATIONS: list[tuple[int, str]] = [
    (1, _MIGRATION_V1),
    (2, _MIGRATION_V2),
]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True, slots=True)
class MappingRow:
    id: int
    name: str
    cloud_cid: str
    cloud_path: str
    local_root: str
    emby_root: str
    last_run_id: Optional[int]
    last_ok_at: Optional[str]


@dataclass(frozen=True, slots=True)
class DirRow:
    cid: str
    mapping_id: int
    parent_cid: str
    name: str
    rel_path: str
    local_rel: str
    local_key: str
    last_seen_run: int


@dataclass(frozen=True, slots=True)
class FileRow:
    fid: str
    mapping_id: int
    parent_cid: str
    pickcode: str
    sha1: str
    size: int
    name: str
    ext: str
    rel_path: str
    mtime: int
    file_type: str
    local_rel: Optional[str]
    local_key: Optional[str]
    local_size: Optional[int]
    local_mtime_ns: Optional[int]
    state: str
    state_detail: Optional[str]
    attempts: int
    first_seen_run: int
    last_seen_run: int
    updated_at: str


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """显式 BEGIN IMMEDIATE 写事务上下文（COMMIT 失败也会安全回滚）。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def ensure_schema(conn: sqlite3.Connection) -> int:
    """按 PRAGMA user_version 顺序执行未应用的建表与迁移脚本。"""
    cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if cur_ver > SCHEMA_VERSION:
        raise RuntimeError(
            f"数据库 schema 版本 (v{cur_ver}) 高于当前代码支持版本 (v{SCHEMA_VERSION})，请升级 hub115 后再运行。"
        )
    if cur_ver == SCHEMA_VERSION:
        return cur_ver

    with transaction(conn):
        cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
        for ver, sql in MIGRATIONS:
            if ver > cur_ver:
                # executescript 会隐式提交当前事务，逐条拆分执行以保持在 BEGIN IMMEDIATE 内
                for stmt in _split_sql_statements(sql):
                    conn.execute(stmt)
                conn.execute(f"PRAGMA user_version = {ver}")
                cur_ver = ver
    return cur_ver


def _split_sql_statements(script: str) -> list[str]:
    stmts: list[str] = []
    buf: list[str] = []
    for line in script.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("--"):
            continue
        buf.append(line)
        joined = "\n".join(buf)
        if sqlite3.complete_statement(joined):
            stmts.append(joined.strip())
            buf.clear()
    if buf:
        tail = "\n".join(buf).strip()
        if tail:
            stmts.append(tail)
    return stmts


def connect(path: Path | None, *, readonly: bool = False, check_same_thread: bool = True) -> sqlite3.Connection:
    """
    打开 SQLite 连接：
      - path=None：内存库（用于 DB 尚不存在时的 dry-run，零磁盘副作用）；
      - readonly=True：?mode=ro + query_only=ON（不触发任何 WAL 写操作）；
      - readonly=False：自动建父目录、启用 WAL 并执行 ensure_schema。
    """
    if path is None:
        conn = sqlite3.connect(":memory:", timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        for p in ("foreign_keys=ON", "temp_store=MEMORY"):
            conn.execute(f"PRAGMA {p}")
        ensure_schema(conn)
        return conn

    p = Path(path)
    if readonly:
        uri_path = urllib.parse.quote(p.resolve().as_posix(), safe="/:")
        conn = sqlite3.connect(
            f"file:{uri_path}?mode=ro",
            uri=True,
            timeout=30.0,
            isolation_level=None,
            check_same_thread=check_same_thread,
        )
        conn.row_factory = sqlite3.Row
        for pr in ("query_only=ON", "foreign_keys=ON", "busy_timeout=30000", "temp_store=MEMORY", "cache_size=-20000"):
            conn.execute(f"PRAGMA {pr}")
        db_key = (str(p.resolve()), int(p.stat().st_ino or 0) if hasattr(p.stat(), "st_ino") else 0)
        if db_key not in _VERIFIED_DB_KEYS:
            cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if cur_ver > SCHEMA_VERSION:
                conn.close()
                raise RuntimeError(
                    f"数据库 schema 版本 (v{cur_ver}) 高于当前代码支持版本 (v{SCHEMA_VERSION})，请升级 hub115。"
                )
            if cur_ver == 0:
                conn.close()
                raise RuntimeError(f"数据库文件尚未初始化 (user_version=0): {p}")
            if len(_VERIFIED_DB_KEYS) < 64:
                _VERIFIED_DB_KEYS.add(db_key)
        return conn

    existed_before = p.is_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=30.0, isolation_level=None, check_same_thread=check_same_thread)
    conn.row_factory = sqlite3.Row
    db_key_w = (str(p.resolve()), int(p.stat().st_ino or 0) if (existed_before and hasattr(p.stat(), "st_ino")) else -1)
    if existed_before and db_key_w[1] >= 0 and db_key_w in _VERIFIED_DB_KEYS:
        for pr in ("synchronous=NORMAL", "foreign_keys=ON", "busy_timeout=30000", "temp_store=MEMORY", "cache_size=-20000"):
            conn.execute(f"PRAGMA {pr}")
        return conn
    for pr in (
        "journal_mode=WAL",
        "synchronous=NORMAL",
        "foreign_keys=ON",
        "busy_timeout=30000",
        "temp_store=MEMORY",
        "cache_size=-20000",
    ):
        conn.execute(f"PRAGMA {pr}")
    ensure_schema(conn)
    try:
        st_now = p.stat()
        if len(_VERIFIED_DB_KEYS) < 64:
            _VERIFIED_DB_KEYS.add((str(p.resolve()), int(getattr(st_now, "st_ino", 0) or 0)))
    except OSError:
        pass
    return conn


# ---------------------------------------------------------------- Phase 1 DAO

def load_mapping_row(conn: sqlite3.Connection, name: str) -> Optional[MappingRow]:
    row = conn.execute(
        "SELECT id, name, cloud_cid, cloud_path, local_root, emby_root, last_run_id, last_ok_at "
        "FROM mappings WHERE name = ?",
        (name,),
    ).fetchone()
    if row is None:
        return None
    return MappingRow(
        id=int(row["id"]),
        name=str(row["name"]),
        cloud_cid=str(row["cloud_cid"]),
        cloud_path=str(row["cloud_path"]),
        local_root=str(row["local_root"]),
        emby_root=str(row["emby_root"]),
        last_run_id=int(row["last_run_id"]) if row["last_run_id"] is not None else None,
        last_ok_at=str(row["last_ok_at"]) if row["last_ok_at"] is not None else None,
    )


def ensure_mapping_row(
    conn: sqlite3.Connection,
    *,
    name: str,
    cloud_cid: str,
    cloud_path: str,
    local_root: str,
    emby_root: str,
) -> MappingRow:
    now = utc_now_iso()
    existing = load_mapping_row(conn, name)
    if existing is None:
        with transaction(conn):
            cur = conn.execute(
                "INSERT INTO mappings(name, cloud_cid, cloud_path, local_root, emby_root, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (name, cloud_cid, cloud_path, local_root, emby_root, now, now),
            )
            mid = int(cur.lastrowid)
        return MappingRow(
            id=mid,
            name=name,
            cloud_cid=cloud_cid,
            cloud_path=cloud_path,
            local_root=local_root,
            emby_root=emby_root,
            last_run_id=None,
            last_ok_at=None,
        )
    if existing.cloud_path != cloud_path or existing.local_root != local_root or existing.emby_root != emby_root:
        with transaction(conn):
            conn.execute(
                "UPDATE mappings SET cloud_path = ?, local_root = ?, emby_root = ?, updated_at = ? WHERE id = ?",
                (cloud_path, local_root, emby_root, now, existing.id),
            )
        return MappingRow(
            id=existing.id,
            name=existing.name,
            cloud_cid=existing.cloud_cid,
            cloud_path=cloud_path,
            local_root=local_root,
            emby_root=emby_root,
            last_run_id=existing.last_run_id,
            last_ok_at=existing.last_ok_at,
        )
    return existing


def mark_mapping_synced(conn: sqlite3.Connection, mapping_id: int, run_id: int, *, ok: bool) -> None:
    now = utc_now_iso()
    with transaction(conn):
        if ok:
            conn.execute(
                "UPDATE mappings SET last_run_id = ?, last_ok_at = ?, updated_at = ? WHERE id = ?",
                (run_id, now, now, mapping_id),
            )
        else:
            conn.execute(
                "UPDATE mappings SET last_run_id = ?, updated_at = ? WHERE id = ?",
                (run_id, now, mapping_id),
            )


def load_mapping_dirs(conn: sqlite3.Connection, mapping_id: int) -> dict[str, DirRow]:
    rows = conn.execute(
        "SELECT cid, mapping_id, parent_cid, name, rel_path, local_rel, local_key, last_seen_run "
        "FROM master_dirs WHERE mapping_id = ?",
        (mapping_id,),
    ).fetchall()
    return {
        str(r["cid"]): DirRow(
            cid=str(r["cid"]),
            mapping_id=int(r["mapping_id"]),
            parent_cid=str(r["parent_cid"]),
            name=str(r["name"]),
            rel_path=str(r["rel_path"]),
            local_rel=str(r["local_rel"]),
            local_key=str(r["local_key"]),
            last_seen_run=int(r["last_seen_run"]),
        )
        for r in rows
    }


def load_mapping_files(conn: sqlite3.Connection, mapping_id: int) -> dict[str, FileRow]:
    rows = conn.execute(
        "SELECT fid, mapping_id, parent_cid, pickcode, sha1, size, name, ext, rel_path, mtime, "
        "file_type, local_rel, local_key, local_size, local_mtime_ns, state, state_detail, "
        "attempts, first_seen_run, last_seen_run, updated_at "
        "FROM master_files WHERE mapping_id = ?",
        (mapping_id,),
    ).fetchall()
    return {
        str(r["fid"]): FileRow(
            fid=str(r["fid"]),
            mapping_id=int(r["mapping_id"]),
            parent_cid=str(r["parent_cid"]),
            pickcode=str(r["pickcode"]),
            sha1=str(r["sha1"]),
            size=int(r["size"]),
            name=str(r["name"]),
            ext=str(r["ext"]),
            rel_path=str(r["rel_path"]),
            mtime=int(r["mtime"]),
            file_type=str(r["file_type"]),
            local_rel=str(r["local_rel"]) if r["local_rel"] is not None else None,
            local_key=str(r["local_key"]) if r["local_key"] is not None else None,
            local_size=int(r["local_size"]) if r["local_size"] is not None else None,
            local_mtime_ns=int(r["local_mtime_ns"]) if r["local_mtime_ns"] is not None else None,
            state=str(r["state"]),
            state_detail=str(r["state_detail"]) if r["state_detail"] is not None else None,
            attempts=int(r["attempts"]),
            first_seen_run=int(r["first_seen_run"]),
            last_seen_run=int(r["last_seen_run"]),
            updated_at=str(r["updated_at"]),
        )
        for r in rows
    }


def create_sync_run(conn: sqlite3.Connection, mapping_names: Sequence[str]) -> int:
    now = utc_now_iso()
    with transaction(conn):
        cur = conn.execute(
            "INSERT INTO sync_runs(started_at, mappings, status, stats_json, api_calls) VALUES (?, ?, 'running', '{}', 0)",
            (now, json.dumps(list(mapping_names), ensure_ascii=False)),
        )
        return int(cur.lastrowid)


def finish_sync_run(
    conn: sqlite3.Connection,
    run_id: int,
    *,
    status: str,
    stats: Mapping[str, Any],
    api_calls: int,
    error: str = "",
) -> None:
    now = utc_now_iso()
    with transaction(conn):
        conn.execute(
            "UPDATE sync_runs SET finished_at = ?, status = ?, stats_json = ?, api_calls = ?, error = ? WHERE id = ?",
            (now, status, json.dumps(stats, ensure_ascii=False), int(api_calls), error or None, run_id),
        )


def _chunk_list(seq: Sequence[Any], size: int = 500) -> Iterator[Sequence[Any]]:
    step = max(1, int(size))
    for i in range(0, len(seq), step):
        yield seq[i : i + step]


def apply_dir_changes(
    conn: sqlite3.Connection,
    *,
    mapping_id: int,
    deletes: Sequence[str],
    upserts: Sequence[Mapping[str, Any]],
    moved_cids: Optional[Sequence[str]] = None,
) -> None:
    """在单次原子事务内更新 master_dirs（仅对确有路径变更的目录暂存 local_key，避免全量未变目录重建唯一索引）。"""
    if not deletes and not upserts:
        return
    with transaction(conn):
        for part in _chunk_list(list(deletes), 2000):
            ph = ",".join("?" for _ in part)
            conn.execute(f"DELETE FROM master_dirs WHERE mapping_id = ? AND cid IN ({ph})", [mapping_id, *part])

        if upserts:
            tmp_targets = list(moved_cids) if moved_cids is not None else [str(d["cid"]) for d in upserts]
            for part in _chunk_list(tmp_targets, 2000):
                ph = ",".join("?" for _ in part)
                conn.execute(
                    f"UPDATE master_dirs SET local_key = '__tmp__:' || cid WHERE cid IN ({ph})",
                    part,
                )
            for part in _chunk_list(list(upserts), 2000):
                conn.executemany(
                    "INSERT INTO master_dirs(cid, mapping_id, parent_cid, name, rel_path, local_rel, local_key, last_seen_run) "
                    "VALUES (:cid, :mapping_id, :parent_cid, :name, :rel_path, :local_rel, :local_key, :last_seen_run) "
                    "ON CONFLICT(cid) DO UPDATE SET "
                    "mapping_id=excluded.mapping_id, parent_cid=excluded.parent_cid, name=excluded.name, "
                    "rel_path=excluded.rel_path, local_rel=excluded.local_rel, local_key=excluded.local_key, "
                    "last_seen_run=excluded.last_seen_run",
                    part,
                )


def apply_file_changes(
    conn: sqlite3.Connection,
    *,
    mapping_id: int,
    deletes: Sequence[str],
    upserts: Sequence[Mapping[str, Any]],
    inplace_updates: Sequence[Mapping[str, Any]] = (),
    moved_fids: Optional[Sequence[str]] = None,
) -> None:
    """
    在单次原子事务内高速更新 master_files：
      1) 按 mapping_id 删除本 mapping 过期行；
      2) inplace_updates（纯原地覆写，路径/pickcode/sha1 均未变）：走轻量 UPDATE，完全不碰 uq_files_local / uq_files_pc / idx_files_sha1 / idx_files_parent 四大索引；
      3) 仅对路径发生变更的 moved_fids 清空 local_key 防跨批改名/互换撞 UNIQUE（纯新增 INSERT 零额外 UPDATE）；
      4) 分块（2000/批）executemany 原子提交。
    """
    if not deletes and not upserts and not inplace_updates:
        return
    with transaction(conn):
        for part in _chunk_list(list(deletes), 2000):
            ph = ",".join("?" for _ in part)
            conn.execute(f"DELETE FROM master_files WHERE mapping_id = ? AND fid IN ({ph})", [mapping_id, *part])

        if inplace_updates:
            for part in _chunk_list(list(inplace_updates), 2000):
                conn.executemany(
                    "UPDATE master_files SET "
                    "local_size=:local_size, local_mtime_ns=:local_mtime_ns, "
                    "state=:state, state_detail=:state_detail, attempts=:attempts, "
                    "last_seen_run=:last_seen_run, updated_at=:updated_at "
                    "WHERE fid=:fid",
                    part,
                )

        if upserts:
            null_targets = list(moved_fids) if moved_fids is not None else [str(f["fid"]) for f in upserts]
            for part in _chunk_list(null_targets, 2000):
                ph = ",".join("?" for _ in part)
                conn.execute(f"UPDATE master_files SET local_key = NULL WHERE fid IN ({ph})", part)
            for part in _chunk_list(list(upserts), 2000):
                conn.executemany(
                    "INSERT INTO master_files("
                    "fid, mapping_id, parent_cid, pickcode, sha1, size, name, ext, rel_path, mtime, "
                    "file_type, local_rel, local_key, local_size, local_mtime_ns, state, state_detail, "
                    "attempts, first_seen_run, last_seen_run, updated_at"
                    ") VALUES ("
                    ":fid, :mapping_id, :parent_cid, :pickcode, :sha1, :size, :name, :ext, :rel_path, :mtime, "
                    ":file_type, :local_rel, :local_key, :local_size, :local_mtime_ns, :state, :state_detail, "
                    ":attempts, :first_seen_run, :last_seen_run, :updated_at"
                    ") ON CONFLICT(fid) DO UPDATE SET "
                    "mapping_id=excluded.mapping_id, parent_cid=excluded.parent_cid, pickcode=excluded.pickcode, "
                    "sha1=excluded.sha1, size=excluded.size, name=excluded.name, ext=excluded.ext, "
                    "rel_path=excluded.rel_path, mtime=excluded.mtime, file_type=excluded.file_type, "
                    "local_rel=excluded.local_rel, local_key=excluded.local_key, "
                    "local_size=excluded.local_size, local_mtime_ns=excluded.local_mtime_ns, "
                    "state=excluded.state, state_detail=excluded.state_detail, attempts=excluded.attempts, "
                    "last_seen_run=excluded.last_seen_run, updated_at=excluded.updated_at",
                    part,
                )


def touch_last_seen_files(conn: sqlite3.Connection, fids: Iterable[str], run_id: int) -> None:
    fid_list = [str(x) for x in fids if x]
    if not fid_list:
        return
    with transaction(conn):
        for part in _chunk_list(fid_list, 2000):
            ph = ",".join("?" for _ in part)
            conn.execute(
                f"UPDATE master_files SET last_seen_run = ? WHERE fid IN ({ph})",
                [run_id, *part],
            )


def lookup_master_for_gateway(
    conn: sqlite3.Connection,
    pickcode: str,
    sha1: str,
) -> Optional[MasterFileRef]:
    """
    302 播放网关只读查主索引：先按 pickcode 精准查（uq_files_pc，若带 sha1 则双重校验防单因子绕过），
    未命中按 40 位大写 sha1 回退查（idx_files_sha1）。
    注意：SQLite 部分索引要求 WHERE 显式包含 `pickcode <> ''` / `sha1 <> ''` 才会命中 B-Tree 索引，避免 38 万行全表扫描。
    """
    row = None
    sha1_u = str(sha1 or "").strip().upper()
    if pickcode:
        cand = conn.execute(
            "SELECT fid, pickcode, sha1, size, name FROM master_files "
            "WHERE pickcode = ? AND pickcode <> '' AND file_type = 'video' LIMIT 1",
            (pickcode,),
        ).fetchone()
        if cand is not None:
            stored_sha1 = str(cand["sha1"] or "").upper()
            # 容错：URL 未传有效 40 位 sha1（如全 0 诊断占位）或两者一致时放行；显式传入其他 40 位 sha1 且不匹配时拒绝
            if (not sha1_u) or sha1_u == ("0" * 40) or (not stored_sha1) or stored_sha1 == sha1_u:
                row = cand
    if row is None and sha1_u and sha1_u != ("0" * 40):
        row = conn.execute(
            "SELECT fid, pickcode, sha1, size, name FROM master_files "
            "WHERE sha1 = ? AND sha1 <> '' AND file_type = 'video' ORDER BY updated_at DESC, fid DESC LIMIT 1",
            (sha1_u,),
        ).fetchone()
    if row is None:
        return None
    return MasterFileRef(
        fid=str(row["fid"]),
        pickcode=str(row["pickcode"]),
        sha1=str(row["sha1"]),
        size=int(row["size"]),
        name=str(row["name"]),
    )


def get_status_summary(
    conn: sqlite3.Connection,
    *,
    mapping_names: Optional[Sequence[str]] = None,
) -> dict[str, Any]:
    """只读汇总数据库状态（供 `hub115 status` 使用，不联网）。"""
    schema_ver = int(conn.execute("PRAGMA user_version").fetchone()[0])

    if mapping_names:
        ph = ",".join("?" for _ in mapping_names)
        map_rows = conn.execute(
            f"SELECT id, name, cloud_cid, cloud_path, local_root, emby_root, last_run_id, last_ok_at "
            f"FROM mappings WHERE name IN ({ph}) ORDER BY id",
            list(mapping_names),
        ).fetchall()
    else:
        map_rows = conn.execute(
            "SELECT id, name, cloud_cid, cloud_path, local_root, emby_root, last_run_id, last_ok_at "
            "FROM mappings ORDER BY id"
        ).fetchall()

    mappings_out: list[dict[str, Any]] = []
    for mr in map_rows:
        mid = int(mr["id"])
        dir_cnt = int(conn.execute("SELECT COUNT(*) FROM master_dirs WHERE mapping_id = ?", (mid,)).fetchone()[0])
        stat_rows = conn.execute(
            "SELECT file_type, state, COUNT(*) AS cnt, COALESCE(SUM(size), 0) AS total_size "
            "FROM master_files WHERE mapping_id = ? GROUP BY file_type, state",
            (mid,),
        ).fetchall()
        video_by_state: dict[str, int] = {}
        sub_by_state: dict[str, int] = {}
        video_bytes = 0
        sub_bytes = 0
        for sr in stat_rows:
            ft = str(sr["file_type"])
            st = str(sr["state"])
            cnt = int(sr["cnt"])
            sz = int(sr["total_size"])
            if ft == "video":
                video_by_state[st] = cnt
                video_bytes += sz
            else:
                sub_by_state[st] = cnt
                sub_bytes += sz
        mappings_out.append(
            {
                "name": str(mr["name"]),
                "cloud_cid": str(mr["cloud_cid"]),
                "cloud_path": str(mr["cloud_path"]),
                "local_root": str(mr["local_root"]),
                "emby_root": str(mr["emby_root"]),
                "last_run_id": mr["last_run_id"],
                "last_ok_at": mr["last_ok_at"],
                "dirs": dir_cnt,
                "videos": {"total": sum(video_by_state.values()), "bytes": video_bytes, "by_state": video_by_state},
                "subtitles": {"total": sum(sub_by_state.values()), "bytes": sub_bytes, "by_state": sub_by_state},
            }
        )

    last_runs = [
        dict(r)
        for r in conn.execute(
            "SELECT id, started_at, finished_at, mappings, status, api_calls, error "
            "FROM sync_runs ORDER BY id DESC LIMIT 5"
        ).fetchall()
    ]
    if schema_ver >= 2:
        worker_acc_cnt = int(conn.execute("SELECT COUNT(*) FROM accounts WHERE kind IN ('pool','relay')").fetchone()[0])
        user_acc_cnt = int(conn.execute("SELECT COUNT(*) FROM accounts WHERE kind = 'user'").fetchone()[0])
        worker_file_cnt = int(conn.execute("SELECT COUNT(*) FROM account_files WHERE state = 'ready'").fetchone()[0])
    else:
        worker_acc_cnt = int(conn.execute("SELECT COUNT(*) FROM worker_accounts").fetchone()[0])
        user_acc_cnt = 0
        worker_file_cnt = int(conn.execute("SELECT COUNT(*) FROM worker_files").fetchone()[0])
    pending_cleanup = int(
        conn.execute("SELECT COUNT(*) FROM transfer_jobs WHERE state = 'cleanup_pending'").fetchone()[0]
    )

    return {
        "schema_version": schema_ver,
        "mappings": mappings_out,
        "recent_runs": last_runs,
        "phase2_pool": {
            "worker_accounts": worker_acc_cnt,
            "user_accounts": user_acc_cnt,
            "worker_files": worker_file_cnt,
            "cleanup_pending_jobs": pending_cleanup,
        },
    }


__all__ = [
    "SCHEMA_VERSION",
    "MIGRATIONS",
    "utc_now_iso",
    "MappingRow",
    "DirRow",
    "FileRow",
    "transaction",
    "ensure_schema",
    "connect",
    "load_mapping_row",
    "ensure_mapping_row",
    "mark_mapping_synced",
    "load_mapping_dirs",
    "load_mapping_files",
    "create_sync_run",
    "finish_sync_run",
    "apply_dir_changes",
    "apply_file_changes",
    "touch_last_seen_files",
    "lookup_master_for_gateway",
    "get_status_summary",
]
