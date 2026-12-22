# -*- coding: utf-8 -*-
"""MetaDB v2 全链路离线单元测试（Schema 2.0 / 转换与 Reconcile / 防泄漏审计 / 三文件叠加层 / Outbox / v1 只读兼容 / hub115 集成 / 同 SHA-1 免刷 Emby 守卫）。"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

_REPO_115 = Path(__file__).resolve().parents[1]
_REPO_TIDY = _REPO_115.parent / "media_tidy"

from hub115.core.config import (
    AccountCfg,
    EmbyCfg,
    FilterCfg,
    HubConfig,
    MappingCfg,
    SafetyCfg,
    SubtitleCfg,
    TidyCfg,
    TidyMetaDbCfg,
)
from hub115.core.db import FileRow
from hub115.sync.executor import execute_plan
from hub115.sync.planner import OpKind, RealDiskProbe, plan_mapping
from hub115.sync.remote import RemoteFile, RemoteTree
from hub115.tidy.engine.meta_store import MetaStore
from hub115.tidy.engine.metadb_schema_v2 import (
    DEFAULT_LOCAL_FILENAME,
    ROLE_PUBLIC_FP,
    ROLE_PUBLIC_META,
    audit_public_db,
    derive_quality_dir,
    detect_db_schema_version,
    douban_imdb_source_to_conf,
    extract_quality_fields,
    normalize_id_source,
    normalize_link_method,
)
from hub115.tidy.guards import TidyError
from hub115.tidy.metadb import (
    adopt_inbox_file,
    create_blank_metadb,
    ingest_metadb_outbox,
    metadb_status,
    verify_sqlite_file,
)
from hub115.tidy.selftest import run_selftest
from hub115.tidy.settings import get_tidy_paths, open_active_metastore


def _build_mini_v1_db(path: Path) -> None:
    """构造含典型私有路径、GD/115 标记、TIDY 沉淀、ISO 指纹与自定义目录名的 v1.3 测试库。"""
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE meta_build_info (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE raw_tmdb_movie (tmdb_id INTEGER PRIMARY KEY, imdb_id TEXT, title TEXT, original_title TEXT, year INTEGER, json_zlib BLOB NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE raw_tmdb_tv (tmdb_id INTEGER PRIMARY KEY, imdb_id TEXT, tvdb_id INTEGER, name TEXT, original_name TEXT, year INTEGER, json_zlib BLOB NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE raw_douban (douban_id INTEGER PRIMARY KEY, source_mask INTEGER NOT NULL DEFAULT 0, best_source TEXT NOT NULL, media_hint TEXT NOT NULL DEFAULT 'movie', raw_imdb_id TEXT, imdb_source TEXT, title_zh TEXT, title_orig TEXT, year INTEGER, json_zlib BLOB NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE raw_bluray_bridge (id INTEGER PRIMARY KEY, tmdb_id INTEGER, imdb_id TEXT, douban_id INTEGER, year INTEGER, title_cn TEXT, title_origin TEXT, media_type TEXT DEFAULT 'movie');
        CREATE TABLE raw_emby_gd (media_type TEXT NOT NULL, tmdb_id INTEGER NOT NULL, imdb_id TEXT, tvdb_id INTEGER, douban_id INTEGER, name TEXT, original_title TEXT, year INTEGER, premiere_date TEXT, runtime INTEGER, overview TEXT, genres_json TEXT, countries_json TEXT, original_language TEXT, community_rating REAL, cat_hint TEXT, emby_path TEXT, updated_at TEXT NOT NULL, PRIMARY KEY (media_type, tmdb_id));
        CREATE TABLE live_api_overrides (override_key TEXT PRIMARY KEY, media_type TEXT NOT NULL, tmdb_id INTEGER, imdb_id TEXT, douban_id INTEGER, tvdb_id INTEGER, title_tmdb_zh TEXT, title_douban_zh TEXT, title_en TEXT, title_original TEXT, year INTEGER, overview_zh TEXT, aliases_json TEXT, extra_json TEXT, locked INTEGER NOT NULL DEFAULT 1, updated_at TEXT NOT NULL);
        CREATE TABLE media_master (media_uid INTEGER PRIMARY KEY AUTOINCREMENT, media_type TEXT NOT NULL, tmdb_id INTEGER, imdb_id TEXT, douban_id INTEGER, tvdb_id INTEGER, title_tmdb_zh TEXT, title_douban_zh TEXT, title_en TEXT, title_original TEXT, title_best_zh TEXT NOT NULL, title_source TEXT NOT NULL DEFAULT 'original', year INTEGER, emby_folder_name TEXT, release_date TEXT, runtime INTEGER, status TEXT, original_language TEXT, countries_json TEXT, genres_json TEXT, languages_json TEXT, overview_zh TEXT, tagline TEXT, collection_id INTEGER, collection_name TEXT, number_of_seasons INTEGER, number_of_episodes INTEGER, directors_json TEXT, writers_json TEXT, cast_json TEXT, tmdb_rating REAL, tmdb_votes INTEGER, douban_rating REAL, douban_votes INTEGER, imdb_rating REAL, imdb_votes INTEGER, poster_tmdb TEXT, backdrop_tmdb TEXT, poster_douban TEXT, sources_mask INTEGER NOT NULL DEFAULT 0, link_confidence INTEGER NOT NULL DEFAULT 100, link_method TEXT, locked INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL);
        CREATE TABLE media_id_map (id_type TEXT NOT NULL, id_value TEXT NOT NULL, media_type TEXT NOT NULL, media_uid INTEGER NOT NULL, is_primary INTEGER NOT NULL DEFAULT 1, confidence INTEGER NOT NULL DEFAULT 100, source TEXT NOT NULL, PRIMARY KEY (id_type, id_value, media_type, media_uid));
        CREATE TABLE media_aliases (alias_id INTEGER PRIMARY KEY AUTOINCREMENT, media_uid INTEGER NOT NULL, media_type TEXT NOT NULL, year INTEGER, alias TEXT NOT NULL, norm_key TEXT NOT NULL, alias_type TEXT NOT NULL);
        CREATE VIRTUAL TABLE media_aliases_fts USING fts5(alias, norm_key, media_uid UNINDEXED, media_type UNINDEXED, year UNINDEXED, tokenize='trigram');
        CREATE TABLE media_release_aliases (norm_key TEXT NOT NULL, media_type TEXT NOT NULL, tmdb_id INTEGER NOT NULL, sample_alias TEXT NOT NULL, n_files INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (norm_key, media_type, tmdb_id));
        CREATE TABLE media_release_aliases_live (norm_key TEXT NOT NULL, media_type TEXT NOT NULL, tmdb_id INTEGER NOT NULL, sample_alias TEXT NOT NULL, origin TEXT NOT NULL, n_confirm INTEGER NOT NULL DEFAULT 1, trust INTEGER NOT NULL DEFAULT 0, first_run_id TEXT NOT NULL DEFAULT '', last_run_id TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL, PRIMARY KEY (norm_key, media_type, tmdb_id));
        CREATE TABLE api_miss_cache (cache_key TEXT PRIMARY KEY, reason TEXT, expires_at TEXT NOT NULL);
        CREATE TABLE media_file_sha1 (sha1 TEXT PRIMARY KEY, media_type TEXT NOT NULL, tmdb_id INTEGER NOT NULL, title_best TEXT NOT NULL, year INTEGER, folder_name TEXT NOT NULL, series_category TEXT NOT NULL DEFAULT '', season_num INTEGER, ep_num INTEGER, quality_dir TEXT NOT NULL DEFAULT '', std_filename TEXT NOT NULL, file_size INTEGER NOT NULL DEFAULT 0, sources_mask INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL);
        CREATE TABLE media_file_names (file_size INTEGER NOT NULL, name_lower TEXT NOT NULL, sha1 TEXT NOT NULL, PRIMARY KEY (file_size, name_lower, sha1));
        CREATE TABLE iso_file_sha1 (sha1 TEXT PRIMARY KEY, iso_category TEXT NOT NULL, top_dir TEXT NOT NULL, sub_category TEXT NOT NULL DEFAULT '', tmdb_id INTEGER, imdb_id TEXT, douban_id INTEGER, title_best TEXT NOT NULL DEFAULT '', year INTEGER, work_folder TEXT NOT NULL DEFAULT '', season_num INTEGER, rel_dir TEXT NOT NULL DEFAULT '', filename TEXT NOT NULL, file_size INTEGER NOT NULL DEFAULT 0, resolution TEXT NOT NULL DEFAULT '', is_3d INTEGER NOT NULL DEFAULT 0, has_dv INTEGER NOT NULL DEFAULT 0, hdr_tag TEXT NOT NULL DEFAULT '', is_diy INTEGER NOT NULL DEFAULT 0, release_group TEXT NOT NULL DEFAULT '', sources_mask INTEGER NOT NULL DEFAULT 2, updated_at TEXT NOT NULL);
        CREATE TABLE sink_journal (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, tbl TEXT NOT NULL, pk_json TEXT NOT NULL, op TEXT NOT NULL, prev_json TEXT, delta INTEGER NOT NULL DEFAULT 0, written_updated_at TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
        CREATE TABLE writeback_journal (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, override_key TEXT NOT NULL, media_type TEXT NOT NULL, tmdb_id INTEGER, was_new_master INTEGER NOT NULL DEFAULT 0, prev_master_json TEXT, prev_override_json TEXT, created_at TEXT NOT NULL);
        """
    )
    ts = "2026-12-21T10:00:00Z"
    conn.execute("INSERT INTO meta_build_info VALUES ('sha1_gd_count', '100', ?)", (ts,))
    conn.execute("INSERT INTO meta_build_info VALUES ('sha1_115_count', '200', ?)", (ts,))
    conn.execute(
        "INSERT INTO raw_tmdb_movie VALUES (157336, 'tt0816692', '星际穿越', 'Interstellar', 2014, ?, ?)",
        (zlib.compress(json.dumps({"id": 157336, "poster": "https://image.tmdb.org/t/p/w500/abc.jpg"}).encode()), ts),
    )
    conn.execute(
        "INSERT INTO raw_douban VALUES (1889243, 2, 'mysql', 'movie', 'tt0816692', 'mysql', '星际穿越', 'Interstellar', 2014, ?, ?)",
        (zlib.compress(json.dumps({"id": 1889243, "title": "星际穿越"}).encode()), ts),
    )
    # raw_emby_gd 含私有路径与 tv cat_hint
    conn.execute(
        "INSERT INTO raw_emby_gd VALUES ('tv', 1396, 'tt0903747', 81189, NULL, '绝命毒师', 'Breaking Bad', 2008, '2008-01-20', 45, '', '[]', '[]', '', 9.5, 'ENG', '/mnt/strm/series/ENG/绝命毒师 (2008) {tmdb-1396}', ?)",
        (ts,),
    )
    # 电影 + 剧集（剧集故意缺语言和国家，检验 raw_emby_gd.cat_hint 固化进 series_category）
    conn.execute(
        "INSERT INTO media_master (media_uid, media_type, tmdb_id, imdb_id, douban_id, title_tmdb_zh, title_en, title_original, title_best_zh, title_source, year, emby_folder_name, original_language, countries_json, genres_json, tmdb_votes, sources_mask, link_confidence, link_method, locked, updated_at) "
        "VALUES (1, 'movie', 157336, 'tt0816692', 1889243, '星际穿越', 'Interstellar', 'Interstellar', '星际穿越', 'tmdb_zh', 2014, '星际穿越 (2014) {tmdb-157336}', 'en', '[\"US\"]', '[\"科幻\"]', 35000, 19, 100, 'imdb_unique_mysql', 0, ?)",
        (ts,),
    )
    conn.execute(
        "INSERT INTO media_master (media_uid, media_type, tmdb_id, imdb_id, title_tmdb_zh, title_en, title_original, title_best_zh, title_source, year, emby_folder_name, original_language, countries_json, genres_json, tmdb_votes, sources_mask, link_confidence, link_method, locked, updated_at) "
        "VALUES (2, 'tv', 1396, 'tt0903747', '绝命毒师', 'Breaking Bad', 'Breaking Bad', '绝命毒师', 'tmdb_zh', 2008, '绝命毒师 (2008) {tmdb-1396}', '', '[]', '[]', 12000, 17, 100, 'emby_gd_tmdb', 0, ?)",
        (ts,),
    )
    conn.execute("INSERT INTO media_id_map VALUES ('tmdb', '157336', 'movie', 1, 1, 100, 'imdb_unique_mysql')")
    conn.execute("INSERT INTO media_id_map VALUES ('imdb', 'tt0816692', 'movie', 1, 1, 100, 'imdb_unique_full_dir')")
    conn.execute("INSERT INTO media_id_map VALUES ('tmdb', '1396', 'tv', 2, 1, 100, 'emby_gd_tmdb')")
    conn.execute("INSERT INTO media_aliases (media_uid, media_type, year, alias, norm_key, alias_type) VALUES (1, 'movie', 2014, '星际穿越', '星际穿越', 'tmdb_zh')")
    conn.execute("INSERT INTO media_aliases (media_uid, media_type, year, alias, norm_key, alias_type) VALUES (1, 'movie', 2014, 'Interstellar', 'interstellar', 'en')")
    conn.execute("INSERT INTO media_aliases (media_uid, media_type, year, alias, norm_key, alias_type) VALUES (2, 'tv', 2008, '绝命毒师', '绝命毒师', 'tmdb_zh')")
    conn.execute("INSERT INTO media_aliases_fts SELECT alias, norm_key, media_uid, media_type, COALESCE(year,0) FROM media_aliases")

    # 3 条视频指纹：1) 公开双盘确认(mask=3，带发布名内普通斜杠【DIY / 简繁】测试不误报)；2) 公开剧集带自定义 folder_name & 自定义 quality_dir 触发 reconcile；3) 纯 TIDY 沉淀(mask=4) 应只进本机层
    sha_pub_mov = "A" * 40
    sha_pub_tv = "B" * 40
    sha_tidy_only = "C" * 40
    sha_iso = "D" * 40
    conn.execute(
        "INSERT INTO media_file_sha1 VALUES (?, 'movie', 157336, '星际穿越', 2014, '星际穿越 (2014) {tmdb-157336}', '', NULL, NULL, '', 'Interstellar.2014.2160p.UHD.BluRay.HDR10.DV.【DIY / 简繁】-FRDS.mkv', 50000000000, 3, ?)",
        (sha_pub_mov, ts),
    )
    conn.execute(
        "INSERT INTO media_file_sha1 VALUES (?, 'tv', 1396, '绝命毒师', 2008, '绝命毒师自定义名 (2008) {tmdb-1396}', 'ENG', 1, 1, '1080p', 'Breaking.Bad.S01E01.2160p.DV.BluRay.mkv', 4000000000, 2, ?)",
        (sha_pub_tv, ts),
    )
    conn.execute(
        "INSERT INTO media_file_sha1 VALUES (?, 'movie', 157336, '星际穿越', 2014, '星际穿越 (2014) {tmdb-157336}', '', NULL, NULL, '', 'Interstellar.2014.1080p.TIDY-ONLY.mkv', 20000000000, 4, ?)",
        (sha_tidy_only, ts),
    )
    conn.execute("INSERT INTO media_file_names VALUES (50000000000, 'interstellar.2014.2160p.uhd.bluray.hdr10.dv.【diy / 简繁】-frds.mkv', ?)", (sha_pub_mov,))
    conn.execute("INSERT INTO media_file_names VALUES (20000000000, 'interstellar.2014.1080p.tidy-only.mkv', ?)", (sha_tidy_only,))
    conn.execute(
        "INSERT INTO iso_file_sha1 VALUES (?, 'movie', '#01_ISO_Pack/Movies', '4K_DIY', 157336, 'tt0816692', 1889243, '星际穿越', 2014, 'Interstellar.2014.UHD', NULL, '#01_ISO_Pack/Movies/Interstellar', 'Interstellar.2014.UHD.DIY.iso', 90000000000, '2160p', 0, 1, 'HDR10', 1, 'HDChina', 3, ?)",
        (sha_iso, ts),
    )
    conn.execute(
        "INSERT INTO live_api_overrides VALUES ('movie:tmdb:999001', 'movie', 999001, 'tt9990001', NULL, NULL, '本地独占片', NULL, 'Local Exclusive', 'Local Exclusive', 2025, '仅在本地覆盖层', '[\"本地别名\"]', '{\"original_language\":\"zh\",\"countries\":[\"CN\"]}', 1, ?)",
        (ts,),
    )
    conn.execute(
        "INSERT INTO media_release_aliases_live VALUES ('interstellardiy', 'movie', 157336, 'Interstellar DIY', 'file', 3, 1, 'r1', 'r2', ?)",
        (ts,),
    )
    conn.execute("INSERT INTO api_miss_cache VALUES ('miss2:movie:nope:abc:2026', 'not_found', '2099-01-01T00:00:00Z')")
    conn.commit()
    conn.close()


