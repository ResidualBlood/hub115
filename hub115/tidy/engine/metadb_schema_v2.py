# -*- coding: utf-8 -*-
"""
离线元数据源 Schema v2.0 共享定义（存储无关 / 可公开分发）：
  1. ctmdb.sqlite        — 公共只读元数据包（0 路径、0 网盘标记、0 运行日志）
  2. ctmdb_fp.sqlite     — 可选公共只读指纹包（合并视频与原盘 SHA-1，仅含内容特征与发布名）
  3. ctmdb_local.sqlite  — 本机可写叠加层（journal_mode=DELETE，永不分发；支持 SMB 只读 + outbox 投递）

本模块仅使用 Python 标准库，由 media_tidy/core 与 hub115/tidy/engine 保持逐字节同源，
同时承载：
  - 三库完整 DDL 与中性词表/证据位映射
  - 结构化画质字段提取与 runtime 推导（quality_dir / folder_name）
  - v2 目录/三文件布局与 v1.x 遗留只读库自动识别
  - 公开库防泄漏审计闸门（audit_public_db）
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import sqlite3
import urllib.parse
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

SQLITE_MAGIC = b"SQLite format 3\x00"

# 空文件（0 字节）的固定 SHA-1 哈希：严禁用于内容指纹匹配或入库，防止任意 0 字节文件互相错配
EMPTY_FILE_SHA1 = "DA39A3EE5E6B4B0D3255BFEF95601890AFD80709"

SCHEMA_VERSION_V2 = "2.0"

ROLE_PUBLIC_META = "public_meta"
ROLE_PUBLIC_FP = "public_fp"
ROLE_LOCAL_OVERLAY = "local_overlay"

DEFAULT_META_FILENAME = "ctmdb.sqlite"
DEFAULT_FP_FILENAME = "ctmdb_fp.sqlite"
DEFAULT_LOCAL_FILENAME = "ctmdb_local.sqlite"
DEFAULT_OUTBOX_DIRNAME = "outbox"

# 中性证据来源位（替代 v1 与私有管线绑定的 sources_mask）
EVIDENCE_TMDB = 1
EVIDENCE_DOUBAN = 2
EVIDENCE_IMDB = 4
EVIDENCE_BLURAY = 8
EVIDENCE_CURATED = 16
EVIDENCE_LIVE = 32

VALID_SERIES_CATS = frozenset({"ANI", "DOC", "SHOW", "CHN", "HKG", "TWN", "JPN", "KOR", "ENG", "OTS"})
VALID_ISO_ROLES = frozenset({"", "movie", "tv", "pack", "music", "ots", "bonus"})

# 剧集画质分类标准标签
Q_1080 = "1080p"
Q_2160_HDR = "2160p.hdr"
Q_2160_DV = "2160p.dv"
Q_2160_SDR = "2160p"
VALID_QUALITY_TAGS = frozenset({Q_1080, Q_2160_SDR, Q_2160_HDR, Q_2160_DV})

# 公开元数据包必需核心表
PUBLIC_META_REQUIRED_TABLES = (
    "dataset_info",
    "media_master",
    "media_id_map",
    "media_aliases",
)
# 公开指纹包必需核心表
PUBLIC_FP_REQUIRED_TABLES = (
    "dataset_info",
    "file_fingerprint",
    "file_name_index",
)
# 本机叠加层必需核心表
LOCAL_OVERLAY_REQUIRED_TABLES = (
    "local_info",
    "local_overrides",
    "local_fingerprint",
    "local_file_names",
    "local_release_aliases",
    "local_layout_overrides",
    "api_miss_cache",
    "sink_journal",
    "writeback_journal",
)

# =====================================================================
# 1. 公共元数据包 DDL (ctmdb.sqlite)
# =====================================================================
PUBLIC_META_DDL: str = """
PRAGMA encoding = 'UTF-8';

