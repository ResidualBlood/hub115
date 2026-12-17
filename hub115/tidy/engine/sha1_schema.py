# -*- coding: utf-8 -*-
"""
视频 SHA-1 指纹表、双文件名侧表、发布别名表与实时沉淀审计表的共享 Schema 与 UPSERT 口径。

由 sync_sha1_index.py 与 core/meta_store.py 共用，确保：
  - sources_mask 位语义统一：bit 1 = GD, bit 2 = 115, bit 4 = TIDY(整理实时沉淀)
  - GD 与 115 同 SHA-1 合并时，始终以 GD 的 std_filename / folder_name 为准
  - media_release_aliases_live 与 sink_journal 在全量同步和 --rebuild-master 中永不被清空
"""

from __future__ import annotations

SRC_MASK_GD = 1
SRC_MASK_115 = 2
SRC_MASK_TIDY = 4

DDL_MEDIA_FILE_SHA1 = """
CREATE TABLE IF NOT EXISTS media_file_sha1 (
    sha1            TEXT PRIMARY KEY CHECK (LENGTH(sha1) = 40),
    media_type      TEXT NOT NULL CHECK (media_type IN ('movie', 'tv')),
    tmdb_id         INTEGER NOT NULL CHECK (tmdb_id > 0),
    title_best      TEXT NOT NULL,
    year            INTEGER,
    folder_name     TEXT NOT NULL,
    series_category TEXT NOT NULL DEFAULT '',
    season_num      INTEGER,
    ep_num          INTEGER,
    quality_dir     TEXT NOT NULL DEFAULT '',
    std_filename    TEXT NOT NULL,
    file_size       INTEGER NOT NULL DEFAULT 0,
    sources_mask    INTEGER NOT NULL DEFAULT 0,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_file_sha1_tmdb ON media_file_sha1(media_type, tmdb_id);
CREATE INDEX IF NOT EXISTS idx_file_sha1_size ON media_file_sha1(file_size) WHERE file_size > 0;

CREATE TABLE IF NOT EXISTS media_file_names (
    file_size   INTEGER NOT NULL,
    name_lower  TEXT NOT NULL,
    sha1        TEXT NOT NULL,
    PRIMARY KEY (file_size, name_lower, sha1)
);
CREATE INDEX IF NOT EXISTS idx_file_names_lookup ON media_file_names(file_size, name_lower);

CREATE TABLE IF NOT EXISTS media_release_aliases (
    norm_key     TEXT NOT NULL,
    media_type   TEXT NOT NULL CHECK (media_type IN ('movie', 'tv')),
    tmdb_id      INTEGER NOT NULL CHECK (tmdb_id > 0),
    sample_alias TEXT NOT NULL,
    n_files      INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (norm_key, media_type, tmdb_id)
);
CREATE INDEX IF NOT EXISTS idx_rel_aliases_lookup ON media_release_aliases(norm_key, media_type);
CREATE INDEX IF NOT EXISTS idx_rel_aliases_tmdb ON media_release_aliases(media_type, tmdb_id);
"""

DDL_SINK_TABLES = """
CREATE TABLE IF NOT EXISTS media_release_aliases_live (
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
CREATE INDEX IF NOT EXISTS idx_rel_aliases_live_lookup
    ON media_release_aliases_live(norm_key, media_type, trust);
CREATE INDEX IF NOT EXISTS idx_rel_aliases_live_tmdb
    ON media_release_aliases_live(media_type, tmdb_id);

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
"""

DDL_ALL_SHA1_AND_SINK = DDL_MEDIA_FILE_SHA1 + "\n" + DDL_SINK_TABLES

SQL_UPSERT_MEDIA_FILE_SHA1 = """
INSERT INTO media_file_sha1 (
    sha1, media_type, tmdb_id, title_best, year,
    folder_name, series_category, season_num, ep_num,
    quality_dir, std_filename, file_size, sources_mask, updated_at
) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
ON CONFLICT(sha1) DO UPDATE SET
    media_type      = CASE WHEN (media_file_sha1.sources_mask & 1) = 1 AND (excluded.sources_mask & 1) = 0 THEN media_file_sha1.media_type ELSE excluded.media_type END,
    tmdb_id         = CASE WHEN (media_file_sha1.sources_mask & 1) = 1 AND (excluded.sources_mask & 1) = 0 THEN media_file_sha1.tmdb_id ELSE excluded.tmdb_id END,
    title_best      = CASE WHEN (media_file_sha1.sources_mask & 1) = 1 AND (excluded.sources_mask & 1) = 0 THEN media_file_sha1.title_best ELSE excluded.title_best END,
    year            = CASE WHEN (media_file_sha1.sources_mask & 1) = 1 AND (excluded.sources_mask & 1) = 0 THEN COALESCE(media_file_sha1.year, excluded.year) ELSE COALESCE(excluded.year, media_file_sha1.year) END,
    folder_name     = CASE WHEN (media_file_sha1.sources_mask & 1) = 1 AND (excluded.sources_mask & 1) = 0 THEN media_file_sha1.folder_name ELSE excluded.folder_name END,
    series_category = CASE
        WHEN (media_file_sha1.sources_mask & 1) = 1 AND (excluded.sources_mask & 1) = 0 THEN
            CASE WHEN media_file_sha1.series_category NOT IN ('', 'OTS') THEN media_file_sha1.series_category
                 WHEN excluded.series_category != '' THEN excluded.series_category
                 ELSE media_file_sha1.series_category END
        WHEN excluded.series_category NOT IN ('', 'OTS') THEN excluded.series_category
        WHEN media_file_sha1.series_category != '' THEN media_file_sha1.series_category
        ELSE excluded.series_category
    END,
    season_num      = CASE WHEN (media_file_sha1.sources_mask & 1) = 1 AND (excluded.sources_mask & 1) = 0 THEN COALESCE(media_file_sha1.season_num, excluded.season_num) ELSE COALESCE(excluded.season_num, media_file_sha1.season_num) END,
    ep_num          = CASE WHEN (media_file_sha1.sources_mask & 1) = 1 AND (excluded.sources_mask & 1) = 0 THEN COALESCE(media_file_sha1.ep_num, excluded.ep_num) ELSE COALESCE(excluded.ep_num, media_file_sha1.ep_num) END,
    quality_dir     = CASE WHEN (media_file_sha1.sources_mask & 1) = 1 AND (excluded.sources_mask & 1) = 0 THEN CASE WHEN media_file_sha1.quality_dir != '' THEN media_file_sha1.quality_dir ELSE excluded.quality_dir END ELSE CASE WHEN excluded.quality_dir != '' THEN excluded.quality_dir ELSE media_file_sha1.quality_dir END END,
    std_filename    = CASE WHEN (media_file_sha1.sources_mask & 1) = 1 AND (excluded.sources_mask & 1) = 0 THEN media_file_sha1.std_filename ELSE excluded.std_filename END,
    file_size       = CASE WHEN excluded.file_size > 0 THEN excluded.file_size ELSE media_file_sha1.file_size END,
    sources_mask    = media_file_sha1.sources_mask | excluded.sources_mask,
    updated_at      = excluded.updated_at
"""