class TestMetaDbV2(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_neutral_normalizers_and_quality_derivation(self) -> None:
        self.assertEqual(normalize_link_method("emby_gd_tmdb"), "curated_tmdb")
        self.assertEqual(normalize_link_method("imdb_unique_mysql"), "imdb_unique")
        self.assertEqual(normalize_link_method("imdb_arbitrated_full_dir"), "imdb_arbitrated")
        self.assertEqual(normalize_id_source("emby_gd_imdb"), "curated_imdb")
        self.assertAlmostEqual(douban_imdb_source_to_conf("mysql", "tt1234567"), 0.8)
        self.assertAlmostEqual(douban_imdb_source_to_conf("bluray", "tt1234567"), 1.0)
        self.assertEqual(douban_imdb_source_to_conf("mysql", None), 0.0)

        qf = extract_quality_fields("Show.S01E01.2160p.WEB-DL.DV.HDR10+.x265-HHWEB.mkv")
        self.assertEqual(qf["resolution"], "2160p")
        self.assertEqual(qf["dv"], 1)
        self.assertEqual(qf["hdr"], "HDR10+")
        self.assertEqual(qf["release_group"], "HHWEB")
        self.assertEqual(derive_quality_dir(qf["resolution"], qf["hdr"], qf["dv"]), "2160p.dv")
        self.assertEqual(derive_quality_dir("2160p", "HDR", 0), "2160p.hdr")
        self.assertEqual(derive_quality_dir("2160p", "", 0), "2160p")
        self.assertEqual(derive_quality_dir("1080p", "", 0), "1080p")

    def test_v1_to_v2_export_reconcile_audit_package_and_metastore(self) -> None:
        if str(_REPO_TIDY) not in sys.path:
            sys.path.insert(0, str(_REPO_TIDY))
        from tools.metadb.exporter import export_v1_to_v2
        from tools.metadb.outbox import OutboxWriter, ingest_outbox
        from tools.metadb.packager import package_release

        v1_path = self.root / "emby_meta.sqlite"
        _build_mini_v1_db(v1_path)

        v2_dir = self.root / "ctmdb"
        v2_dir.mkdir()
        meta_p = v2_dir / "ctmdb.sqlite"
        fp_p = v2_dir / "ctmdb_fp.sqlite"
        loc_p = v2_dir / "ctmdb_local.sqlite"
        outbox_d = v2_dir / "outbox"
        outbox_d.mkdir()
        rel_d = v2_dir / "releases"

        res = export_v1_to_v2(v1_path, out_meta=meta_p, out_fp=fp_p, out_local=loc_p, log=lambda _: None)
        self.assertEqual(res["meta_counts"]["media_master"], 2)
        self.assertEqual(res["fp_counts"]["video"], 2)   # C*40 (TIDY-only) excluded from public!
        self.assertEqual(res["fp_counts"]["iso"], 1)
        self.assertEqual(res["local_counts"]["local_fingerprint"], 1)
        self.assertEqual(res["local_counts"]["local_overrides"], 1)
        self.assertGreaterEqual(res["reconcile"]["folder_diff_works"], 1)
        self.assertGreaterEqual(res["reconcile"]["quality_diff_rows"], 1)

        # Verify journal_mode=DELETE on ctmdb_local.sqlite (SMB safe)
        c_loc = sqlite3.connect(str(loc_p))
        self.assertEqual(c_loc.execute("PRAGMA journal_mode;").fetchone()[0].lower(), "delete")
        c_loc.close()

        # Audit-public must PASS on both public packages (including 【DIY / 简繁】 release slash & https:// URL)
        rep_meta = audit_public_db(meta_p)
        rep_fp = audit_public_db(fp_p)
        self.assertTrue(rep_meta["ok"], f"meta audit failed: {rep_meta}")
        self.assertTrue(rep_fp["ok"], f"fp audit failed: {rep_fp}")
        self.assertEqual(detect_db_schema_version(meta_p), "v2_meta")
        self.assertEqual(detect_db_schema_version(fp_p), "v2_fp")
        self.assertEqual(detect_db_schema_version(loc_p), "v2_local")
        self.assertEqual(detect_db_schema_version(v1_path), "v1")

        # Package release (.sqlite.gz + .sha256 + manifest.json)
        man = package_release(meta_path=meta_p, fp_path=fp_p, out_dir=rel_d, release_tag="test", log=lambda _: None)
        self.assertEqual(len(man["artifacts"]), 2)
        self.assertTrue((rel_d / "manifest.json").is_file())
        self.assertTrue((rel_d / "ctmdb-test.sqlite.gz.sha256").is_file())

        # D4A: v1 read-only compatibility
        ms_v1 = MetaStore(str(v1_path), writeback=True)
        try:
            self.assertTrue(ms_v1.enabled)
            self.assertEqual(ms_v1.schema_version, "v1")
            self.assertFalse(ms_v1.writeback)
            self.assertEqual(ms_v1.get_by_tmdb(157336, "movie")["title_best_zh"], "星际穿越")
            self.assertEqual(ms_v1.get_by_sha1("A" * 40)["tmdb_id"], 157336)
        finally:
            ms_v1.close()

        # v2 three-file MetaStore: queries, reconcile overrides, local priority, tombstone, writeback & undo
        meta_mtime_before = meta_p.stat().st_mtime_ns
        fp_mtime_before = fp_p.stat().st_mtime_ns
        ms = MetaStore(str(v2_dir), writeback=True)
        try:
            self.assertTrue(ms.enabled)
            self.assertEqual(ms.schema_version, "v2")
            self.assertEqual(ms.write_mode, "local")
            # cat_hint folded into media_master.series_category
            tv_rec = ms.get_by_tmdb(1396, "tv")
            self.assertEqual(tv_rec["series_category"], "ENG")
            # Local override-only work visible via get_by_tmdb & search_title
            loc_rec = ms.get_by_tmdb(999001, "movie")
            self.assertEqual(loc_rec["title_best_zh"], "本地独占片")
            hits = ms.search_title("本地独占片", media_type="movie")
            self.assertTrue(any(h.get("tmdb_id") == 999001 for h in hits))
            # Reconcile overrides preserved exact historical folder_name & quality_dir!
            fp_tv = ms.get_by_sha1("B" * 40)
            self.assertEqual(fp_tv["folder_name"], "绝命毒师自定义名 (2008) {tmdb-1396}")
            self.assertEqual(fp_tv["quality_dir"], "1080p")
            # ISO lookup works cleanly without path columns
            iso_r = ms.get_iso_by_sha1("D" * 40)
            self.assertIsNotNone(iso_r)
            self.assertEqual(iso_r["iso_role"], "movie")
            self.assertEqual(iso_r["release_name"], "Interstellar.2014.UHD.DIY.iso")
            # TIDY-only fingerprint visible from local layer
            self.assertEqual(ms.get_by_sha1("C" * 40)["fp_layer"], "local")

            # Writeback + sink + undo all stay inside ctmdb_local.sqlite
            ms.upsert_live_record(
                media_type="movie", tmdb_id=157336, title_tmdb_zh="星际穿越(本机覆盖)",
                year=2014, locked=True, run_id="run_wb_1",
            )
            self.assertEqual(ms.get_by_tmdb(157336, "movie")["title_best_zh"], "星际穿越(本机覆盖)")
            # Tombstone shadows public fingerprint A*40
            self.assertTrue(ms.delete_fingerprint("A" * 40, run_id="run_del"))
            self.assertIsNone(ms.get_by_sha1("A" * 40))
            # Undo reverts local override cleanly
            ust = ms.undo_writeback("run_wb_1")
            self.assertEqual(ust["deleted_new"], 1)
            self.assertEqual(ms.get_by_tmdb(157336, "movie")["title_best_zh"], "星际穿越")
        finally:
            ms.close()

        # Public DBs were NEVER mutated!
        self.assertEqual(meta_p.stat().st_mtime_ns, meta_mtime_before)
        self.assertEqual(fp_p.stat().st_mtime_ns, fp_mtime_before)

        # PC SMB Outbox mode -> ingest_outbox idempotency
        ms_pc = MetaStore(str(v2_dir), writeback=True, local_readonly=True, outbox_dir=str(outbox_d))
        try:
            self.assertEqual(ms_pc.write_mode, "outbox")
            ms_pc.sink_organized_unit(
                {
                    "sink_meta": {
                        "media_type": "movie", "tmdb_id": 157336, "title_best": "星际穿越",
                        "year": 2014, "source_layer": "L3", "score": 0.95, "has_id_anchor": True,
                    },
                    "succeeded_videos": [{
                        "sha1": "E" * 40, "size": 123456789,
                        "orig_name": "Interstellar.Outbox.2014.1080p.mkv",
                        "final_name": "Interstellar.Outbox.2014.1080p.mkv",
                    }],
                },
                run_id="pc_run_1",
            )
            ms_pc.mark_negative_cache("miss2:movie:pc_only:1", reason="not_found")
        finally:
            ms_pc.close()

        self.assertGreaterEqual(len(list(outbox_d.glob("*.jsonl"))), 2)
        ing = ingest_outbox(loc_p, outbox_d, keep_processed=True, log=lambda _: None)
        self.assertGreaterEqual(ing["applied"], 2)
        # Re-ingesting same files is idempotent
        for p_done in (outbox_d / "processed").glob("*.jsonl"):
            p_done.rename(outbox_d / p_done.name)
        ing2 = ingest_outbox(loc_p, outbox_d, keep_processed=False, log=lambda _: None)
        self.assertEqual(ing2["applied"], 0)
        self.assertGreaterEqual(ing2["skipped_dup"], 2)

        ms_chk = MetaStore(str(v2_dir), writeback=False)
        try:
            self.assertEqual(ms_chk.get_by_sha1("E" * 40)["tmdb_id"], 157336)
            self.assertTrue(ms_chk.is_negative_cached("miss2:movie:pc_only:1"))
        finally:
            ms_chk.close()

    def test_audit_public_leak_rejection(self) -> None:
        if str(_REPO_TIDY) not in sys.path:
            sys.path.insert(0, str(_REPO_TIDY))
        from tools.metadb.exporter import export_v1_to_v2

        v1_path = self.root / "src.sqlite"
        _build_mini_v1_db(v1_path)
        meta_p = self.root / "ctmdb.sqlite"
        fp_p = self.root / "ctmdb_fp.sqlite"
        export_v1_to_v2(v1_path, out_meta=meta_p, out_fp=fp_p, log=lambda _: None)

        # Case 1: Unix absolute path leak in overview_zh
        c = sqlite3.connect(str(meta_p))
        c.execute("UPDATE media_master SET overview_zh='leaked /mnt/strm/movies/secret.strm' WHERE media_uid=1")
        c.commit()
        c.close()
        rep = audit_public_db(meta_p, verify_content_hash=False)
        self.assertFalse(rep["ok"])
        self.assertTrue(any(v["rule"] == "abs_unix_path" for v in rep["violations"]))

        # Case 2: Forbidden column / private prefix / trigger in fp DB
        c2 = sqlite3.connect(str(fp_p))
        c2.execute("UPDATE file_fingerprint SET release_name='#01_ISO_Pack/secret.iso' WHERE sha1=?", ("D" * 40,))
        c2.execute("CREATE TRIGGER bad_trig AFTER INSERT ON file_fingerprint BEGIN SELECT 1; END;")
        c2.commit()
        c2.close()
        rep2 = audit_public_db(fp_p, verify_content_hash=False)
        self.assertFalse(rep2["ok"])
        rules = {v["rule"] for v in rep2["violations"]}
        self.assertIn("private_dir_prefix", rules)
        self.assertIn("forbidden_trigger", rules)

    def test_hub115_managed_metadb_v2_lifecycle_and_outbox(self) -> None:
        if str(_REPO_TIDY) not in sys.path:
            sys.path.insert(0, str(_REPO_TIDY))
        from tools.metadb.exporter import export_v1_to_v2

        data_dir = self.root / "hub_data"
        data_dir.mkdir()
        def _make_cfg(mdb_cfg: TidyMetaDbCfg) -> HubConfig:
            return HubConfig(
                config_path=data_dir / "config.json",
                base_url="http://127.0.0.1:8098",
                db_path=data_dir / "hub115.db",
                log_dir=data_dir / "logs",
                account=AccountCfg(),
                filters=FilterCfg(video_exts=frozenset({".mkv", ".mp4"})),
                subtitles=SubtitleCfg(),
                safety=SafetyCfg(),
                mappings=(),
                emby=EmbyCfg(),
                tidy=TidyCfg(metadb=mdb_cfg),
            )

        cfg = _make_cfg(TidyMetaDbCfg(mode="managed", writeback=True))

        # 1. Create blank local overlay
        fname, st = create_blank_metadb(cfg)
        self.assertEqual(fname, "")
        self.assertTrue(st["valid"])
        status0 = metadb_status(cfg, force=True)
        self.assertTrue(status0["ready"])
        self.assertTrue(status0["writable"])
        self.assertTrue(status0["has_local"])

        # 2. Write local sink data before adopting public packs
        ms = open_active_metastore(cfg, writeback=True)
        assert ms is not None
        ms.upsert_live_record(media_type="movie", tmdb_id=777001, title_tmdb_zh="先沉淀的片", year=2026, run_id="r0")
        ms.close()

        # 3. Export clean public meta & fp packs into inbox and adopt both (ZERO migrate_sink!)
        v1_p = self.root / "v1_for_inbox.sqlite"
        _build_mini_v1_db(v1_p)
        paths = get_tidy_paths(cfg, ensure=True)
        export_v1_to_v2(
            v1_p,
            out_meta=paths.inbox_dir / "ctmdb.sqlite",
            out_fp=paths.inbox_dir / "ctmdb_fp.sqlite",
            log=lambda _: None,
        )
        m_name, m_role, _ = adopt_inbox_file(cfg, "ctmdb.sqlite", log=lambda _: None)
        f_name, f_role, _ = adopt_inbox_file(cfg, "ctmdb_fp.sqlite", log=lambda _: None)
        self.assertEqual(m_role, ROLE_PUBLIC_META)
        self.assertEqual(f_role, ROLE_PUBLIC_FP)

        # Leaked v1 DB must be rejected by adopt_inbox_file public audit gate!
        import shutil
        shutil.copyfile(v1_p, paths.inbox_dir / "leaked_v1.sqlite")
        with self.assertRaises(TidyError):
            adopt_inbox_file(cfg, "leaked_v1.sqlite", log=lambda _: None)

        cfg2 = _make_cfg(TidyMetaDbCfg(mode="managed", managed_file=m_name, managed_fp_file=f_name, writeback=True))
        st2 = metadb_status(cfg2, force=True)
        self.assertTrue(st2["has_public_meta"])
        self.assertTrue(st2["has_public_fp"])
        self.assertTrue(st2["has_local"])
        self.assertEqual(st2["counts"]["master"], 2)
        self.assertEqual(st2["counts"]["local_overrides"], 1)

        # Local data survived public pack adoption completely untouched!
        ms2 = open_active_metastore(cfg2, writeback=False)
        assert ms2 is not None
        try:
            self.assertEqual(ms2.get_by_tmdb(777001, "movie")["title_best_zh"], "先沉淀的片")
            self.assertEqual(ms2.get_by_tmdb(157336, "movie")["title_best_zh"], "星际穿越")
            self.assertEqual(ms2.get_by_sha1("A" * 40)["tmdb_id"], 157336)
        finally:
            ms2.close()

        # External v2 dir + outbox auto-ingest via hub115.tidy.metadb.ingest_metadb_outbox
        ext_dir = self.root / "ext_ctmdb"
        ext_dir.mkdir()
        (ext_dir / "outbox").mkdir()
        export_v1_to_v2(v1_p, out_meta=ext_dir / "ctmdb.sqlite", out_local=ext_dir / "ctmdb_local.sqlite", log=lambda _: None)
        ev_file = ext_dir / "outbox" / "20261222T000000Z_pc_1.jsonl"
        ev_file.write_text(
            json.dumps({
                "event_id": "hub_ob_1",
                "kind": "negative_cache",
                "host": "win-pc",
                "payload": {"cache_key": "miss2:movie:hub_ob:1", "reason": "not_found", "expires_at": "2099-01-01T00:00:00Z"},
            }) + "\n",
            encoding="utf-8",
        )
        cfg_ext = _make_cfg(TidyMetaDbCfg(mode="external", external_path=str(ext_dir), writeback=True))
        ost = ingest_metadb_outbox(cfg_ext, log=lambda _: None)
        self.assertEqual(ost["applied"], 1)
        self.assertFalse(ev_file.exists())

    def test_upstream_parity_and_selftest(self) -> None:
        st = run_selftest()
        self.assertTrue(st["ok"], f"selftest failed: {st}")
        up_json = _REPO_115 / "hub115" / "tidy" / "engine" / "UPSTREAM.json"
        data = json.loads(up_json.read_text(encoding="utf-8"))
        for fname in ("metadb_schema_v2.py", "meta_store.py", "sha1_schema.py", "resolver.py", "organizer.py"):
            info = data["files"][fname]
            ported_p = up_json.parent / fname
            actual_h = hashlib.sha256(ported_p.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
            self.assertEqual(actual_h, info["ported_sha256"], f"ported sha256 mismatch: {fname}")
            if _REPO_TIDY.is_dir():
                up_p = _REPO_TIDY / info["upstream_rel"]
                self.assertEqual(
                    hashlib.sha256(up_p.read_bytes().replace(b"\r\n", b"\n")).hexdigest(),
                    info["upstream_sha256"],
                    f"upstream sha256 mismatch: {fname}",
                )

    def test_same_sha1_strm_rewrite_skips_emby_notification(self) -> None:
        """回归验证：秒传临时 pickcode 变更为正式 pickcode（同 fid/sha1/size/路径 + 保 mtime）原地重写 STRM 时不触发 Emby 重复刷新。"""
        from hub115.core.db import connect, ensure_mapping_row, ensure_schema, transaction
        from hub115.core.naming import build_strm_url

        local_root = self.root / "hot"
        dir_parts = ("Show (2026) {tmdb-1}", "S01", "1080p")
        ep_dir = local_root.joinpath(*dir_parts)
        ep_dir.mkdir(parents=True)
        strm_rel = "Show (2026) {tmdb-1}/S01/1080p/Show.S01E01.mkv"
        strm_disk_rel = "Show (2026) {tmdb-1}/S01/1080p/Show.S01E01.strm"
        strm_path = local_root / strm_disk_rel

        old_url = build_strm_url("http://127.0.0.1:8098", "ev3vmlka486sozzi0", "F" * 40, "Show.S01E01.mkv")
        strm_path.write_bytes((old_url + "\n").encode("utf-8"))
        st0 = strm_path.stat()

        mcfg = MappingCfg(name="hot", cloud="/#Hot", local_root=local_root, emby_root=str(local_root))
        cfg = HubConfig(
            config_path=self.root / "config.json",
            base_url="http://127.0.0.1:8098",
            db_path=self.root / "hub115.db",
            log_dir=self.root / "logs",
            account=AccountCfg(),
            filters=FilterCfg(video_exts=frozenset({".mkv", ".mp4"})),
            subtitles=SubtitleCfg(),
            safety=SafetyCfg(preserve_mtime_on_rewrite=True, owner="", file_mode="", dir_mode=""),
            mappings=(mcfg,),
            emby=EmbyCfg(),
        )

        prev_row = FileRow(
            fid="1001",
            mapping_id=1,
            parent_cid="2001",
            pickcode="ev3vmlka486sozzi0",
            sha1="F" * 40,
            size=123456789,
            name="Show.S01E01.mkv",
            rel_path=strm_rel,
            mtime=1700000000,
            ext=".mkv",
            file_type="video",
            local_rel=strm_disk_rel,
            local_key=strm_disk_rel.lower(),
            local_size=st0.st_size,
            local_mtime_ns=st0.st_mtime_ns,
            state="synced",
            state_detail=None,
            attempts=0,
            first_seen_run=1,
            last_seen_run=1,
            updated_at="2026-12-22T06:15:00Z",
        )
        tree = RemoteTree(
            mapping=mcfg,
            scan_cid="10",
            scan_path="/#Hot",
            dirs={
                "1999": ("10", "Show (2026) {tmdb-1}", ("Show (2026) {tmdb-1}",)),
                "2000": ("1999", "S01", ("Show (2026) {tmdb-1}", "S01")),
                "2001": ("2000", "1080p", dir_parts),
            },
            files={
                "1001": RemoteFile(
                    fid="1001",
                    pid="2001",
                    name="Show.S01E01.mkv",
                    size=123456789,
                    sha1="F" * 40,
                    pickcode="bf6fusdk9chwx88jb",
                    mtime=1700000000,
                    dir_parts=dir_parts,
                    ext=".mkv",
                    kind="video",
                )
            },
            reported_count=1,
            listed_count=1,
            complete=True,
        )

        plan = plan_mapping(
            mcfg,
            db_dirs={},
            db_files={"1001": prev_row},
            remote_tree=tree,
            disk_probe=RealDiskProbe(local_root),
            cfg=cfg,
            adopt_existing_strm=False,
        )
        self.assertEqual(plan.stats["rewrite"], 1)
        self.assertEqual(plan.emby_preview_rel_dirs, [])

        conn = connect(cfg.db_path, readonly=False)
        try:
            ensure_schema(conn)
            mrow = ensure_mapping_row(
                conn,
                name="hot",
                cloud_cid="10",
                cloud_path="/#Hot",
                local_root=str(local_root),
                emby_root=str(local_root),
            )
            mid = mrow.id
            with transaction(conn):
                conn.execute(
                    "INSERT INTO master_files (fid, mapping_id, parent_cid, pickcode, sha1, size, name, rel_path, mtime, ext, file_type, local_rel, local_key, local_size, local_mtime_ns, state, attempts, first_seen_run, last_seen_run, updated_at) "
                    "VALUES ('1001', ?, '2001', 'ev3vmlka486sozzi0', ?, 123456789, 'Show.S01E01.mkv', ?, 1700000000, '.mkv', 'video', ?, ?, ?, ?, 'synced', 0, 1, 1, '2026-12-22T06:15:00Z')",
                    (mid, "F" * 40, strm_rel, strm_disk_rel, strm_disk_rel.lower(), st0.st_size, st0.st_mtime_ns),
                )
            res = execute_plan(plan, mapping_id=mid, run_id=2, conn=conn, api=None, cfg=cfg, dry_run=False)
        finally:
            conn.close()
        self.assertEqual(res.errors, [])
        self.assertEqual(res.emby_items, [])
        self.assertEqual(getattr(res, "emby_dirs", []), [])
        self.assertIn("bf6fusdk9chwx88jb", strm_path.read_text(encoding="utf-8"))
        self.assertEqual(strm_path.stat().st_mtime_ns, st0.st_mtime_ns)


if __name__ == "__main__":
    unittest.main()
