# -*- coding: utf-8 -*-
"""PR 2 tests: unified delete counting (mediainfo/empty dirs/sub replace) & hard zero-delete guard."""

from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from api115.pickcode import id_to_pickcode
from hub115.core.config import (
    DEFAULT_SUBTITLE_EXTS, DEFAULT_VIDEO_EXTS, AccountCfg, EmbyCfg, FilterCfg, HubConfig, MappingCfg, SafetyCfg, SubtitleCfg,
)
from hub115.core.db import FileRow, connect, ensure_mapping_row, load_mapping_files
from hub115.core.naming import build_strm_url, encode_strm_bytes, local_key
from hub115.sync.executor import execute_plan, execute_subtitles
from hub115.sync.planner import Op, OpKind, RealDiskProbe, SyncPlan, plan_mapping
from hub115.sync.remote import RemoteFile, RemoteTree

_SHA1_A = "A" * 40
_SHA1_B = "B" * 40
_PC_1 = id_to_pickcode(1001)
_PC_2 = id_to_pickcode(1002)
_PC_3 = id_to_pickcode(1003)
_BASE_URL = "http://127.0.0.1:8098"


def _make_cfg(tmp: Path, *, max_delete_count: int = 0) -> HubConfig:
    local_root = tmp / "media"
    local_root.mkdir(parents=True, exist_ok=True)
    return HubConfig(
        config_path=tmp / "config.json",
        base_url=_BASE_URL,
        db_path=tmp / "data" / "hub115.db",
        log_dir=tmp / "logs",
        account=AccountCfg(cookie_path=str(tmp / "cookie.txt"), cookie_only=True),
        filters=FilterCfg(video_exts=frozenset(DEFAULT_VIDEO_EXTS)),
        subtitles=SubtitleCfg(enabled=True, exts=frozenset(DEFAULT_SUBTITLE_EXTS), match="same_dir"),
        safety=SafetyCfg(
            max_delete_count=max_delete_count,
            max_delete_ratio=1.0,
            prune_orphan_strm=True,
            prune_orphan_mediainfo=True,
        ),
        mappings=(MappingCfg(name="movies", cloud="1000", local_root=local_root, enabled=True),),
        emby=EmbyCfg(enabled=False),
    )


def _file_row(
    fid: str, *, name: str, rel: str, p: Path, kind: str = "video", sha1: str = _SHA1_A, pc: str = _PC_1
) -> FileRow:
    st = p.stat()
    return FileRow(
        fid=fid, mapping_id=1, parent_cid="1000", pickcode=pc, sha1=sha1, size=st.st_size,
        name=name, ext=Path(name).suffix.lower(), rel_path=name, mtime=1_700_000_000,
        file_type=kind, local_rel=rel, local_key=local_key(rel), local_size=st.st_size,
        local_mtime_ns=st.st_mtime_ns, state="synced", state_detail=None, attempts=0,
        first_seen_run=1, last_seen_run=1, updated_at="2026-01-01T00:00:00Z",
    )


def _tree(mcfg: MappingCfg, files: dict[str, RemoteFile]) -> RemoteTree:
    return RemoteTree(
        mapping=mcfg, scan_cid="1000", scan_path="/movies", dirs={}, all_descendant_cids=set(),
        files=files, unresolved_fids=set(), reported_count=len(files), listed_count=len(files), complete=True,
    )


