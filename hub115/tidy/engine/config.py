# -*- coding: utf-8 -*-
"""媒体整理引擎运行时配置数据类（由 hub115.tidy.settings 从 HubConfig.tidy 组装，不独立读文件）。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class TidyConfig:
    tmdb_api_key: str = ""
    tmdb_language: str = "zh-CN"
    douban_api_key: str = ""
    use_douban: bool = False
    meta_db_path: str = ""
    meta_fp_db_path: str = ""
    meta_local_db_path: str = ""
    meta_outbox_dir: str = ""
    meta_db_writeback: bool = True
    writeback_min_votes: int = 20
    tidy_cache_db_path: str = ""
    trust_live_aliases: bool = True
    proxy: str = ""
    max_workers: int = 6
    movie_root_name: str = "电影"
    concert_root_name: str = "演唱会"
    series_root_name: str = "剧集"
    keep_subtitles: bool = True
    clean_junk: bool = False
    wash_versions: bool = True
    allow_copy: bool = False
    align_movie_year: bool = False
    strip_movie_chinese: bool = True
    use_name_size_l0: bool = False
    sha1_use_std_filename: bool = True
    overrides_path: str = ""
