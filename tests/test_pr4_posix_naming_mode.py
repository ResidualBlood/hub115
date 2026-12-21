# -*- coding: utf-8 -*-
"""PR 4 tests: optional safety.naming_mode ('portable' default vs 'posix') in config, naming, cache, scanner & planner."""

from __future__ import annotations

import gzip
import json
import tempfile
import unicodedata
import unittest
from pathlib import Path
from types import SimpleNamespace

from api115.client import P115ApiClient
from api115.life import LifeEvent
from api115.pickcode import id_to_pickcode
from api115.tree import build_paths_from_nodes
from hub115.core.config import (
    DEFAULT_VIDEO_EXTS, AccountCfg, ConfigError, EmbyCfg, FilterCfg, HubConfig, LifeCfg,
    MappingCfg, SafetyCfg, SubtitleCfg, load_config,
)
from hub115.core.naming import allocate_dir_paths, allocate_file_paths, safe_segment
from hub115.sync.lifeapply import TreeIndex
from hub115.sync.planner import OpKind, RealDiskProbe, plan_mapping
from hub115.sync.remote import (
    build_tree_from_db, load_remote_tree, load_tree_cache, peek_tree_cache_meta,
    rematch_subtitles_in_dir, save_tree_cache, tree_cache_naming_mismatched, tree_cache_path,
)

_SHA1_A = "A" * 40


def _make_cfg(tmp: Path, *, naming_mode: str = "portable") -> HubConfig:
    local_root = tmp / "media"
    local_root.mkdir(parents=True, exist_ok=True)
    return HubConfig(
        config_path=tmp / "config.json", base_url="http://127.0.0.1:8098",
        db_path=tmp / "data" / "hub115.db", log_dir=tmp / "logs",
        account=AccountCfg(cookie_path=tmp / "cookies-115.txt"), filters=FilterCfg(video_exts=frozenset(DEFAULT_VIDEO_EXTS)),
        subtitles=SubtitleCfg(enabled=True), safety=SafetyCfg(naming_mode=naming_mode),  # type: ignore[arg-type]
        mappings=(MappingCfg(name="movies", cloud="1000", local_root=local_root, enabled=True),),
        emby=EmbyCfg(enabled=False), life=LifeCfg(enabled=True),
    )