class TestPR2ZeroDeleteGuard(unittest.TestCase):
    def test_unified_delete_count_includes_mediainfo_and_empty_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg2 = _make_cfg(tmp, max_delete_count=2)
            root = cfg2.mappings[0].local_root

            keep_p = root / "Keep.strm"
            keep_p.write_bytes(encode_strm_bytes(build_strm_url(_BASE_URL, _PC_1, _SHA1_A, "Keep.mkv")))
            gone_p = root / "Gone.strm"
            gone_p.write_bytes(encode_strm_bytes(build_strm_url(_BASE_URL, _PC_2, _SHA1_B, "Gone.mkv")))
            (root / "Gone-mediainfo.json").write_text("{}", encoding="utf-8")
            (root / "EmptyDir").mkdir()

            db_files = {
                "f1": _file_row("f1", name="Keep.mkv", rel="Keep.strm", p=keep_p, sha1=_SHA1_A, pc=_PC_1),
                "f2": _file_row("f2", name="Gone.mkv", rel="Gone.strm", p=gone_p, sha1=_SHA1_B, pc=_PC_2),
            }
            keep_rf = RemoteFile("f1", "1000", "Keep.mkv", 1024, _SHA1_A, _PC_1, 1_700_000_000, (), ".mkv", "video")
            tree = _tree(cfg2.mappings[0], {"f1": keep_rf})

            # 1 strm + 1 mediainfo + 1 empty dir = 3 > max_delete_count=2 -> held
            p_held = plan_mapping(cfg2.mappings[0], {}, db_files, tree, RealDiskProbe(root), cfg2)
            self.assertTrue(p_held.delete_held)
            self.assertTrue(p_held.tripped)
            self.assertEqual(p_held.stats["delete"], 0)
            self.assertEqual(p_held.empty_dir_candidates, [])

            # max_delete_count=3 -> allowed, stats["delete"] == 3
            cfg3 = _make_cfg(tmp, max_delete_count=3)
            p_ok = plan_mapping(cfg3.mappings[0], {}, db_files, tree, RealDiskProbe(root), cfg3)
            self.assertFalse(p_ok.delete_held)
            self.assertEqual(p_ok.stats["delete"], 3)
            self.assertEqual(p_ok.empty_dir_candidates, ["EmptyDir"])

            # Nested empty dirs A/B + deferred sub replace with max_delete_count=2: shared budget <= 2 total deletes
            cfg2s = _make_cfg(tmp / "nest", max_delete_count=2)
            r1 = cfg2s.mappings[0].local_root
            (r1 / "A" / "B").mkdir(parents=True)
            k1 = r1 / "K.strm"
            k1.write_bytes(encode_strm_bytes(build_strm_url(_BASE_URL, _PC_1, _SHA1_A, "K.mkv")))
            s_old = r1 / "K.old.srt"
            s_old.write_bytes(b"old")
            s_new_b = b"new_sub_bytes"
            rf_k1 = RemoteFile("fk", "1000", "K.mkv", 1024, _SHA1_A, _PC_1, 1_700_000_000, (), ".mkv", "video")
            rf_s1 = RemoteFile("fs1", "1000", "K.new.srt", len(s_new_b), hashlib.sha1(s_new_b).hexdigest().upper(), _PC_3, 1_700_000_100, (), ".srt", "subtitle")
            db_n = {"fk": _file_row("fk", name="K.mkv", rel="K.strm", p=k1), "fs1": _file_row("fs1", name="K.old.srt", rel="K.old.srt", p=s_old, kind="subtitle", sha1=hashlib.sha1(b"old").hexdigest().upper(), pc=_PC_3)}
            p_nest = plan_mapping(cfg2s.mappings[0], {}, db_n, _tree(cfg2s.mappings[0], {"fk": rf_k1, "fs1": rf_s1}), RealDiskProbe(r1), cfg2s)
            conn1 = connect(cfg2s.db_path, readonly=False)
            try:
                m1 = ensure_mapping_row(conn1, name="movies", cloud_cid="1000", cloud_path="/movies", local_root=str(r1), emby_root="")
                r_nest = execute_plan(p_nest, mapping_id=m1.id, run_id=1, conn=conn1, api=None, cfg=cfg2s, dry_run=False, defer_subtitles=True)
                execute_subtitles(r_nest.pending_sub_ops, mapping_cfg=cfg2s.mappings[0], mapping_id=m1.id, run_id=1, conn=conn1, api=SimpleNamespace(read_small_file=lambda *_a, **_k: s_new_b), cfg=cfg2s, res=r_nest)
            finally:
                conn1.close()
            self.assertEqual(r_nest.pruned_dirs + r_nest.stats["sub_replace_deleted"], 2)
            self.assertTrue((r1 / "A").is_dir())

    def test_executor_zero_delete_guard_blocks_all_file_and_dir_deletes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp, max_delete_count=0)
            mcfg = cfg.mappings[0]
            root = mcfg.local_root

            target_strm = root / "Victim.strm"
            target_strm.write_bytes(encode_strm_bytes(build_strm_url(_BASE_URL, _PC_1, _SHA1_A, "Victim.mkv")))
            target_mi = root / "Victim-mediainfo.json"
            target_mi.write_text("{}", encoding="utf-8")
            empty_dir = root / "EmptyDir"
            empty_dir.mkdir()
            old_dir = root / "OldDir"
            old_dir.mkdir()
            move_src = old_dir / "Moved.strm"
            move_src.write_bytes(encode_strm_bytes(build_strm_url(_BASE_URL, _PC_2, _SHA1_B, "Moved.mkv")))
            moved_rf = RemoteFile("fm", "1000", "Moved.mkv", 1024, _SHA1_B, _PC_2, 1_700_000_000, (), ".mkv", "video")

            plan = SyncPlan(
                mapping=mcfg, scan_cid="1000", scan_path="/movies", listed_count=1, reported_count=1,
                complete=True, delete_held=False,
                ops=[
                    Op(kind=OpKind.DELETE, fid="fv", file_type="video", src_rel="Victim.strm", reason="removed_from_cloud"),
                    Op(kind=OpKind.MOVE, fid="fm", file_type="video", src_rel="OldDir/Moved.strm", dst_rel="Moved.strm", remote_file=moved_rf),
                ],
                file_deletes=["fv"],
                empty_dir_candidates=["EmptyDir"],
            )

            conn = connect(cfg.db_path, readonly=False)
            try:
                mrow = ensure_mapping_row(conn, name="movies", cloud_cid="1000", cloud_path="/movies", local_root=str(root), emby_root="")
                res = execute_plan(plan, mapping_id=mrow.id, run_id=1, conn=conn, api=None, cfg=cfg, dry_run=False)
            finally:
                conn.close()

            self.assertTrue(target_strm.is_file())
            self.assertTrue(target_mi.is_file())
            self.assertTrue(empty_dir.is_dir())
            self.assertTrue(old_dir.is_dir())
            self.assertTrue((root / "Moved.strm").is_file())
            self.assertEqual(res.pruned_dirs, 0)
            self.assertTrue(res.tripped)
            self.assertTrue(res.errors)

    def test_managed_subtitle_replace_semantics(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            old_data = b"old subtitle content"
            new_data = b"brand new subtitle content"
            old_sha1 = hashlib.sha1(old_data).hexdigest().upper()
            new_sha1 = hashlib.sha1(new_data).hexdigest().upper()

            cfg0 = _make_cfg(tmp, max_delete_count=0)
            mcfg = cfg0.mappings[0]
            root = mcfg.local_root
            vid_p = root / "Show.strm"
            vid_p.write_bytes(encode_strm_bytes(build_strm_url(_BASE_URL, _PC_1, _SHA1_A, "Show.mkv")))
            old_sub = root / "Show.old.srt"
            old_sub.write_bytes(old_data)

            db_files = {
                "fv": _file_row("fv", name="Show.mkv", rel="Show.strm", p=vid_p, sha1=_SHA1_A, pc=_PC_1),
                "fs": _file_row("fs", name="Show.old.srt", rel="Show.old.srt", p=old_sub, kind="subtitle", sha1=old_sha1, pc=_PC_3),
            }
            rf_v = RemoteFile("fv", "1000", "Show.mkv", 1024, _SHA1_A, _PC_1, 1_700_000_000, (), ".mkv", "video")
            rf_s = RemoteFile("fs", "1000", "Show.new.srt", len(new_data), new_sha1, _PC_3, 1_700_000_100, (), ".srt", "subtitle")
            tree = _tree(mcfg, {"fv": rf_v, "fs": rf_s})

            # A) max_delete_count=0: skips deleting old subtitle, still fetches new subtitle
            plan0 = plan_mapping(mcfg, {}, db_files, tree, RealDiskProbe(root), cfg0)
            self.assertEqual(plan0.stats["delete"], 0)
            self.assertFalse(any(op.kind == OpKind.DELETE for op in plan0.ops))
            self.assertTrue(any(op.kind == OpKind.SUB_FETCH and op.dst_rel == "Show.new.srt" for op in plan0.ops))

            # B) max_delete_count=5: counts in stats["delete"], keeps old if SUB_FETCH fails, deletes old after SUB_FETCH succeeds
            cfg5 = _make_cfg(tmp, max_delete_count=5)
            plan5 = plan_mapping(mcfg, {}, db_files, tree, RealDiskProbe(root), cfg5)
            self.assertEqual(plan5.stats["delete"], 1)
            self.assertTrue(any(op.kind == OpKind.DELETE and op.reason == "subtitle_replaced_at_new_path" for op in plan5.ops))

            conn = connect(cfg5.db_path, readonly=False)
            try:
                mrow = ensure_mapping_row(conn, name="movies", cloud_cid="1000", cloud_path="/movies", local_root=str(root), emby_root="")
                fail_api = SimpleNamespace(read_small_file=lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("net err")))
                res_fail = execute_plan(plan5, mapping_id=mrow.id, run_id=1, conn=conn, api=fail_api, cfg=cfg5, dry_run=False)
                self.assertTrue(res_fail.errors)
                self.assertTrue(old_sub.is_file())
                self.assertFalse((root / "Show.new.srt").exists())

                ok_api = SimpleNamespace(read_small_file=lambda *_a, **_k: new_data)
                # Real retry re-plans from DB (where prev.state == "error") and cleans old_sub after success
                db_retry = load_mapping_files(conn, mrow.id)
                plan_retry = plan_mapping(mcfg, {}, db_retry, tree, RealDiskProbe(root), cfg5)
                res_ok = execute_plan(plan_retry, mapping_id=mrow.id, run_id=2, conn=conn, api=ok_api, cfg=cfg5, dry_run=False)
                self.assertEqual(res_ok.errors, [])
                self.assertTrue((root / "Show.new.srt").is_file())
                self.assertEqual((root / "Show.new.srt").read_bytes(), new_data)
                self.assertFalse(old_sub.exists())

                # C) Another subtitle taking over old path in same run must not be scheduled for deletion
                sub_b_data = b"sub B reusing old path"
                rf_sb = RemoteFile("fsb", "1000", "Show.new.srt", len(sub_b_data), hashlib.sha1(sub_b_data).hexdigest().upper(), _PC_2, 1_700_000_200, (), ".srt", "subtitle")
                rf_sa2 = RemoteFile("fs", "1000", "Show.v3.srt", len(old_data), old_sha1, _PC_3, 1_700_000_200, (), ".srt", "subtitle")
                tree_reuse = _tree(mcfg, {"fv": rf_v, "fs": rf_sa2, "fsb": rf_sb})
                plan_reuse = plan_mapping(mcfg, {}, load_mapping_files(conn, mrow.id), tree_reuse, RealDiskProbe(root), cfg5)
                self.assertFalse(any(op.kind == OpKind.DELETE and op.src_rel == "Show.new.srt" for op in plan_reuse.ops))
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
