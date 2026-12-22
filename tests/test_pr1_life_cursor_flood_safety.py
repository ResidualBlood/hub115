# -*- coding: utf-8 -*-
"""PR 1 tests: anchored life cursor, flood truncation safety, pre-fetch watermark & tree_cache UID binding."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from api115.life import LifeEvent, LifeFetchResult
from hub115.core.config import (
    DEFAULT_VIDEO_EXTS, AccountCfg, EmbyCfg, FilterCfg, HubConfig, LifeCfg, MappingCfg, SafetyCfg, SubtitleCfg,
)
from hub115.core.db import connect, life_get_state, life_journal_insert, life_set_state
from hub115.core.locks import AccountLockBusyError
from hub115.sync import run_sync
from hub115.sync.executor import ExecResult
from hub115.sync.life import LifeEngine
from hub115.sync.lifeapply import TreeIndex
from hub115.sync.remote import RemoteFile, RemoteTree, load_tree_cache, peek_tree_cache_meta
from hub115.web.life_runner import LifeRunner

_SHA1_A = "A" * 40


def _get_st(db_path: Path) -> dict[str, object]:
    conn = connect(db_path, readonly=True)
    try:
        return life_get_state(conn)
    finally:
        conn.close()


def _set_st(db_path: Path, **kw: object) -> None:
    conn = connect(db_path, readonly=False)
    try:
        life_set_state(conn, **kw)
    finally:
        conn.close()


def _make_cfg(tmp: Path, *, uid: str = "11111", auto_full: bool = False) -> HubConfig:
    cookie_path = tmp / f"cookie_{uid}.txt"
    cookie_path.write_text(f"UID={uid}_A1_1700000000; CID=abc; SEID=def\n", encoding="utf-8")
    local_root = tmp / "media"
    local_root.mkdir(parents=True, exist_ok=True)
    return HubConfig(
        config_path=tmp / "config.json", base_url="http://127.0.0.1:8098",
        db_path=tmp / "data" / "hub115.db", log_dir=tmp / "logs",
        account=AccountCfg(cookie_path=str(cookie_path), cookie_only=True),
        filters=FilterCfg(video_exts=frozenset(DEFAULT_VIDEO_EXTS)),
        subtitles=SubtitleCfg(enabled=False), safety=SafetyCfg(),
        mappings=(MappingCfg(name="movies", cloud="1000", local_root=local_root, enabled=True),),
        emby=EmbyCfg(enabled=False), life=LifeCfg(enabled=True, auto_full=auto_full),
    )


def _make_tree(mcfg: MappingCfg, *, snapshot_at: int = 1_700_000_000, life_cursor: int = 0) -> RemoteTree:
    return RemoteTree(
        mapping=mcfg, scan_cid="1000", scan_path="/movies", dirs={}, all_descendant_cids=set(),
        files={}, unresolved_fids=set(), reported_count=0, listed_count=0, complete=True,
        snapshot_at=snapshot_at, life_cursor=life_cursor,
    )


class _DummySession:
    def __init__(self, api: object) -> None:
        self.api, self.gate = api, SimpleNamespace(call_count=1, summary_line=lambda: "api_calls=1")
    def __enter__(self) -> "_DummySession": return self
    def __exit__(self, *_args: object) -> bool: return False


class TestPR1LifeCursorFloodSafety(unittest.TestCase):
    def test_anchored_cursor_not_skipped_by_snapshot_skew(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            mcfg = cfg.mappings[0]

            anchored = _make_tree(mcfg, snapshot_at=1_700_000_000, life_cursor=100)
            idx = TreeIndex({"movies": anchored}, cfg)

            ev_new = LifeEvent(
                id=101, type=2, file_id="f1", parent_id="1000", name="OldMtime.mkv",
                sha1=_SHA1_A, size=1024, pickcode="a1234567890", update_time=1_699_000_000, is_dir_hint=False,
            )
            self.assertEqual(idx.apply_event(ev_new).state, "applied")
            self.assertIn("f1", anchored.files)

            ev_old_id = LifeEvent(
                id=99, type=2, file_id="f2", parent_id="1000", name="Seen.mkv",
                sha1=_SHA1_A, size=1024, pickcode="b1234567890", update_time=1_700_000_500, is_dir_hint=False,
            )
            out_old = idx.apply_event(ev_old_id)
            self.assertEqual((out_old.state, out_old.action), ("ignored", "skip_snapshot"))
            self.assertNotIn("f2", anchored.files)

            unanchored = _make_tree(mcfg, snapshot_at=1_700_000_000, life_cursor=0)
            out0 = TreeIndex({"movies": unanchored}, cfg).apply_event(ev_new)
            self.assertEqual((out0.state, out0.action), ("ignored", "skip_snapshot"))

    def test_flood_truncation_preserves_cursor_and_returns_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td), uid="11111", auto_full=False)
            _set_st(cfg.db_path, uid="11111", poll_id=50, poll_time=1_700_000_000, applied_id=50, status="idle", needs_full=0)

            flood_res = LifeFetchResult(
                events=[], max_id=999, max_time=1_700_009_999, pages=20, raw_count=2000, truncated=True, channel="app",
            )
            api = SimpleNamespace(iter_life_events=lambda **_kw: flood_res)
            with patch("hub115.sync.life.SyncSession", side_effect=lambda *_a, **_k: _DummySession(api)):
                rep = LifeEngine(cfg).tick()

            self.assertEqual((rep.status, rep.exit_code, rep.needs_full), ("flood", 5, True))
            st = _get_st(cfg.db_path)
            self.assertEqual((st["status"], st["needs_full"], st["poll_id"], st["applied_id"]), ("flood", 1, 50, 50))

            with patch("hub115.sync.life.SyncSession", side_effect=AssertionError("must not poll while in flood")):
                rep2 = LifeEngine(cfg).tick(force=False)
            self.assertEqual((rep2.status, rep2.exit_code), ("flood", 5))

    def test_prefetch_watermark_and_cache_uid_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp, uid="11111", auto_full=False)
            _set_st(cfg.db_path, uid="11111", poll_id=50, poll_time=1_700_000_000, applied_id=50, status="flood", needs_full=1)

            call_order: list[str] = []

            def _latest_life_event(**_kw: object) -> tuple[int, int]:
                call_order.append("watermark")
                return 500, 1_700_000_500

            def _fake_load_remote_tree(_api: object, mcfg: MappingCfg, _cfg: HubConfig, **kw: object) -> RemoteTree:
                call_order.append("load_tree")
                t = _make_tree(mcfg, snapshot_at=1_700_000_501, life_cursor=int(kw.get("life_cursor") or 0))
                t.uid = "11111"
                t.files["f1"] = RemoteFile(
                    fid="f1", pid="1000", name="Film.mkv", size=2048, sha1=_SHA1_A,
                    pickcode="a1234567890", mtime=1_700_000_400, dir_parts=(), ext=".mkv", kind="video",
                )
                t.listed_count = t.reported_count = 1
                return t

            api = SimpleNamespace(latest_life_event=_latest_life_event)
            with patch("hub115.sync.SyncSession", side_effect=lambda *_a, **_k: _DummySession(api)), \
                 patch("hub115.sync.load_remote_tree", side_effect=_fake_load_remote_tree):
                rep = run_sync(cfg, apply=True, force_refresh=True, no_emby=True, no_subs=True)

            self.assertEqual(rep.exit_code, 0)
            self.assertEqual(call_order, ["watermark", "load_tree"])

            meta_ok = peek_tree_cache_meta(cfg, "movies")
            self.assertIsNotNone(meta_ok)
            assert meta_ok is not None
            self.assertEqual((meta_ok["uid"], meta_ok["life_cursor"]), ("11111", 500))

            loaded_ok = load_tree_cache(cfg, cfg.mappings[0])
            self.assertIsNotNone(loaded_ok)
            assert loaded_ok is not None
            self.assertEqual((loaded_ok[0].uid, loaded_ok[0].life_cursor), ("11111", 500))

            st = _get_st(cfg.db_path)
            self.assertEqual((st["status"], st["needs_full"], st["poll_id"], st["applied_id"]), ("idle", 0, 500, 500))

            # Switch account UID while old account is in flood/backoff:
            # 1) failed re-anchor must keep old flood intact; 2) LifeRunner skips old backoff; 3) new tick re-anchors
            conn = connect(cfg.db_path, readonly=False)
            try:
                old_ev = LifeEvent(id=400, type=2, file_id="f_old", parent_id="1000", name="OldAcc.mkv", sha1=_SHA1_A, size=2048, pickcode="a1234567890", update_time=1_700_000_400, is_dir_hint=False)
                life_journal_insert(conn, [old_ev], poll_id=500, poll_time=1_700_000_500, state_override="applied")
                life_set_state(conn, status="flood", needs_full=1, next_poll_at=int(time.time()) + 900)
            finally:
                conn.close()
            cfg_other = _make_cfg(tmp, uid="22222", auto_full=False)
            self.assertIsNone(peek_tree_cache_meta(cfg_other, "movies"))
            self.assertIsNone(load_tree_cache(cfg_other, cfg_other.mappings[0]))
            empty_fetch = LifeFetchResult(events=[], max_id=10, max_time=1_700_000_010, pages=1, raw_count=0, truncated=False, channel="app")
            api2 = SimpleNamespace(latest_life_event=lambda **_k: (10, 1_700_000_010), ensure_life_recording=lambda: None, iter_life_events=lambda **_k: empty_fetch)
            def _new_acc_tree(_api: object, mcfg: MappingCfg, _cfg: HubConfig, **kw: object) -> RemoteTree:
                t = _make_tree(mcfg, snapshot_at=1_700_000_011, life_cursor=int(kw.get("life_cursor") or 0))
                t.uid = "22222"
                return t
            with patch("hub115.sync.SyncSession", side_effect=lambda *_a, **_k: _DummySession(api2)), patch("hub115.sync.load_remote_tree", side_effect=_new_acc_tree):
                run_sync(cfg_other, apply=True, force_refresh=False, no_emby=True, no_subs=True)
            loaded_new = load_tree_cache(cfg_other, cfg_other.mappings[0])
            self.assertIsNotNone(loaded_new)
            assert loaded_new is not None
            self.assertEqual((loaded_new[0].uid, loaded_new[0].life_cursor), ("22222", 10))
            self.assertNotIn("f_old", loaded_new[0].files)
            # Re-anchor busy on new UID must NOT overwrite old account's flood state
            with patch.object(LifeEngine, "_anchor_conn", side_effect=AccountLockBusyError("busy")):
                self.assertEqual(LifeEngine(cfg_other).tick(force=False).exit_code, 75)
            with patch("hub115.sync.life.SyncSession", side_effect=AssertionError("old flood must not poll")):
                self.assertEqual(LifeEngine(cfg).tick(force=False).status, "flood")
            # LifeRunner must skip old account's 900s backoff after UID switch
            ran_once: list[bool] = []
            runner = LifeRunner(lambda: cfg_other, SimpleNamespace(busy=False), tmp)
            runner._wait = lambda _s: None
            runner._run_once = lambda *_a, **_k: (ran_once.append(True), runner._stop.set())
            runner._loop()
            self.assertEqual(ran_once, [True])
            with patch("hub115.sync.life.SyncSession", side_effect=lambda *_a, **_k: _DummySession(api2)):
                self.assertEqual(LifeEngine(cfg_other).tick(force=False).status, "idle")

    def test_auto_anchor_uses_cache_cursor_and_flood_keeps_state_on_save_fail(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp, uid="11111", auto_full=False)
            _set_st(cfg.db_path, uid="11111", poll_id=50, poll_time=1_700_000_000, applied_id=50, status="flood", needs_full=1)

            api = SimpleNamespace(latest_life_event=lambda **_k: (500, 1_700_000_500), ensure_life_recording=lambda: None)
            def _fake_tree(_api: object, mcfg: MappingCfg, _cfg: HubConfig, **kw: object) -> RemoteTree:
                t = _make_tree(mcfg, snapshot_at=0, life_cursor=int(kw.get("life_cursor") or 0))
                t.uid = "11111"
                return t

            # STRM phase failure -> must NOT clear flood
            core_exec = ExecResult(mapping_name="movies", dry_run=False, errors=["strm write failed"])
            with (
                patch("hub115.sync.SyncSession", side_effect=lambda *_a, **_k: _DummySession(api)),
                patch("hub115.sync.load_remote_tree", side_effect=_fake_tree),
                patch("hub115.sync.execute_plan", return_value=core_exec),
            ):
                rep_core = run_sync(cfg, apply=True, force_refresh=True, no_emby=True, no_subs=True)
            self.assertEqual(rep_core.exit_code, 4)
            st = _get_st(cfg.db_path)
            self.assertEqual((st["status"], st["needs_full"], st["poll_id"], st["applied_id"]), ("flood", 1, 50, 50))

            # Deferred subtitle failure after STRM phase is isolated -> partial run, but flood is cleared
            def _fail_subs(*_a: object, **kw: object) -> list[object]:
                kw["res"].errors.append("sub download failed")
                return []
            sub_exec = ExecResult(mapping_name="movies", dry_run=False, errors=[], pending_sub_ops=[SimpleNamespace()])
            with (
                patch("hub115.sync.SyncSession", side_effect=lambda *_a, **_k: _DummySession(api)),
                patch("hub115.sync.load_remote_tree", side_effect=_fake_tree),
                patch("hub115.sync.execute_plan", return_value=sub_exec),
                patch("hub115.sync.execute_subtitles", side_effect=_fail_subs),
            ):
                rep_fail = run_sync(cfg, apply=True, force_refresh=True, no_emby=True, no_subs=True)
            self.assertEqual(rep_fail.exit_code, 4)
            st = _get_st(cfg.db_path)
            self.assertEqual((st["status"], st["needs_full"], st["poll_id"], st["applied_id"]), ("idle", 0, 500, 500))

            # Auto anchor with snapshot_at=0 & cached life_cursor=500 must anchor by poll_id=500
            with patch("hub115.sync.SyncSession", side_effect=lambda *_a, **_k: _DummySession(api)), patch("hub115.sync.load_remote_tree", side_effect=_fake_tree):
                run_sync(cfg, apply=True, force_refresh=True, no_emby=True, no_subs=True)
            with patch("hub115.sync.life.SyncSession", side_effect=lambda *_a, **_k: _DummySession(api)):
                res = LifeEngine(cfg).anchor(mode="auto")
            self.assertEqual((res["mode"], res["poll_id"]), ("backfill", 500))


if __name__ == "__main__":
    unittest.main()