class TestPR4PosixNamingMode(unittest.TestCase):
    def test_portable_default_unchanged(self) -> None:
        for raw, exp in [
            ("东方三侠2:现代豪侠传?", "东方三侠2：现代豪侠传？"), ("我的名字是...", "我的名字是"),
            ("  foo . ", "foo"), ("CON", "_CON"), ("NUL.txt", "_NUL.txt"),
            ("a/b\\c\x00d", "a／b＼c_d"), ("..", "_"), ("", "_"),
        ]:
            self.assertEqual(safe_segment(raw), exp)

    def test_posix_preserves_linux_chars_and_blocks_unsafe(self) -> None:
        for raw, exp in [
            ("东方三侠2:现代豪侠传", "东方三侠2:现代豪侠传"), ("我的名字是...", "我的名字是..."),
            ("ver.", "ver."), ("????与吻", "????与吻"), ('a:b?c*d"e<f>g|h', 'a:b?c*d"e<f>g|h'),
            ("  dir  ", "  dir  "), ("CON", "CON"), ("NUL.txt", "NUL.txt"),
            ("a/b\\c\x00\n\r\t\x7fd", "a／b＼c_____d"), ("../evil", "..／evil"), ("..\\evil", "..＼evil"),
            ("", "_"), (".", "_"), ("..", "_"),
        ]:
            self.assertEqual(safe_segment(raw, naming_mode="posix"), exp)
        nfd = unicodedata.normalize("NFD", "Cafe\u0301:ガ")
        self.assertEqual(safe_segment(nfd, naming_mode="posix"), unicodedata.normalize("NFC", nfd))
        trunc = safe_segment("测" * 100 + "...", max_bytes=20, suffix_on_truncate="~1234", naming_mode="posix")
        self.assertTrue(trunc.endswith("~1234") and len(trunc.encode("utf-8")) <= 20)
        for fn in (
            lambda: safe_segment("a", naming_mode="windows"),
            lambda: allocate_dir_paths({}, "0", {}, naming_mode="windows"),
            lambda: allocate_file_paths({}, {"0": ""}, {}, naming_mode="windows"),
        ):
            with self.assertRaises(ValueError): fn()

    def test_config_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p, base = Path(td) / "config.json", {"base_url": "http://127.0.0.1:8098", "mappings": []}
            for payload, exp in [(base, "portable"), ({**base, "safety": {"naming_mode": "POSIX"}}, "posix"), ({**base, "safety": {"naming_mode": None}}, "portable")]:
                p.write_text(json.dumps(payload), encoding="utf-8")
                self.assertEqual(load_config(p).safety.naming_mode, exp)
            for bad in ("windows", "", True, 123):
                p.write_text(json.dumps({**base, "safety": {"naming_mode": bad}}), encoding="utf-8")
                with self.assertRaises(ConfigError): load_config(p)

    def test_scan_planner_lifeapply_and_cache_mode_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg_px, cfg_pt = _make_cfg(tmp, naming_mode="posix"), _make_cfg(tmp, naming_mode="portable")
            mcfg = cfg_px.mappings[0]

            api = P115ApiClient.__new__(P115ApiClient)
            api.user_id, api.open_client = "11111", None
            api.cookie_client = SimpleNamespace(to_pickcode=lambda c: id_to_pickcode(int(c)))  # type: ignore[assignment]
            api._call_cookie = lambda *_a, **_k: {"data": {"list": [{"fid": "2000", "fn": " 影院:01 ", "pid": "1000"}], "has_next_page": False}}  # type: ignore[assignment]
            dirs_raw = api.list_dirs_flat("1000")
            self.assertEqual(dirs_raw[0]["name"], " 影院:01 ")
            self.assertEqual(build_paths_from_nodes("1000", "movies", dirs_raw, extra_ancestors={"1000": ("0", "movies")})["2000"][1], " 影院:01 ")

            api.list_files_flat = lambda *_a, **_k: ([  # type: ignore[assignment]
                {"id": "101", "parent_id": "2000", "name": " Film.mkv", "size": 1024, "sha1": _SHA1_A, "pickcode": id_to_pickcode(101), "mtime": 100},
                {"id": "102", "parent_id": "2000", "name": " Film.zh.srt", "size": 64, "sha1": _SHA1_A, "pickcode": id_to_pickcode(102), "mtime": 100},
                {"id": "103", "parent_id": "2000", "name": "Film.en.srt", "size": 64, "sha1": _SHA1_A, "pickcode": id_to_pickcode(103), "mtime": 100},
                {"id": "104", "parent_id": "2000", "name": "01 - 我的名字是....mkv", "size": 1024, "sha1": _SHA1_A, "pickcode": id_to_pickcode(104), "mtime": 100},
                {"id": "105", "parent_id": "2000", "name": "01 - 我的名字是....zh.ass", "size": 64, "sha1": _SHA1_A, "pickcode": id_to_pickcode(105), "mtime": 100},
                {"id": "106", "parent_id": "2000", "name": "02 ver..mkv", "size": 1024, "sha1": _SHA1_A, "pickcode": id_to_pickcode(106), "mtime": 100},
            ], [("1000", "movies")], 6)
            t_px, t_pt = load_remote_tree(api, mcfg, cfg_px), load_remote_tree(api, mcfg, cfg_pt)
            self.assertEqual((t_px.dirs["2000"][1], set(t_px.files.keys()), set(t_pt.files.keys())), (" 影院:01 ", {"101", "102", "104", "105", "106"}, {"101", "102", "103", "104", "105", "106"}))
            rematch_subtitles_in_dir(t_px, "2000", cfg_px)
            self.assertIn("103", t_px.aux_subs)

            # Life event on scanned tree -> planner matches POSIX & portable expectations
            ev = LifeEvent(id=11, type=2, file_id="107", parent_id="2000", name="03 ????与吻....mkv", sha1=_SHA1_A, size=1024, pickcode=id_to_pickcode(107), update_time=t_px.snapshot_at + 5, is_dir_hint=False)
            t_px.life_cursor = 10
            self.assertEqual(TreeIndex({"movies": t_px}, cfg_px).apply_event(ev).state, "applied")
            probe = RealDiskProbe(mcfg.local_root)
            dsts_px = {op.dst_rel for op in plan_mapping(mcfg, {}, {}, t_px, probe, cfg_px).ops if op.kind in (OpKind.CREATE, OpKind.SUB_FETCH)}
            self.assertEqual(dsts_px, {" 影院:01 / Film.strm", " 影院:01 / Film.zh.srt", " 影院:01 /01 - 我的名字是....strm", " 影院:01 /01 - 我的名字是....zh.ass", " 影院:01 /02 ver..strm", " 影院:01 /03 ????与吻....strm"})
            dsts_pt = {op.dst_rel for op in plan_mapping(mcfg, {}, {}, t_px, probe, cfg_pt).ops if op.kind in (OpKind.CREATE, OpKind.SUB_FETCH)}
            self.assertIn("影院：01/01 - 我的名字是.strm", dsts_pt)

            # Legacy v0.6.1 cache (no naming_mode field): compatible with portable, rejected by posix
            cp = tree_cache_path(cfg_pt, "movies")
            cp.parent.mkdir(parents=True, exist_ok=True)
            with gzip.open(cp, "wt", encoding="utf-8") as gz:
                json.dump({"v": 2, "mapping": "movies", "scan_cid": "1000", "scan_path": "movies", "fetched_at": 100, "snapshot_at": 100, "life_cursor": 0, "subs_complete": True, "dirs": [["2000", "1000", "影院:01", ["影院:01"]]], "files": []}, gz)
            self.assertIsNotNone(peek_tree_cache_meta(cfg_pt, "movies"))
            self.assertIsNotNone(load_tree_cache(cfg_pt, mcfg))
            self.assertIsNone(peek_tree_cache_meta(cfg_px, "movies"))
            self.assertIsNone(load_tree_cache(cfg_px, mcfg))
            self.assertTrue(tree_cache_naming_mismatched(cfg_px, "movies"))
            # Cross-mode cache isolation (portable <-> posix) & DB fallback guard
            dummy_db_m = SimpleNamespace(cloud_cid="1000", cloud_path="movies", tree_life_id=0)
            dummy_db_f = {"101": SimpleNamespace(parent_cid="1000", name="a.mkv", size=1, sha1=_SHA1_A, pickcode=id_to_pickcode(101), mtime=1, ext=".mkv", file_type="video", rel_path="a.mkv")}
            self.assertTrue(save_tree_cache(cfg_pt, t_pt))
            self.assertIsNone(load_tree_cache(cfg_px, mcfg))
            self.assertIsNone(build_tree_from_db(mcfg, dummy_db_m, {}, dummy_db_f, cfg_px))  # type: ignore[arg-type]
            t_px.scan_path = "a/" * 1300
            self.assertTrue(save_tree_cache(cfg_px, t_px))
            self.assertIsNotNone(peek_tree_cache_meta(cfg_px, "movies"))
            self.assertIsNone(peek_tree_cache_meta(cfg_pt, "movies"))
            self.assertTrue(tree_cache_naming_mismatched(cfg_pt, "movies"))
            self.assertIsNotNone(load_tree_cache(cfg_px, mcfg))
            self.assertIsNone(load_tree_cache(cfg_pt, mcfg))
            self.assertIsNone(build_tree_from_db(mcfg, dummy_db_m, {}, dummy_db_f, cfg_pt))  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