CREATE TABLE IF NOT EXISTS dataset_info (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS raw_tmdb_movie (
    tmdb_id        INTEGER PRIMARY KEY CHECK (tmdb_id > 0),
    imdb_id        TEXT,
    title          TEXT,
    original_title TEXT,
    year           INTEGER,
    json_zlib      BLOB NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_raw_tmdb_movie_imdb
    ON raw_tmdb_movie(imdb_id) WHERE imdb_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS raw_tmdb_tv (
    tmdb_id       INTEGER PRIMARY KEY CHECK (tmdb_id > 0),
    imdb_id       TEXT,
    tvdb_id       INTEGER,
    name          TEXT,
    original_name TEXT,
    year          INTEGER,
    json_zlib     BLOB NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_raw_tmdb_tv_imdb
    ON raw_tmdb_tv(imdb_id) WHERE imdb_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_raw_tmdb_tv_tvdb
    ON raw_tmdb_tv(tvdb_id) WHERE tvdb_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS raw_douban (
    douban_id       INTEGER PRIMARY KEY CHECK (douban_id > 0),
    media_hint      TEXT NOT NULL DEFAULT 'movie',
    raw_imdb_id     TEXT,
    imdb_link_conf  REAL NOT NULL DEFAULT 0.0,
    title_zh        TEXT,
    title_orig      TEXT,
    year            INTEGER,
    json_zlib       BLOB NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_raw_douban_imdb
    ON raw_douban(raw_imdb_id) WHERE raw_imdb_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS raw_bluray_bridge (
    id           INTEGER PRIMARY KEY,
    tmdb_id      INTEGER,
    imdb_id      TEXT,
    douban_id    INTEGER,
    year         INTEGER,
    title_cn     TEXT,
    title_origin TEXT,
    media_type   TEXT DEFAULT 'movie'
);
CREATE INDEX IF NOT EXISTS idx_bluray_tmdb
    ON raw_bluray_bridge(media_type, tmdb_id) WHERE tmdb_id IS NOT NULL AND tmdb_id > 0;
CREATE INDEX IF NOT EXISTS idx_bluray_imdb
    ON raw_bluray_bridge(imdb_id) WHERE imdb_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_bluray_douban
    ON raw_bluray_bridge(douban_id) WHERE douban_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS media_master (
    media_uid          INTEGER PRIMARY KEY AUTOINCREMENT,
    media_type         TEXT NOT NULL CHECK (media_type IN ('movie', 'tv')),
    tmdb_id            INTEGER CHECK (tmdb_id IS NULL OR tmdb_id > 0),
    imdb_id            TEXT,
    douban_id          INTEGER CHECK (douban_id IS NULL OR douban_id > 0),
    tvdb_id            INTEGER CHECK (tvdb_id IS NULL OR tvdb_id > 0),

    title_tmdb_zh      TEXT,
    title_douban_zh    TEXT,
    title_en           TEXT,
    title_original     TEXT,
    title_best_zh      TEXT NOT NULL CHECK (LENGTH(TRIM(title_best_zh)) > 0),
    title_source       TEXT NOT NULL DEFAULT 'original',
    year               INTEGER,
    series_category    TEXT NOT NULL DEFAULT '',

    release_date       TEXT,
    runtime            INTEGER,
    status             TEXT,
    original_language  TEXT,
    countries_json     TEXT,
    genres_json        TEXT,
    languages_json     TEXT,
    overview_zh        TEXT,
    tagline            TEXT,
    collection_id      INTEGER,
    collection_name    TEXT,

    number_of_seasons  INTEGER,
    number_of_episodes INTEGER,

    directors_json     TEXT,
    writers_json       TEXT,
    cast_json          TEXT,

    tmdb_rating        REAL,
    tmdb_votes         INTEGER,
    douban_rating      REAL,
    douban_votes       INTEGER,
    imdb_rating        REAL,
    imdb_votes         INTEGER,

    poster_tmdb        TEXT,
    backdrop_tmdb      TEXT,
    poster_douban      TEXT,

    evidence_mask      INTEGER NOT NULL DEFAULT 0,
    link_confidence    INTEGER NOT NULL DEFAULT 100,
    link_method        TEXT,
    locked             INTEGER NOT NULL DEFAULT 0,
    updated_at         TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_master_type_tmdb
    ON media_master(media_type, tmdb_id) WHERE tmdb_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_master_type_imdb
    ON media_master(media_type, imdb_id) WHERE imdb_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_master_douban
    ON media_master(douban_id) WHERE douban_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_master_imdb
    ON media_master(imdb_id) WHERE imdb_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_master_tvdb
    ON media_master(tvdb_id) WHERE tvdb_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_master_type_year
    ON media_master(media_type, year);

CREATE TABLE IF NOT EXISTS media_id_map (
    id_type    TEXT NOT NULL CHECK (id_type IN ('imdb', 'tmdb', 'douban', 'tvdb')),
    id_value   TEXT NOT NULL,
    media_type TEXT NOT NULL CHECK (media_type IN ('movie', 'tv')),
    media_uid  INTEGER NOT NULL,
    is_primary INTEGER NOT NULL DEFAULT 1,
    confidence INTEGER NOT NULL DEFAULT 100,
    source     TEXT NOT NULL,
    PRIMARY KEY (id_type, id_value, media_type, media_uid)
);
CREATE INDEX IF NOT EXISTS idx_id_map_lookup
    ON media_id_map(id_type, id_value, is_primary DESC, confidence DESC);
CREATE INDEX IF NOT EXISTS idx_id_map_uid
    ON media_id_map(media_uid);

CREATE TABLE IF NOT EXISTS media_aliases (
    alias_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    media_uid  INTEGER NOT NULL,
    media_type TEXT NOT NULL,
    year       INTEGER,
    alias      TEXT NOT NULL,
    norm_key   TEXT NOT NULL,
    alias_type TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_aliases_norm ON media_aliases(norm_key, media_type, year);
CREATE INDEX IF NOT EXISTS idx_aliases_uid  ON media_aliases(media_uid);

CREATE TABLE IF NOT EXISTS media_release_aliases (
    norm_key     TEXT NOT NULL,
    media_type   TEXT NOT NULL CHECK (media_type IN ('movie', 'tv')),
    tmdb_id      INTEGER NOT NULL CHECK (tmdb_id > 0),
    sample_alias TEXT NOT NULL,
    n_files      INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (norm_key, media_type, tmdb_id)
);
CREATE INDEX IF NOT EXISTS idx_rel_aliases_lookup ON media_release_aliases(norm_key, media_type);
CREATE INDEX IF NOT EXISTS idx_rel_aliases_tmdb   ON media_release_aliases(media_type, tmdb_id);
"""

PUBLIC_META_FTS_DDL: str = """
CREATE VIRTUAL TABLE IF NOT EXISTS media_aliases_fts USING fts5(
    alias,
    norm_key,
    media_uid UNINDEXED,
    media_type UNINDEXED,
    year UNINDEXED,
    tokenize = 'trigram'
);
"""

# =====================================================================
# 2. 公共指纹包 DDL (ctmdb_fp.sqlite)
# =====================================================================
PUBLIC_FP_DDL: str = """
PRAGMA encoding = 'UTF-8';

CREATE TABLE IF NOT EXISTS dataset_info (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS file_fingerprint (
    sha1            TEXT PRIMARY KEY CHECK (LENGTH(sha1) = 40),
    file_size       INTEGER NOT NULL DEFAULT 0,
    kind            TEXT NOT NULL CHECK (kind IN ('video', 'iso')),
    media_type      TEXT NOT NULL CHECK (media_type IN ('movie', 'tv', 'other')),
    tmdb_id         INTEGER CHECK (tmdb_id IS NULL OR tmdb_id > 0),
    imdb_id         TEXT,
    douban_id       INTEGER CHECK (douban_id IS NULL OR douban_id > 0),
    title_best      TEXT NOT NULL DEFAULT '',
    year            INTEGER,
    series_category TEXT NOT NULL DEFAULT '',
    season          INTEGER,
    episode         INTEGER,
    iso_role        TEXT NOT NULL DEFAULT '' CHECK (iso_role IN ('', 'movie', 'tv', 'pack', 'music', 'ots', 'bonus')),
    release_name    TEXT NOT NULL DEFAULT '',
    resolution      TEXT NOT NULL DEFAULT '',
    hdr             TEXT NOT NULL DEFAULT '',
    dv              INTEGER NOT NULL DEFAULT 0,
    is_3d           INTEGER NOT NULL DEFAULT 0,
    is_diy          INTEGER NOT NULL DEFAULT 0,
    release_group   TEXT NOT NULL DEFAULT '',
    n_confirm       INTEGER NOT NULL DEFAULT 1,
    updated_on      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fp_tmdb
    ON file_fingerprint(media_type, tmdb_id) WHERE tmdb_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_fp_size
    ON file_fingerprint(file_size) WHERE file_size > 0;
CREATE INDEX IF NOT EXISTS idx_fp_imdb
    ON file_fingerprint(imdb_id) WHERE imdb_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_fp_kind_role
    ON file_fingerprint(kind, iso_role);

CREATE TABLE IF NOT EXISTS file_name_index (
    file_size   INTEGER NOT NULL,
    name_lower  TEXT NOT NULL,
    sha1        TEXT NOT NULL,
    PRIMARY KEY (file_size, name_lower, sha1)
);
CREATE INDEX IF NOT EXISTS idx_file_name_index_lookup
    ON file_name_index(file_size, name_lower);
"""

# =====================================================================
# 3. 本机可写叠加层 DDL (ctmdb_local.sqlite, journal_mode=DELETE)
# =====================================================================
LOCAL_OVERLAY_DDL: str = """
PRAGMA encoding = 'UTF-8';

CREATE TABLE IF NOT EXISTS local_info (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS local_overrides (
    override_key       TEXT PRIMARY KEY,
    media_type         TEXT NOT NULL CHECK (media_type IN ('movie', 'tv')),
    tmdb_id            INTEGER CHECK (tmdb_id IS NULL OR tmdb_id > 0),
    imdb_id            TEXT,
    douban_id          INTEGER CHECK (douban_id IS NULL OR douban_id > 0),
    tvdb_id            INTEGER CHECK (tvdb_id IS NULL OR tvdb_id > 0),
    title_tmdb_zh      TEXT,
    title_douban_zh    TEXT,
    title_en           TEXT,
    title_original     TEXT,
    title_best_zh      TEXT NOT NULL DEFAULT '',
    title_source       TEXT NOT NULL DEFAULT 'original',
    year               INTEGER,
    series_category    TEXT NOT NULL DEFAULT '',
    overview_zh        TEXT,
    original_language  TEXT,
    countries_json     TEXT,
    genres_json        TEXT,
    languages_json     TEXT,
    aliases_json       TEXT,
    extra_json         TEXT,
    locked             INTEGER NOT NULL DEFAULT 1,
    updated_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_loc_ov_tmdb
    ON local_overrides(media_type, tmdb_id) WHERE tmdb_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_loc_ov_imdb
    ON local_overrides(media_type, imdb_id) WHERE imdb_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_loc_ov_douban
    ON local_overrides(douban_id) WHERE douban_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_loc_ov_tvdb
    ON local_overrides(tvdb_id) WHERE tvdb_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS local_aliases (
    alias_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    override_key TEXT NOT NULL,
    media_type   TEXT NOT NULL,
    year         INTEGER,
    alias        TEXT NOT NULL,
    norm_key     TEXT NOT NULL,
    alias_type   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_loc_aliases_norm ON local_aliases(norm_key, media_type, year);
CREATE INDEX IF NOT EXISTS idx_loc_aliases_key  ON local_aliases(override_key);

CREATE TABLE IF NOT EXISTS local_fingerprint (
    sha1            TEXT PRIMARY KEY CHECK (LENGTH(sha1) = 40),
    file_size       INTEGER NOT NULL DEFAULT 0,
    kind            TEXT NOT NULL DEFAULT 'video' CHECK (kind IN ('video', 'iso')),
    media_type      TEXT NOT NULL CHECK (media_type IN ('movie', 'tv', 'other')),
    tmdb_id         INTEGER CHECK (tmdb_id IS NULL OR tmdb_id > 0),
    imdb_id         TEXT,
    douban_id       INTEGER CHECK (douban_id IS NULL OR douban_id > 0),
    title_best      TEXT NOT NULL DEFAULT '',
    year            INTEGER,
    series_category TEXT NOT NULL DEFAULT '',
    season          INTEGER,
    episode         INTEGER,
    iso_role        TEXT NOT NULL DEFAULT '' CHECK (iso_role IN ('', 'movie', 'tv', 'pack', 'music', 'ots', 'bonus')),
    release_name    TEXT NOT NULL DEFAULT '',
    resolution      TEXT NOT NULL DEFAULT '',
    hdr             TEXT NOT NULL DEFAULT '',
    dv              INTEGER NOT NULL DEFAULT 0,
    is_3d           INTEGER NOT NULL DEFAULT 0,
    is_diy          INTEGER NOT NULL DEFAULT 0,
    release_group   TEXT NOT NULL DEFAULT '',
    n_confirm       INTEGER NOT NULL DEFAULT 1,
    deleted         INTEGER NOT NULL DEFAULT 0,
    origin          TEXT NOT NULL DEFAULT 'tidy',
    run_id          TEXT NOT NULL DEFAULT '',
    updated_on      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_loc_fp_tmdb
    ON local_fingerprint(media_type, tmdb_id) WHERE tmdb_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_loc_fp_size
    ON local_fingerprint(file_size) WHERE file_size > 0;
CREATE INDEX IF NOT EXISTS idx_loc_fp_run
    ON local_fingerprint(run_id) WHERE run_id != '';

CREATE TABLE IF NOT EXISTS local_file_names (
    file_size   INTEGER NOT NULL,
    name_lower  TEXT NOT NULL,
    sha1        TEXT NOT NULL,
    PRIMARY KEY (file_size, name_lower, sha1)
);
CREATE INDEX IF NOT EXISTS idx_loc_file_names_lookup
    ON local_file_names(file_size, name_lower);
CREATE INDEX IF NOT EXISTS idx_loc_file_names_sha1
    ON local_file_names(sha1);

CREATE TABLE IF NOT EXISTS local_release_aliases (
    norm_key     TEXT NOT NULL,
    media_type   TEXT NOT NULL CHECK (media_type IN ('movie', 'tv')),
    tmdb_id      INTEGER NOT NULL CHECK (tmdb_id > 0),
    sample_alias TEXT NOT NULL,
    origin       TEXT NOT NULL CHECK (origin IN ('file', 'dir')),
    n_confirm    INTEGER NOT NULL DEFAULT 1,
    trust        INTEGER NOT NULL DEFAULT 0,
    first_run_id TEXT NOT NULL DEFAULT '',
    last_run_id  TEXT NOT NULL DEFAULT '',
    updated_at   TEXT NOT NULL,
    PRIMARY KEY (norm_key, media_type, tmdb_id)
);
CREATE INDEX IF NOT EXISTS idx_loc_rel_aliases_lookup
    ON local_release_aliases(norm_key, media_type, trust);
CREATE INDEX IF NOT EXISTS idx_loc_rel_aliases_tmdb
    ON local_release_aliases(media_type, tmdb_id);

CREATE TABLE IF NOT EXISTS local_layout_overrides (
    override_id     TEXT PRIMARY KEY,
    scope           TEXT NOT NULL CHECK (scope IN ('work', 'sha1')),
    media_type      TEXT NOT NULL CHECK (media_type IN ('movie', 'tv')),
    tmdb_id         INTEGER NOT NULL CHECK (tmdb_id > 0),
    sha1            TEXT NOT NULL DEFAULT '',
    series_category TEXT NOT NULL DEFAULT '',
    quality_tag     TEXT NOT NULL DEFAULT '',
    title_override  TEXT NOT NULL DEFAULT '',
    year_override   INTEGER,
    reason          TEXT NOT NULL DEFAULT '',
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_loc_layout_work
    ON local_layout_overrides(media_type, tmdb_id);
CREATE INDEX IF NOT EXISTS idx_loc_layout_sha1
    ON local_layout_overrides(sha1) WHERE sha1 != '';

CREATE TABLE IF NOT EXISTS api_miss_cache (
    cache_key  TEXT PRIMARY KEY,
    reason     TEXT,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sink_journal (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id             TEXT NOT NULL,
    tbl                TEXT NOT NULL,
    pk_json            TEXT NOT NULL,
    op                 TEXT NOT NULL CHECK (op IN ('insert', 'update', 'incr')),
    prev_json          TEXT,
    delta              INTEGER NOT NULL DEFAULT 0,
    written_updated_at TEXT NOT NULL DEFAULT '',
    created_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sink_journal_run ON sink_journal(run_id);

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
);
CREATE INDEX IF NOT EXISTS idx_wb_journal_run ON writeback_journal(run_id);

CREATE TABLE IF NOT EXISTS outbox_applied (
    event_id    TEXT PRIMARY KEY,
    source_host TEXT NOT NULL DEFAULT '',
    source_file TEXT NOT NULL DEFAULT '',
    applied_at  TEXT NOT NULL
);
"""

LOCAL_OVERLAY_FTS_DDL: str = """
CREATE VIRTUAL TABLE IF NOT EXISTS local_aliases_fts USING fts5(
    alias,
    norm_key,
    override_key UNINDEXED,
    media_type UNINDEXED,
    year UNINDEXED,
    tokenize = 'trigram'
);
"""


# =====================================================================
# 4. 中性词表、质量字段与目录名推导
# =====================================================================

_LINK_NORM_EXACT = {
    "emby_gd": "curated",
    "emby_gd_tmdb": "curated_tmdb",
    "emby_gd_imdb": "curated_imdb",
    "emby_gd_douban": "curated_douban",
    "emby_gd_tvdb": "curated_tvdb",
    "emby_gd_only": "curated_only",
    "imdb_unique_mysql": "imdb_unique",
    "imdb_unique_full_dir": "imdb_unique",
    "imdb_unique_simple_fn": "imdb_unique",
    "imdb_arbitrated_mysql": "imdb_arbitrated",
    "imdb_arbitrated_full_dir": "imdb_arbitrated",
    "imdb_arbitrated_simple_fn": "imdb_arbitrated",
    "douban_mysql": "douban",
    "douban_full_dir": "douban",
    "douban_simple_fn": "douban",
    "douban_json_simple": "douban",
}


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def today_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def iso_to_date(raw: Optional[str]) -> str:
    s = str(raw or "").strip()
    if len(s) >= 10 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", s[:10]):
        return s[:10]
    return today_iso()


def normalize_link_method(raw: Optional[str]) -> str:
    """将 v1.x 中的私有来源标签归一到公开中性词表（彻底清除 emby_gd / mysql / full_dir 等字样）。"""
    s = str(raw or "").strip()
    if not s:
        return ""
    low = s.lower()
    if low in _LINK_NORM_EXACT:
        return _LINK_NORM_EXACT[low]
    out = low
    out = out.replace("emby_gd", "curated")
    out = out.replace("gd_emby", "curated")
    out = re.sub(r"(?:^|_)emby(?:_|$)", lambda m: "_" if (m.group(0).startswith("_") and m.group(0).endswith("_")) else "", out)
    for bad in ("_mysql", "mysql_", "mysql", "_full_dir", "full_dir_", "full_dir", "_simple_fn", "simple_fn_", "simple_fn", "_json_simple", "json_simple"):
        out = out.replace(bad, "")
    out = re.sub(r"(?:^|_)gd(?:_|$)", lambda m: "_" if (m.group(0).startswith("_") and m.group(0).endswith("_")) else "", out)
    out = re.sub(r"(?:^|_)115(?:_|$)", lambda m: "_" if (m.group(0).startswith("_") and m.group(0).endswith("_")) else "", out)
    out = re.sub(r"_+", "_", out).strip("_")
    return out or "curated"


def normalize_id_source(raw: Optional[str]) -> str:
    """将 media_id_map.source 归一到中性词表。"""
    normed = normalize_link_method(raw)
    return normed or "merged"


def douban_imdb_source_to_conf(imdb_source: Optional[str], raw_imdb_id: Optional[str]) -> float:
    """将 v1 raw_douban.imdb_source 映射为中性置信度 [0.0, 1.0]。"""
    if not raw_imdb_id:
        return 0.0
    s = str(imdb_source or "").strip().lower()
    if s in ("live_api", "bluray", "curated", "tmdb"):
        return 1.0
    if s in ("full_dir", "simple_fn", "json_simple"):
        return 0.9
    if s in ("mysql",):
        return 0.8
    return 0.7


def convert_master_evidence_mask(
    *,
    tmdb_id: Any = None,
    douban_id: Any = None,
    imdb_id: Any = None,
    old_sources_mask: int = 0,
    has_bluray: bool = False,
    has_curated: bool = False,
    include_live: bool = False,
) -> int:
    """生成中性的 evidence_mask（bit1=tmdb, bit2=douban, bit4=imdb, bit8=bluray, bit16=curated）。"""
    mask = 0
    if tmdb_id:
        mask |= EVIDENCE_TMDB
    if douban_id:
        mask |= EVIDENCE_DOUBAN
    if imdb_id:
        mask |= EVIDENCE_IMDB
    if has_bluray or (int(old_sources_mask or 0) & 8):
        mask |= EVIDENCE_BLURAY
    if has_curated or (int(old_sources_mask or 0) & 16):
        mask |= EVIDENCE_CURATED
    if include_live and (int(old_sources_mask or 0) & 32):
        mask |= EVIDENCE_LIVE
    return mask


def v1_mask_to_n_confirm(sources_mask: int) -> int:
    """将 v1 指纹 sources_mask 转为中性的独立确认次数 n_confirm（不再暴露来源盘位）。"""
    m = int(sources_mask or 0)
    # 统计公共归档独立确认次数（bit1/bit2），最少为 1
    cnt = (1 if (m & 1) else 0) + (1 if (m & 2) else 0)
    return max(1, cnt)


_RES_RE = re.compile(r"(?i)(?<![a-z0-9])(2160p|4k|uhd|1080p|1080i|720p|576p|576i|480p|480i)(?![a-z0-9])")
_DV_RE = re.compile(r"(?i)(?<![a-z0-9])(dv|dovi|dolby[ ._-]?vision)(?![a-z])")
_HDR10P_RE = re.compile(r"(?i)(?<![a-z0-9])hdr10(?:\+|plus)(?![a-z0-9])")
_HDR10_RE = re.compile(r"(?i)(?<![a-z0-9])hdr10(?![a-z0-9+])")
_HLG_RE = re.compile(r"(?i)(?<![a-z0-9])hlg(?![a-z0-9])")
_HDR_RE = re.compile(r"(?i)(?<![a-z0-9])hdr(?![a-z0-9])")
_IS_3D_RE = re.compile(r"(?i)(?<![a-z0-9])3d(?![a-z0-9])")
_IS_DIY_RE = re.compile(r"(?i)(?<![a-z0-9])diy(?![a-z0-9])")
_REL_GROUP_RE = re.compile(r"-([A-Za-z0-9]{2,24})(?:\.[A-Za-z0-9]{2,5})?$")
_BAD_REL_GROUPS = frozenset({
    "1080p", "2160p", "720p", "480p", "x264", "x265", "h264", "h265", "hevc",
    "avc", "aac", "ac3", "dts", "flac", "ddp", "hdr", "hdr10", "dv", "dovi",
    "remux", "bluray", "web", "dl", "rip", "10bit", "8bit", "atmos", "truehd",
})
_DISC_PART_GROUP_RE = re.compile(r"^(?:part|disc|disk|cd)\d+$", re.I)
_WIN_BAD_RE = re.compile(r'[\\/:*?"<>|]')


def extract_quality_fields(filename: str = "", quality_dir: str = "") -> dict[str, Any]:
    """从文件名与可选旧版 quality_dir 提取结构化画质属性（零路径）。"""
    fn = str(filename or "").strip()
    qd = str(quality_dir or "").strip().lower()

    resolution = ""
    if qd.startswith("2160p"):
        resolution = "2160p"
    else:
        m_res = _RES_RE.search(fn)
        if m_res:
            tok = m_res.group(1).lower()
            resolution = "2160p" if tok in ("4k", "uhd", "2160p") else tok
        elif qd == "1080p":
            resolution = "1080p"

    dv = 1 if (qd == "2160p.dv" or bool(_DV_RE.search(fn))) else 0

    hdr = ""
    if _HDR10P_RE.search(fn):
        hdr = "HDR10+"
    elif _HDR10_RE.search(fn):
        hdr = "HDR10"
    elif _HLG_RE.search(fn):
        hdr = "HLG"
    elif _HDR_RE.search(fn) or qd == "2160p.hdr":
        hdr = "HDR"

    is_3d = 1 if _IS_3D_RE.search(fn) else 0
    is_diy = 1 if _IS_DIY_RE.search(fn) else 0

    rel_group = ""
    stem = os.path.splitext(fn)[0]
    mg = _REL_GROUP_RE.search(stem)
    if mg:
        cand = mg.group(1)
        if cand.lower() not in _BAD_REL_GROUPS and not _DISC_PART_GROUP_RE.match(cand) and not cand.isdigit():
            rel_group = cand

    return {
        "resolution": resolution,
        "hdr": hdr,
        "dv": dv,
        "is_3d": is_3d,
        "is_diy": is_diy,
        "release_group": rel_group,
    }


def derive_quality_dir(
    resolution: str = "",
    hdr: str = "",
    dv: int = 0,
    fallback_name: str = "",
) -> str:
    """由结构化画质字段或发布名实时推导剧集画质子目录名（1080p / 2160p / 2160p.hdr / 2160p.dv）。"""
    res = str(resolution or "").strip().lower()
    h = str(hdr or "").strip().lower()
    has_dv = bool(int(dv or 0))
    if res in ("2160p", "4k", "uhd"):
        if has_dv or "dv" in h or "dovi" in h:
            return Q_2160_DV
        if h and ("hdr" in h or "hlg" in h):
            return Q_2160_HDR
        if fallback_name:
            fn_low = fallback_name.lower()
            if _DV_RE.search(fn_low):
                return Q_2160_DV
            if _HDR_RE.search(fn_low) or _HLG_RE.search(fn_low) or _HDR10_RE.search(fn_low):
                return Q_2160_HDR
        return Q_2160_SDR
    if res in ("1080p", "1080i", "720p", "576p", "576i", "480p", "480i"):
        return Q_1080
    if fallback_name:
        fn_low = fallback_name.lower()
        if re.search(r"(?<![a-z0-9])(2160p|4k|uhd)(?![a-z0-9])", fn_low):
            if _DV_RE.search(fn_low):
                return Q_2160_DV
            if _HDR_RE.search(fn_low) or _HLG_RE.search(fn_low) or _HDR10_RE.search(fn_low):
                return Q_2160_HDR
            return Q_2160_SDR
        return Q_1080
    return ""


def sanitize_single_segment(name: str) -> str:
    """清洗单个名称片段，保证不含任何路径分隔符与 Windows 非法字符。"""
    s = _WIN_BAD_RE.sub(" ", str(name or ""))
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s


# =====================================================================
# 5. Schema 识别、三文件布局解析与内容哈希
# =====================================================================

@dataclass(frozen=True, slots=True)
class MetaDbLayout:
    """统一的离线元数据库物理布局（同时覆盖 v2 目录/三文件 与 v1 遗留只读单文件）。"""

    schema_family: str          # "v2" | "v1" | "none"
    root_dir: str = ""          # v2 根目录（如 /mnt/ctmdb 或 <data_dir>/tidy/metadb）
    meta_path: str = ""         # 公共元数据包（ctmdb.sqlite）或 v1 单文件
    fp_path: str = ""           # 可选公共指纹包（ctmdb_fp.sqlite）
    local_path: str = ""        # 本机可写叠加层（ctmdb_local.sqlite）
    outbox_dir: str = ""        # 可选 PC SMB 只读时的投递目录（outbox/）
    local_readonly: bool = False


def path_to_sqlite_uri(path: Path | str) -> str:
    """将本地路径或 Windows 映射网盘/UNC 路径安全转换为 SQLite 合法 file: URI（避免 resolve 将 X: 展成非法 URI authority）。"""
    p_str = os.path.abspath(str(path))
    if os.name == "nt":
        norm_p = p_str.replace("\\", "/")
        if norm_p.startswith("//"):
            return "file://" + urllib.parse.quote(norm_p, safe="/:")
        return "file:///" + urllib.parse.quote(norm_p, safe="/:")
    return "file:" + urllib.parse.quote(p_str, safe="/")


def open_sqlite_ro_safe(path: Path | str) -> tuple[sqlite3.Connection, bool]:
    """只读安全打开 SQLite（自动防御 trusted_schema=OFF 并在只读目录回退 immutable=1）。"""
    p = Path(os.path.abspath(str(path)))
    base_uri = path_to_sqlite_uri(p)
    parent_w = os.access(str(p.parent), os.W_OK)
    file_w = os.access(str(p), os.W_OK)
    immut = (not parent_w) or (not file_w)
    suffix = "?mode=ro&immutable=1" if immut else "?mode=ro"
    try:
        conn = sqlite3.connect(base_uri + suffix, uri=True, timeout=15)
        conn.execute("PRAGMA trusted_schema=OFF;")
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return conn, immut
    except sqlite3.OperationalError:
        if not immut:
            conn = sqlite3.connect(base_uri + "?mode=ro&immutable=1", uri=True, timeout=15)
            conn.execute("PRAGMA trusted_schema=OFF;")
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            return conn, True
        raise


def detect_db_schema_version(path_or_conn: Path | str | sqlite3.Connection) -> str:
    """
    识别单个 SQLite 文件的 Schema 类型：
      - "v2_meta"  : 公开元数据包 (ctmdb.sqlite)
      - "v2_fp"    : 公开指纹包 (ctmdb_fp.sqlite)
      - "v2_local" : 本机叠加层 (ctmdb_local.sqlite)
      - "v1"       : 旧版 v1.x 单文件库 (emby_meta.sqlite)
      - "unknown"  : 非预期结构或不可读
    """
    own_conn = False
    if isinstance(path_or_conn, sqlite3.Connection):
        conn = path_or_conn
    else:
        p = Path(path_or_conn)
        if not p.is_file() or p.stat().st_size < 4096:
            return "unknown"
        try:
            with open(p, "rb") as fp:
                if fp.read(16) != SQLITE_MAGIC:
                    return "unknown"
        except OSError:
            return "unknown"
        try:
            conn, _ = open_sqlite_ro_safe(p)
            own_conn = True
        except sqlite3.Error:
            return "unknown"

    try:
        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "dataset_info" in tables:
            info = {
                str(r[0]): str(r[1])
                for r in conn.execute("SELECT key, value FROM dataset_info").fetchall()
            }
            role = info.get("dataset_role", "").strip().lower()
            if role == ROLE_PUBLIC_META:
                return "v2_meta"
            if role == ROLE_PUBLIC_FP:
                return "v2_fp"
        if "local_info" in tables or ("local_overrides" in tables and "local_fingerprint" in tables):
            return "v2_local"
        if "file_fingerprint" in tables and "media_master" not in tables:
            return "v2_fp"
        if "media_master" in tables:
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(media_master)").fetchall()}
            if "evidence_mask" in cols and "emby_folder_name" not in cols:
                return "v2_meta"
            return "v1"
        return "unknown"
    except sqlite3.Error:
        return "unknown"
    finally:
        if own_conn:
            try:
                conn.close()
            except Exception:
                pass


def resolve_metadb_layout(
    db_path: str = "",
    *,
    fp_db_path: str = "",
    local_db_path: str = "",
    outbox_dir: str = "",
    local_readonly: bool = False,
) -> MetaDbLayout:
    """
    统一解析离线元数据库布局：
      - db_path 指向目录（如 /mnt/ctmdb 或 X:\\ctmdb）：自动装配目录下 ctmdb.sqlite + ctmdb_fp.sqlite + ctmdb_local.sqlite (+ outbox/)
      - db_path 指向 v2 文件（ctmdb.sqlite / ctmdb_fp.sqlite / ctmdb_local.sqlite）：自动补齐同目录其余 v2 文件
      - db_path 指向旧版 v1.x 文件（emby_meta.sqlite）：返回 schema_family="v1"（只读兼容一个周期）
      - db_path 为空但提供了 local_db_path 或 fp_db_path：返回 schema_family="v2"（允许无公共库纯本机层运行）
    """
    raw = str(db_path or "").strip()
    fp_in = str(fp_db_path or "").strip()
    loc_in = str(local_db_path or "").strip()
    ob_in = str(outbox_dir or "").strip()

    def _pick_existing_file(cand: str, fallback: Optional[Path]) -> str:
        if cand and os.path.isfile(cand):
            return os.path.abspath(cand)
        if fallback is not None and fallback.is_file():
            return os.path.abspath(str(fallback))
        return ""

    def _pick_outbox(cand: str, base_dir: Optional[Path]) -> str:
        if cand:
            return os.path.abspath(cand)
        if base_dir is not None and (base_dir / DEFAULT_OUTBOX_DIRNAME).is_dir():
            return os.path.abspath(str(base_dir / DEFAULT_OUTBOX_DIRNAME))
        return ""

    if raw and os.path.isdir(raw):
        root = Path(os.path.abspath(raw))
        meta_p = _pick_existing_file("", root / DEFAULT_META_FILENAME)
        fp_p = _pick_existing_file(fp_in, root / DEFAULT_FP_FILENAME)
        loc_p = os.path.abspath(loc_in) if loc_in else str(root / DEFAULT_LOCAL_FILENAME)
        ob_p = _pick_outbox(ob_in, root)
        return MetaDbLayout(
            schema_family="v2",
            root_dir=str(root),
            meta_path=meta_p,
            fp_path=fp_p,
            local_path=loc_p,
            outbox_dir=ob_p,
            local_readonly=bool(local_readonly),
        )

    if raw and os.path.isfile(raw):
        p = Path(os.path.abspath(raw))
        parent = p.parent
        kind = detect_db_schema_version(p)
        if kind == "v1":
            return MetaDbLayout(
                schema_family="v1",
                root_dir=str(parent),
                meta_path=str(p),
                fp_path="",
                local_path="",
                outbox_dir="",
                local_readonly=True,
            )
        if kind == "v2_meta":
            fp_p = _pick_existing_file(fp_in, parent / DEFAULT_FP_FILENAME)
            loc_p = os.path.abspath(loc_in) if loc_in else str(parent / DEFAULT_LOCAL_FILENAME)
            ob_p = _pick_outbox(ob_in, parent)
            return MetaDbLayout(
                schema_family="v2",
                root_dir=str(parent),
                meta_path=str(p),
                fp_path=fp_p,
                local_path=loc_p,
                outbox_dir=ob_p,
                local_readonly=bool(local_readonly),
            )
        if kind == "v2_local":
            meta_p = _pick_existing_file("", parent / DEFAULT_META_FILENAME)
            fp_p = _pick_existing_file(fp_in, parent / DEFAULT_FP_FILENAME)
            ob_p = _pick_outbox(ob_in, parent)
            return MetaDbLayout(
                schema_family="v2",
                root_dir=str(parent),
                meta_path=meta_p,
                fp_path=fp_p,
                local_path=str(p),
                outbox_dir=ob_p,
                local_readonly=bool(local_readonly),
            )
        if kind == "v2_fp":
            meta_p = _pick_existing_file("", parent / DEFAULT_META_FILENAME)
            loc_p = os.path.abspath(loc_in) if loc_in else str(parent / DEFAULT_LOCAL_FILENAME)
            ob_p = _pick_outbox(ob_in, parent)
            return MetaDbLayout(
                schema_family="v2",
                root_dir=str(parent),
                meta_path=meta_p,
                fp_path=str(p),
                local_path=loc_p,
                outbox_dir=ob_p,
                local_readonly=bool(local_readonly),
            )
        # 文件存在但无法识别，默认按 v1 走只读安全报错路径
        return MetaDbLayout(
            schema_family="none",
            root_dir=str(parent),
            meta_path=str(p),
            local_readonly=True,
        )

    if loc_in or (fp_in and os.path.isfile(fp_in)):
        base_d = Path(os.path.abspath(loc_in)).parent if loc_in else Path(os.path.abspath(fp_in)).parent
        return MetaDbLayout(
            schema_family="v2",
            root_dir=str(base_d),
            meta_path="",
            fp_path=os.path.abspath(fp_in) if (fp_in and os.path.isfile(fp_in)) else "",
            local_path=os.path.abspath(loc_in) if loc_in else str(base_d / DEFAULT_LOCAL_FILENAME),
            outbox_dir=_pick_outbox(ob_in, base_d),
            local_readonly=bool(local_readonly),
        )

    return MetaDbLayout(schema_family="none")


def compute_public_content_hash(conn: sqlite3.Connection, role: str) -> str:
    """
    计算公开包内容的确定性 SHA-256 摘要（覆盖各公开表的表名、行数与主键边界，
    导入校验可在毫秒级复核 dataset_info.content_sha256，无需全表扫 2GB）。
    """
    if role == ROLE_PUBLIC_META:
        specs = (
            ("media_master", "media_uid"),
            ("media_id_map", "id_type || ':' || id_value || ':' || media_type || ':' || media_uid"),
            ("media_aliases", "alias_id"),
            ("media_release_aliases", "norm_key || ':' || media_type || ':' || tmdb_id"),
            ("raw_tmdb_movie", "tmdb_id"),
            ("raw_tmdb_tv", "tmdb_id"),
            ("raw_douban", "douban_id"),
            ("raw_bluray_bridge", "id"),
        )
    elif role == ROLE_PUBLIC_FP:
        specs = (
            ("file_fingerprint", "sha1"),
            ("file_name_index", "file_size || ':' || name_lower || ':' || sha1"),
        )
    else:
        return ""

    existing = {
        str(r[0])
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    h = hashlib.sha256()
    h.update(f"schema={SCHEMA_VERSION_V2}|role={role}\n".encode("utf-8"))
    for tbl, key_expr in specs:
        if tbl not in existing:
            h.update(f"{tbl}=MISSING\n".encode("utf-8"))
            continue
        row = conn.execute(
            f"SELECT COUNT(*), MIN({key_expr}), MAX({key_expr}) FROM {tbl}"
        ).fetchone()
        cnt = int(row[0] or 0) if row else 0
        mn = "" if (not row or row[1] is None) else str(row[1])
        mx = "" if (not row or row[2] is None) else str(row[2])
        h.update(f"{tbl}={cnt}|{mn}|{mx}\n".encode("utf-8"))
    return h.hexdigest()


# =====================================================================
# 6. 公开库防泄漏审计闸门 (audit_public_db)
# =====================================================================

_FORBIDDEN_IDENT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ident_path", re.compile(r"(?i)(?:^|_)path(?:$|_)")),
    ("ident_dir", re.compile(r"(?i)(?:^|_)dir(?:$|_)")),
    ("ident_folder", re.compile(r"(?i)(?:^|_)folder(?:$|_)")),
    ("ident_emby", re.compile(r"(?i)(?:^|_)emby(?:$|_)")),
    ("ident_gd", re.compile(r"(?i)(?:^|_)gd(?:$|_)")),
    ("ident_115", re.compile(r"115")),
    ("ident_sources_mask", re.compile(r"(?i)^(?:sources_mask|source_mask|best_source|imdb_source|sub_category)$")),
)

_FORBIDDEN_TABLES = frozenset({
    "raw_emby_gd",
    "media_file_sha1",
    "iso_file_sha1",
    "media_file_names",
    "media_release_aliases_live",
    "live_api_overrides",
    "sink_journal",
    "writeback_journal",
    "api_miss_cache",
    "meta_build_info",
    "local_info",
    "local_overrides",
    "local_fingerprint",
    "local_file_names",
    "local_release_aliases",
    "local_layout_overrides",
    "outbox_applied",
})

# 文本值防泄漏规则：排除 http(s):// 等 URI，不误伤发布名中的普通 " / "
_TEXT_LEAK_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("abs_unix_path", re.compile(r"(?i)(?:^|[\s\"'(\[,])/(?:mnt|media|volume\d+|opt|root|home|srv|var)/")),
    ("abs_win_backslash", re.compile(r'(?<![A-Za-z0-9])[A-Za-z]:\\(?![nr"t/u\\])')),
    ("abs_win_slash", re.compile(r"(?<![A-Za-z0-9:/])[A-Za-z]:/(?!/)")),
    ("cloud_pickcode", re.compile(r"(?i)\bpickcode\b")),
    ("cloud_cid_json", re.compile(r'(?i)"cid"\s*:')),
    ("cloud_115_domain", re.compile(r"(?i)(?:^|[^a-z0-9])115\.com(?:/|\b)")),
    ("cloud_gdrive", re.compile(r"(?i)drive\.google\.com|www\.googleapis\.com/drive")),
    ("private_dir_prefix", re.compile(r"#0\d_")),
    ("private_vocab", re.compile(r"(?i)\b(?:emby_gd|full_dir|simple_fn|json_simple)\b")),
)

# 仅对 provenance / 元信息标识符严格拦截的词表（避免误伤电影片名/简介，也避免把计数/哈希里的数字 115 误判为网盘标识）
_PROVENANCE_KEY_RE = re.compile(r"(?i)(?:emby_gd|mysql|full_dir|simple_fn|json_simple|gdrive|115|\bgd\b)")
_PROVENANCE_VAL_RE = re.compile(r"(?i)(?:emby_gd|mysql|full_dir|simple_fn|json_simple|gdrive|115\.com|pan115|\bp115\b|\bgd\b)")

_UNIX_PATH_MARKERS = ("/mnt/", "/media/", "/volume", "/opt/", "/root/", "/home/", "/srv/", "/var/")
_PRIV_VOCAB_MARKERS = ("emby_gd", "full_dir", "simple_fn", "json_simple")


def _scan_text_for_leaks(val: str, *, strict_mode: str = "") -> Optional[str]:
    if not val:
        return None
    low = val.lower()
    if "/" in val:
        if any(m in low for m in _UNIX_PATH_MARKERS):
            if _TEXT_LEAK_RULES[0][1].search(val):
                return "abs_unix_path"
        if ":/" in val and ":/" in val.replace("://", ""):
            if _TEXT_LEAK_RULES[2][1].search(val):
                return "abs_win_slash"
    if ":\\" in val:
        if _TEXT_LEAK_RULES[1][1].search(val):
            return "abs_win_backslash"
    if "pickcode" in low and _TEXT_LEAK_RULES[3][1].search(val):
        return "cloud_pickcode"
    if '"cid"' in low and _TEXT_LEAK_RULES[4][1].search(val):
        return "cloud_cid_json"
    if "115.com" in low and _TEXT_LEAK_RULES[5][1].search(val):
        return "cloud_115_domain"
    if "google" in low and _TEXT_LEAK_RULES[6][1].search(val):
        return "cloud_gdrive"
    if "#0" in val and _TEXT_LEAK_RULES[7][1].search(val):
        return "private_dir_prefix"
    if "_" in val and any(m in low for m in _PRIV_VOCAB_MARKERS):
        if _TEXT_LEAK_RULES[8][1].search(val):
            return "private_vocab"
    if strict_mode == "key" and _PROVENANCE_KEY_RE.search(val):
        return "provenance_leak"
    if strict_mode == "val" and _PROVENANCE_VAL_RE.search(val):
        return "provenance_leak"
    return None


def audit_public_db(
    db_path: Path | str,
    *,
    full_text_scan: bool = True,
    scan_json_blobs: bool = True,
    json_blob_sample_limit: int = 0,
    run_integrity_check: bool = True,
    verify_content_hash: bool = True,
    max_violations: int = 50,
) -> dict[str, Any]:
    """
    公开库防泄漏审计闸门（可用于发布前全量扫描，也可用于导入时快速门禁）。
    返回:
      {
        "ok": bool,
        "role": "public_meta" | "public_fp" | "unknown",
        "schema_version": str,
        "integrity_ok": bool,
        "content_hash_ok": bool,
        "tables": [...],
        "scanned_rows": int,
        "scanned_blobs": int,
        "violations": [{"rule", "table", "column", "sample"}, ...],
      }
    """
    p = Path(db_path)
    violations: list[dict[str, str]] = []

    def _add_v(rule: str, table: str, column: str, sample: str) -> None:
        if len(violations) < max_violations:
            clean_s = str(sample or "").replace("\n", " ").replace("\r", " ")[:180]
            violations.append({
                "rule": rule,
                "table": table,
                "column": column,
                "sample": clean_s,
            })

    if not p.is_file() or p.stat().st_size < 4096:
        _add_v("invalid_file", "", "", f"missing or too small: {p}")
        return {
            "ok": False,
            "role": "unknown",
            "schema_version": "",
            "integrity_ok": False,
            "content_hash_ok": False,
            "tables": [],
            "scanned_rows": 0,
            "scanned_blobs": 0,
            "violations": violations,
        }

    with open(p, "rb") as fp:
        if fp.read(16) != SQLITE_MAGIC:
            _add_v("invalid_magic", "", "", "not sqlite3")
            return {
                "ok": False,
                "role": "unknown",
                "schema_version": "",
                "integrity_ok": False,
                "content_hash_ok": False,
                "tables": [],
                "scanned_rows": 0,
                "scanned_blobs": 0,
                "violations": violations,
            }

    conn, _ = open_sqlite_ro_safe(p)
    scanned_rows = 0
    scanned_blobs = 0
    integrity_ok = True
    content_hash_ok = True
    role = "unknown"
    schema_ver = ""
    tables_sorted: list[str] = []

    with contextlib.closing(conn):
        if run_integrity_check:
            ic_rows = conn.execute("PRAGMA integrity_check(10);").fetchall()
            ic_vals = [str(r[0]) for r in ic_rows]
            if not ic_vals or ic_vals[0].lower() != "ok":
                integrity_ok = False
                _add_v("integrity_check", "", "", "; ".join(ic_vals[:3]))

        objs = conn.execute("SELECT type, name, sql FROM sqlite_master").fetchall()
        for otype, oname, _osql in objs:
            ot = str(otype or "")
            on = str(oname or "")
            if ot in ("trigger", "view"):
                _add_v(f"forbidden_{ot}", on, "", f"{ot}:{on}")

        user_tables = [
            str(r[1])
            for r in objs
            if r[0] == "table"
            and not str(r[1]).startswith("sqlite_")
            and not str(r[1]).startswith("media_aliases_fts_")
        ]
        tables_sorted = sorted(user_tables)
        tset = set(tables_sorted)

        # 检查必需表与角色识别
        if "dataset_info" not in tset:
            _add_v("missing_dataset_info", "dataset_info", "", "dataset_info table missing")
        else:
            dinfo = {
                str(r[0]): str(r[1])
                for r in conn.execute("SELECT key, value FROM dataset_info").fetchall()
            }
            role = dinfo.get("dataset_role", "").strip().lower() or "unknown"
            schema_ver = dinfo.get("schema_version", "").strip()
            if not schema_ver.startswith("2."):
                _add_v("invalid_schema_version", "dataset_info", "schema_version", schema_ver)
            if role not in (ROLE_PUBLIC_META, ROLE_PUBLIC_FP):
                _add_v("invalid_dataset_role", "dataset_info", "dataset_role", role)
            else:
                req = PUBLIC_META_REQUIRED_TABLES if role == ROLE_PUBLIC_META else PUBLIC_FP_REQUIRED_TABLES
                for rt in req:
                    if rt not in tset:
                        _add_v("missing_required_table", rt, "", f"missing {rt}")
                if verify_content_hash:
                    stored_h = dinfo.get("content_sha256", "").strip().lower()
                    actual_h = compute_public_content_hash(conn, role)
                    if not stored_h or stored_h != actual_h:
                        content_hash_ok = False
                        _add_v("content_hash_mismatch", "dataset_info", "content_sha256", f"stored={stored_h[:16]} actual={actual_h[:16]}")
            for k, v in dinfo.items():
                lk = _scan_text_for_leaks(k, strict_mode="key")
                if lk:
                    _add_v(lk, "dataset_info", "key", f"{k}={v}")
                lv = _scan_text_for_leaks(v, strict_mode="val")
                if lv:
                    _add_v(lv, "dataset_info", "value", f"{k}={v}")

        # 检查禁用表名与列名
        for tbl in tables_sorted:
            if tbl in _FORBIDDEN_TABLES:
                _add_v("forbidden_table", tbl, "", tbl)
            for rname, rx in _FORBIDDEN_IDENT_PATTERNS:
                if rx.search(tbl):
                    _add_v(rname, tbl, "", tbl)
            if tbl == "media_aliases_fts":
                continue
            cols_info = conn.execute(f'PRAGMA table_info("{tbl}")').fetchall()
            for ci in cols_info:
                cname = str(ci[1])
                for rname, rx in _FORBIDDEN_IDENT_PATTERNS:
                    if rx.search(cname):
                        _add_v(rname, tbl, cname, f"{tbl}.{cname}")

        # 指纹包额外检查：禁止出现空文件通用 SHA-1 或 0 字节脏指纹
        if role == ROLE_PUBLIC_FP and "file_fingerprint" in tset:
            for bad_r in conn.execute(
                "SELECT sha1, file_size, release_name FROM file_fingerprint "
                "WHERE sha1=? OR file_size IS NULL OR file_size <= 0 LIMIT 5",
                (EMPTY_FILE_SHA1,),
            ).fetchall():
                _add_v("empty_file_fingerprint", "file_fingerprint", "sha1", f"{bad_r[0]} size={bad_r[1]} {bad_r[2]}")

        # 扫描 TEXT 列与压缩 JSON BLOB
        provenance_cols = {
            ("media_master", "link_method"),
            ("media_id_map", "source"),
            ("dataset_info", "key"),
            ("dataset_info", "value"),
        }

        if full_text_scan and len(violations) < max_violations:
            for tbl in tables_sorted:
                if tbl in ("media_aliases_fts", "dataset_info"):
                    continue
                if len(violations) >= max_violations:
                    break
                cols_info = conn.execute(f'PRAGMA table_info("{tbl}")').fetchall()
                text_cols: list[str] = []
                blob_cols: list[str] = []
                for ci in cols_info:
                    cname = str(ci[1])
                    ctype = str(ci[2] or "").upper()
                    if "BLOB" in ctype or cname.endswith("_zlib"):
                        blob_cols.append(cname)
                    elif "INT" not in ctype and "REAL" not in ctype:
                        text_cols.append(cname)

                if text_cols:
                    sel = ", ".join(f'"{c}"' for c in text_cols)
                    strict_flags = [((tbl, c) in provenance_cols) for c in text_cols]
                    cur = conn.execute(f'SELECT {sel} FROM "{tbl}"')
                    while len(violations) < max_violations:
                        batch = cur.fetchmany(5000)
                        if not batch:
                            break
                        for row in batch:
                            scanned_rows += 1
                            for idx_c, val in enumerate(row):
                                if not isinstance(val, str) or not val:
                                    continue
                                hit = _scan_text_for_leaks(val, strict_mode=("key" if strict_flags[idx_c] else ""))
                                if hit:
                                    _add_v(hit, tbl, text_cols[idx_c], val)
                                    if len(violations) >= max_violations:
                                        break

                if scan_json_blobs and blob_cols and len(violations) < max_violations:
                    for bcol in blob_cols:
                        sql_b = f'SELECT "{bcol}" FROM "{tbl}" WHERE "{bcol}" IS NOT NULL'
                        if json_blob_sample_limit > 0:
                            sql_b += f" LIMIT {int(json_blob_sample_limit)}"
                        cur = conn.execute(sql_b)
                        while len(violations) < max_violations:
                            batch = cur.fetchmany(1000)
                            if not batch:
                                break
                            for (blob,) in batch:
                                if not isinstance(blob, (bytes, bytearray)) or not blob:
                                    continue
                                scanned_blobs += 1
                                try:
                                    txt = zlib.decompress(blob).decode("utf-8", errors="replace")
                                except Exception:
                                    continue
                                hit = _scan_text_for_leaks(txt, strict_mode="")
                                if hit:
                                    _add_v(hit, tbl, bcol, txt)
                                    if len(violations) >= max_violations:
                                        break

    return {
        "ok": (len(violations) == 0) and integrity_ok and content_hash_ok,
        "role": role,
        "schema_version": schema_ver,
        "integrity_ok": integrity_ok,
        "content_hash_ok": content_hash_ok,
        "tables": tables_sorted,
        "scanned_rows": scanned_rows,
        "scanned_blobs": scanned_blobs,
        "violations": violations,
    }
