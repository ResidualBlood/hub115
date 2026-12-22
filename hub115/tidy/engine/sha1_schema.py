# -*- coding: utf-8 -*-
"""
视频/原盘 SHA-1 指纹与本机叠加层共享 Schema 与 UPSERT 口径（Schema v2.0 + v1.x 兼容常量）。

v2.0 架构说明：
  - 公开指纹包 (ctmdb_fp.sqlite): file_fingerprint + file_name_index，零路径、零网盘标记、按 n_confirm 排序
  - 本机叠加层 (ctmdb_local.sqlite): local_fingerprint + local_file_names + local_release_aliases + sink_journal
  - 保留旧版 SRC_MASK_* 常量别名以维持调用方签名兼容，v2 写入不再依赖盘位掩码
"""

from __future__ import annotations

from .metadb_schema_v2 import LOCAL_OVERLAY_DDL, PUBLIC_FP_DDL

# 保留旧版常量名仅用于兼容既有调用签名（v2 不再存储或区分来源盘位）
SRC_MASK_GD = 1
SRC_MASK_115 = 2
SRC_MASK_TIDY = 4

DDL_PUBLIC_FP = PUBLIC_FP_DDL
DDL_LOCAL_OVERLAY = LOCAL_OVERLAY_DDL

# 兼容旧引用名（指向 v2 本机层 DDL）
DDL_SINK_TABLES = LOCAL_OVERLAY_DDL
DDL_ALL_SHA1_AND_SINK = LOCAL_OVERLAY_DDL

SQL_UPSERT_PUBLIC_FP = """
INSERT INTO file_fingerprint (
    sha1, file_size, kind, media_type, tmdb_id, imdb_id, douban_id,
    title_best, year, series_category, season, episode, iso_role,
    release_name, resolution, hdr, dv, is_3d, is_diy, release_group,
    n_confirm, updated_on
) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
ON CONFLICT(sha1) DO UPDATE SET
    file_size       = CASE WHEN excluded.file_size > 0 THEN excluded.file_size ELSE file_fingerprint.file_size END,
    media_type      = CASE WHEN file_fingerprint.tmdb_id IS NULL AND excluded.tmdb_id IS NOT NULL THEN excluded.media_type ELSE file_fingerprint.media_type END,
    tmdb_id         = COALESCE(file_fingerprint.tmdb_id, excluded.tmdb_id),
    imdb_id         = COALESCE(file_fingerprint.imdb_id, excluded.imdb_id),
    douban_id       = COALESCE(file_fingerprint.douban_id, excluded.douban_id),
    title_best      = CASE WHEN file_fingerprint.title_best != '' THEN file_fingerprint.title_best ELSE excluded.title_best END,
    year            = COALESCE(file_fingerprint.year, excluded.year),
    series_category = CASE
        WHEN file_fingerprint.series_category NOT IN ('', 'OTS') THEN file_fingerprint.series_category
        WHEN excluded.series_category != '' THEN excluded.series_category
        ELSE file_fingerprint.series_category
    END,
    season          = COALESCE(file_fingerprint.season, excluded.season),
    episode         = COALESCE(file_fingerprint.episode, excluded.episode),
    release_name    = CASE WHEN file_fingerprint.release_name != '' THEN file_fingerprint.release_name ELSE excluded.release_name END,
    resolution      = CASE WHEN file_fingerprint.resolution != '' THEN file_fingerprint.resolution ELSE excluded.resolution END,
    hdr             = CASE WHEN file_fingerprint.hdr != '' THEN file_fingerprint.hdr ELSE excluded.hdr END,
    dv              = MAX(file_fingerprint.dv, excluded.dv),
    is_3d           = MAX(file_fingerprint.is_3d, excluded.is_3d),
    is_diy          = MAX(file_fingerprint.is_diy, excluded.is_diy),
    release_group   = CASE WHEN file_fingerprint.release_group != '' THEN file_fingerprint.release_group ELSE excluded.release_group END,
    n_confirm       = file_fingerprint.n_confirm + MAX(1, excluded.n_confirm),
    updated_on      = excluded.updated_on
"""

SQL_UPSERT_LOCAL_FP = """
INSERT INTO local_fingerprint (
    sha1, file_size, kind, media_type, tmdb_id, imdb_id, douban_id,
    title_best, year, series_category, season, episode, iso_role,
    release_name, resolution, hdr, dv, is_3d, is_diy, release_group,
    n_confirm, deleted, origin, run_id, updated_on, updated_at
) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?,?,?)
ON CONFLICT(sha1) DO UPDATE SET
    file_size       = CASE WHEN excluded.file_size > 0 THEN excluded.file_size ELSE local_fingerprint.file_size END,
    kind            = excluded.kind,
    media_type      = excluded.media_type,
    tmdb_id         = excluded.tmdb_id,
    imdb_id         = COALESCE(excluded.imdb_id, local_fingerprint.imdb_id),
    douban_id       = COALESCE(excluded.douban_id, local_fingerprint.douban_id),
    title_best      = CASE WHEN excluded.title_best != '' THEN excluded.title_best ELSE local_fingerprint.title_best END,
    year            = COALESCE(excluded.year, local_fingerprint.year),
    series_category = CASE
        WHEN excluded.series_category NOT IN ('', 'OTS') THEN excluded.series_category
        WHEN local_fingerprint.series_category != '' THEN local_fingerprint.series_category
        ELSE excluded.series_category
    END,
    season          = COALESCE(excluded.season, local_fingerprint.season),
    episode         = COALESCE(excluded.episode, local_fingerprint.episode),
    iso_role        = CASE WHEN excluded.iso_role != '' THEN excluded.iso_role ELSE local_fingerprint.iso_role END,
    release_name    = CASE WHEN excluded.release_name != '' THEN excluded.release_name ELSE local_fingerprint.release_name END,
    resolution      = CASE WHEN excluded.resolution != '' THEN excluded.resolution ELSE local_fingerprint.resolution END,
    hdr             = CASE WHEN excluded.hdr != '' THEN excluded.hdr ELSE local_fingerprint.hdr END,
    dv              = MAX(local_fingerprint.dv, excluded.dv),
    is_3d           = MAX(local_fingerprint.is_3d, excluded.is_3d),
    is_diy          = MAX(local_fingerprint.is_diy, excluded.is_diy),
    release_group   = CASE WHEN excluded.release_group != '' THEN excluded.release_group ELSE local_fingerprint.release_group END,
    n_confirm       = CASE WHEN local_fingerprint.deleted = 1 THEN 1 ELSE local_fingerprint.n_confirm + 1 END,
    deleted         = 0,
    origin          = excluded.origin,
    run_id          = excluded.run_id,
    updated_on      = excluded.updated_on,
    updated_at      = excluded.updated_at
"""
