# -*- coding: utf-8 -*-
"""PR 3 tests: conflict-group primary-slot stickiness & strict (pickcode, sha1) check when adopt_existing_strm=false."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from api115.pickcode import id_to_pickcode
from hub115.core.config import (
    DEFAULT_VIDEO_EXTS,
    AccountCfg,
    EmbyCfg,
    FilterCfg,
    HubConfig,
    MappingCfg,
    SafetyCfg,
    SubtitleCfg,
)
from hub115.core.db import FileRow
from hub115.core.naming import allocate_file_paths, build_strm_url, encode_strm_bytes, local_key
from hub115.sync.planner import OpKind, RealDiskProbe, plan_mapping
from hub115.sync.remote import RemoteFile, RemoteTree

_SHA1_A = "A" * 40
_SHA1_B = "B" * 40
_PC_1 = id_to_pickcode(2001)
_PC_2 = id_to_pickcode(2002)
_BASE_URL = "http://127.0.0.1:8098"


def _make_cfg(tmp: Path) -> HubConfig:
    root = tmp / "media"
    root.mkdir(parents=True, exist_ok=True)
    return HubConfig(
        config_path=tmp / "config.json",
        base_url=_BASE_URL,
        db_path=tmp / "data" / "hub115.db",
        log_dir=tmp / "logs",
        account=AccountCfg(cookie_path=str(tmp / "cookie.txt"), cookie_only=True),
        filters=FilterCfg(video_exts=frozenset(DEFAULT_VIDEO_EXTS)),
        subtitles=SubtitleCfg(enabled=False),
        safety=SafetyCfg(adopt_existing_strm=False),
        mappings=(MappingCfg(name="movies", cloud="1000", local_root=root, enabled=True),),
        emby=EmbyCfg(enabled=False),
    )


def _db_row(fid: str, pid: str, name: str, local_rel: str, *, pc: str = _PC_1, sha1: str = _SHA1_A, state: str = "synced") -> FileRow:
    return FileRow(
        fid=fid, mapping_id=1, parent_cid=pid, pickcode=pc, sha1=sha1, size=1024,
        name=name, ext=Path(name).suffix.lower(), rel_path=f"Shows/{name}", mtime=1_700_000_000,
        file_type="video", local_rel=local_rel, local_key=local_key(local_rel),
        local_size=100, local_mtime_ns=1_700_000_000_000_000_000, state=state, state_detail=None,
        attempts=0, first_seen_run=1, last_seen_run=1, updated_at="2026-01-01T00:00:00Z",
    )


def _rf(fid: str, pid: str, name: str, *, pc: str = _PC_1, sha1: str = _SHA1_A) -> RemoteFile:
    return RemoteFile(
        fid=fid, pid=pid, name=name, size=1024, sha1=sha1, pickcode=pc,
        mtime=1_700_000_000, dir_parts=(), ext=Path(name).suffix.lower(), kind="video",
    )


class TestPR3ConflictStickinessNoMisclaim(unittest.TestCase):
    def test_primary_slot_winner_sticky_on_ext_change_and_relist(self) -> None:
        db_files = {
            "200": _db_row("200", "10", "Movie.mkv", "Shows/Movie.strm"),
            "100": _db_row("100", "10", "Movie.mp4", "Shows/Movie - mp4.strm", pc=_PC_2, sha1=_SHA1_B),
        }

        # Case A: Winner (fid=200) changes extension .mkv -> .ts while smaller fid=50 arrives
        remote_a = {
            "50": _rf("50", "10", "Movie.avi"),
            "100": _rf("100", "10", "Movie.mp4"),
            "200": _rf("200", "10", "Movie.ts"),
        }
        alloc_a = allocate_file_paths(remote_a, {"10": "Shows"}, db_files)
        self.assertEqual(alloc_a["200"], "Shows/Movie.strm")
        self.assertEqual(alloc_a["100"], "Shows/Movie - mp4.strm")
        self.assertEqual(alloc_a["50"], "Shows/Movie - avi.strm")

        # Case B: Parent dir recreated/relisted with new cid=99 at same local dir "Shows"
        remote_b = {
            "100": _rf("100", "99", "Movie.mp4"),
            "200": _rf("200", "99", "Movie.mkv"),
        }
        alloc_b = allocate_file_paths(remote_b, {"99": "Shows"}, db_files)
        self.assertEqual(alloc_b["200"], "Shows/Movie.strm")
        self.assertEqual(alloc_b["100"], "Shows/Movie - mp4.strm")

    def test_adopt_false_verifies_hub115_strm_pickcode_and_sha1(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            mcfg = cfg.mappings[0]
            root = mcfg.local_root
            disk_strm = root / "Movie.strm"

            # Disk has Hub115 STRM for (_PC_1, _SHA1_A)
            disk_strm.write_bytes(encode_strm_bytes(build_strm_url("http://old.local:8098", _PC_1, _SHA1_A, "Movie.mkv")))

            # A) Different pickcode, same sha1 -> MUST conflict, MUST NOT claim
            rf_diff_pc = _rf("f2", "1000", "Movie.mkv", pc=_PC_2, sha1=_SHA1_A)
            tree_a = RemoteTree(mcfg, "1000", "/movies", files={"f2": rf_diff_pc}, listed_count=1, reported_count=1)
            plan_a = plan_mapping(mcfg, {}, {}, tree_a, RealDiskProbe(root), cfg, adopt_existing_strm=False)
            self.assertEqual(plan_a.stats["conflict"], 1)
            self.assertEqual(plan_a.stats["legacy"], 0)
            self.assertTrue(any(op.kind == OpKind.CONFLICT and op.reason == "strm_belongs_to_other_file" for op in plan_a.ops))
            self.assertIsNone(plan_a.metadata_sync_rows[0]["local_rel"])

            # B) Same pickcode, different sha1 -> MUST conflict, MUST NOT claim
            rf_diff_sha = _rf("f3", "1000", "Movie.mkv", pc=_PC_1, sha1=_SHA1_B)
            tree_b = RemoteTree(mcfg, "1000", "/movies", files={"f3": rf_diff_sha}, listed_count=1, reported_count=1)
            plan_b = plan_mapping(mcfg, {}, {}, tree_b, RealDiskProbe(root), cfg, adopt_existing_strm=False)
            self.assertEqual(plan_b.stats["conflict"], 1)
            self.assertEqual(plan_b.stats["legacy"], 0)
            self.assertIsNone(plan_b.metadata_sync_rows[0]["local_rel"])

            # C) Matching (pickcode, sha1) with different base_url -> cleanly kept as legacy
            rf_same = _rf("f1", "1000", "Movie.mkv", pc=_PC_1, sha1=_SHA1_A)
            tree_c = RemoteTree(mcfg, "1000", "/movies", files={"f1": rf_same}, listed_count=1, reported_count=1)
            plan_c = plan_mapping(mcfg, {}, {}, tree_c, RealDiskProbe(root), cfg, adopt_existing_strm=False)
            self.assertEqual(plan_c.stats["conflict"], 0)
            self.assertEqual(plan_c.stats["legacy"], 1)
            self.assertEqual(plan_c.metadata_sync_rows[0]["local_rel"], "Movie.strm")

            # D) Non-Hub115 third-party legacy STRM (including malformed IPv6 URL) -> cleanly kept as legacy
            for legacy_raw in (b"http://cd2.local:19798/d/movies/Movie.mkv\n", b"http://[bad/Movie.mkv\n"):
                disk_strm.write_bytes(legacy_raw)
                plan_d = plan_mapping(mcfg, {}, {}, tree_c, RealDiskProbe(root), cfg, adopt_existing_strm=False)
                self.assertEqual((plan_d.stats["conflict"], plan_d.stats["legacy"]), (0, 1))
                self.assertEqual(plan_d.metadata_sync_rows[0]["local_rel"], "Movie.strm")

            # E) Hub115 STRM whose base_url contains /d/ prefix or ends with /d (adjacent /d/d/) -> detects mismatch
            for prefixed_base in ("https://old.local/d/proxy", "https://old.local/d"):
                disk_strm.write_bytes(encode_strm_bytes(build_strm_url(prefixed_base, _PC_1, _SHA1_A, "Movie.mkv")))
                plan_e = plan_mapping(mcfg, {}, {}, tree_a, RealDiskProbe(root), cfg, adopt_existing_strm=False)
                self.assertEqual((plan_e.stats["conflict"], plan_e.stats["legacy"]), (1, 0))
                self.assertIsNone(plan_e.metadata_sync_rows[0]["local_rel"])


if __name__ == "__main__":
    unittest.main()
