# -*- coding: utf-8 -*-
"""PR 7 tests: delete_held guards, pull meta persistence, candidate tree & barrier guards, --no-subs safety."""

from __future__ import annotations

import contextlib, gzip, json, tempfile, unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from api115.life import LifeEvent
from api115.pickcode import id_to_pickcode
from hub115.core import db as db_mod
from hub115.core.config import (
    DEFAULT_SUBTITLE_EXTS, DEFAULT_VIDEO_EXTS, AccountCfg, EmbyCfg, FilterCfg,
    HubConfig, LifeCfg, MappingCfg, SafetyCfg, SubtitleCfg,
)
from hub115.core.db import (
    apply_file_changes, connect, create_sync_run, ensure_mapping_row, fs_ops_add,
    life_get_state, life_journal_insert, life_set_state, load_mapping_row,
    mapping_set_life_cursor, pull_due, pull_enqueue, pull_store_payload, utc_now_iso,
)
from hub115.drive.linkage import apply_pending_fs_ops
from hub115.sync import _mapping_has_local_baseline, run_sync
from hub115.sync.life import LifeEngine, LifeTickReport
from hub115.sync.remote import RemoteFile, RemoteTree, load_tree_cache, save_tree_cache

_SHA1 = "A" * 40


def _make_cfg(tmp: Path, *, mappings: tuple[MappingCfg, ...] | None = None, max_del: int = 1, subs: bool = False) -> HubConfig:
    tmp.mkdir(parents=True, exist_ok=True)
    cookie = tmp / "cookie.txt"
    cookie.write_text("UID=11111_A1_1700000000; CID=abc; SEID=def\n", encoding="utf-8")
    if mappings is None:
        lr = tmp / "media" / "movies"; lr.mkdir(parents=True, exist_ok=True)
        mappings = (MappingCfg(name="movies", cloud="1000", local_root=lr, enabled=True),)
    return HubConfig(
        config_path=tmp / "config.json", base_url="http://127.0.0.1:8098",
        db_path=tmp / "data" / "hub115.db", log_dir=tmp / "logs",
        account=AccountCfg(cookie_path=str(cookie), cookie_only=True),
        filters=FilterCfg(video_exts=frozenset(DEFAULT_VIDEO_EXTS)),
        subtitles=SubtitleCfg(enabled=subs, exts=frozenset(DEFAULT_SUBTITLE_EXTS)),
        safety=SafetyCfg(max_delete_count=max_del, max_delete_ratio=1.0),
        mappings=mappings, emby=EmbyCfg(enabled=False), life=LifeCfg(enabled=True, budget_per_tick=10),
    )


def _pc(fid: str) -> str:
    return id_to_pickcode(sum((i + 1) * ord(c) for i, c in enumerate(fid)), prefix="a")
def _rf(fid: str, pid: str, name: str, kind: str = "video") -> RemoteFile:
    ext = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return RemoteFile(fid=fid, pid=pid, name=name, size=1024, sha1=_SHA1, pickcode=_pc(fid),
                      mtime=1_700_000_000, dir_parts=(), ext=ext, kind=kind)  # type: ignore[arg-type]
def _ev(eid: int, etype: int, fid: str, pid: str, name: str) -> LifeEvent:
    return LifeEvent(id=eid, type=etype, file_id=fid, parent_id=pid, name=name, sha1=_SHA1,
                     size=1024, pickcode=_pc(fid), update_time=1_700_000_000 + eid, is_dir_hint=False)


def _seed(cfg: HubConfig, mcfg: MappingCfg, files: dict[str, RemoteFile], *, cid: str = "1000", cur: int = 100, subs_ok: bool = True) -> None:
    conn = connect(cfg.db_path, readonly=False)
    try:
        mid = ensure_mapping_row(conn, name=mcfg.name, cloud_cid=cid, cloud_path=f"/{mcfg.name}", local_root=str(mcfg.local_root), emby_root=mcfg.emby_root).id
        rid = create_sync_run(conn, [mcfg.name], trigger="test")
        mapping_set_life_cursor(conn, mcfg.name, cur)
        now_iso, rows = utc_now_iso(), []
        for rf in files.values():
            rel = f"{rf.name}.strm" if rf.kind == "video" else rf.name
            p = mcfg.local_root / rel; p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("http://127.0.0.1:8098/stub\n", encoding="utf-8")
            rows.append(dict(
                fid=rf.fid, mapping_id=mid, parent_cid=rf.pid, pickcode=rf.pickcode, sha1=rf.sha1,
                size=rf.size, name=rf.name, ext=rf.ext, rel_path=rf.name, mtime=rf.mtime,
                file_type=rf.kind, local_rel=rel, local_key=rel.lower(), local_size=p.stat().st_size,
                local_mtime_ns=p.stat().st_mtime_ns, state="synced", state_detail=None, attempts=0,
                first_seen_run=rid, last_seen_run=rid, updated_at=now_iso,
            ))
        apply_file_changes(conn, mapping_id=mid, deletes=(), upserts=rows)
        life_set_state(conn, uid="11111", poll_id=cur, applied_id=cur, status="idle")
    finally:
        conn.close()
    tree = RemoteTree(
        mapping=mcfg, scan_cid=cid, scan_path=f"/{mcfg.name}", dirs={}, all_descendant_cids=set(),
        files=dict(files), unresolved_fids=set(), reported_count=len(files), listed_count=len(files),
        complete=True, snapshot_at=1_700_000_000, life_cursor=cur, subs_complete=subs_ok,
    )
    assert save_tree_cache(cfg, tree)


class TestPR7LifeConsistencyGuards(unittest.TestCase):
    def test_delete_held_preserves_tree_cache_and_cursors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td), max_del=1); mcfg = cfg.mappings[0]
            _seed(cfg, mcfg, {"f1": _rf("f1", "1000", "A.mkv"), "f2": _rf("f2", "1000", "B.mkv")}, cur=100)
            conn = connect(cfg.db_path, readonly=False)
            try:
                life_journal_insert(conn, [_ev(101, 22, "f1", "1000", "A.mkv"), _ev(102, 22, "f2", "1000", "B.mkv")], poll_id=102, poll_time=1_700_000_102)
                _, _, tripped, _ = LifeEngine(cfg)._apply_under_write_lock(conn, list(cfg.mappings), LifeTickReport())
                self.assertTrue(tripped)
                st, row_m = life_get_state(conn), load_mapping_row(conn, "movies")
                assert row_m is not None
                self.assertEqual((st["status"], st["applied_id"], row_m.tree_life_id, row_m.life_flag), ("tripped", 100, 100, "held"))
                hit = load_tree_cache(cfg, mcfg); assert hit is not None
                self.assertEqual((set(hit[0].files), hit[0].life_cursor), ({"f1", "f2"}, 100))
                fs_ops_add(conn, op="delete", uid="11111", payload={"items": [
                    {"fid": "f1", "pid": "1000", "name": "A.mkv", "is_dir": False},
                    {"fid": "f2", "pid": "1000", "name": "B.mkv", "is_dir": False},
                ]})
            finally:
                conn.close()
            self.assertEqual(apply_pending_fs_ops(cfg)["held"], 1)
            hit2 = load_tree_cache(cfg, mcfg); assert hit2 is not None
            self.assertEqual(set(hit2[0].files), {"f1", "f2"})

    def test_unknown_parent_persists_meta_and_legacy_db_migration(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td), max_del=50); mcfg = cfg.mappings[0]
            _seed(cfg, mcfg, {"f0": _rf("f0", "1000", "Base.mkv")}, cur=100)
            conn = connect(cfg.db_path, readonly=False)
            try:
                life_journal_insert(conn, [_ev(101, 2, "f9", "2002", "New.mkv")], poll_id=101, poll_time=1_700_000_200)
                sess = SimpleNamespace(api=SimpleNamespace(ensure_open_client=lambda: None), gate=SimpleNamespace(call_count=1))
                def _anc(_pid: str) -> list[tuple[str, str]]:
                    sess.gate.call_count = 10
                    return [("1000", "movies"), ("2001", "Season1"), ("2002", "Ep")]
                sess.api.get_dir_ancestors = _anc
                self.assertEqual(LifeEngine(cfg)._probe_unknown_parents(conn, sess, 1_700_000_200)[:2], (1, 0))
                due = pull_due(conn)
                self.assertEqual((len(due), due[0].get("mapping_name")), (1, "movies"))
                payload = {
                    "kind": "subtree", "root_cid": "2001", "pulled_at": 1_700_000_300,
                    "dirs": [{"cid": "2002", "pid": "2001", "name": "Ep"}],
                    "files": [{"fid": "f9", "pid": "2002", "name": "New.mkv", "size": 2048, "sha1": _SHA1, "pickcode": _pc("f9"), "mtime": 1_700_000_200}],
                }
                pull_store_payload(conn, "2001", gzip.compress(json.dumps(payload).encode()), pulled_at=1_700_000_300)
                rep = LifeTickReport()
                LifeEngine(cfg)._apply_under_write_lock(conn, list(cfg.mappings), rep)
                self.assertEqual(rep.pulls_merged, 1)
                self.assertTrue((mcfg.local_root / "Season1" / "Ep" / "New.strm").is_file())
                old_mid = ensure_mapping_row(conn, name="renamed_map", cloud_cid="99900", cloud_path="/old", local_root=str(Path(td) / "old"), emby_root="").id
                conn.execute("INSERT INTO master_dirs(cid,mapping_id,parent_cid,name,rel_path,local_rel,local_key,last_seen_run) VALUES('99999',?,'99900','Old','Old','Old','old',1)", (old_mid,))
                pull_enqueue(conn, "99999", kind="subtree", reason="unknown_parent", mapping_name="renamed_map")
                pull_store_payload(conn, "99999", gzip.compress(json.dumps({"kind": "subtree", "root_cid": "99999", "mapping_name": "renamed_map", "dirs": [], "files": []}).encode()), pulled_at=1_700_000_400)
                LifeEngine(cfg)._apply_under_write_lock(conn, list(cfg.mappings), LifeTickReport())
                self.assertEqual((conn.execute("SELECT state FROM life_pending_pull WHERE cid = '99999'").fetchone()["state"], int(life_get_state(conn)["needs_full"])), ("dead", 1))
            finally:
                conn.close()
            leg = Path(td) / "legacy.db"
            c0 = connect(leg, readonly=False)
            c0.execute("ALTER TABLE life_pending_pull DROP COLUMN mapping_name")
            c0.execute("ALTER TABLE life_pending_pull DROP COLUMN ancestors_json")
            c0.close(); db_mod._VERIFIED_DB_KEYS.clear(); db_mod._VERIFIED_RO_DB_KEYS.clear()
            connect(leg, readonly=True).close()
            cw = connect(leg, readonly=False)
            try:
                pull_enqueue(cw, "777", mapping_name="movies", ancestors_json='[["777","D"]]')
                self.assertEqual(pull_due(cw)[0]["mapping_name"], "movies")
            finally:
                cw.close()

    def test_missing_candidate_tree_and_failed_save_preserve_events_and_pulls(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            m1 = MappingCfg(name="movies", cloud="1000", local_root=base / "m1", enabled=True)
            m2 = MappingCfg(name="shows", cloud="2000", local_root=base / "m2", enabled=True)
            m1.local_root.mkdir(parents=True); m2.local_root.mkdir(parents=True)
            cfg = _make_cfg(base, mappings=(m1, m2), max_del=50)
            _seed(cfg, m1, {"f1": _rf("f1", "1000", "A.mkv")}, cid="1000", cur=100)
            conn = connect(cfg.db_path, readonly=False)
            try:
                ensure_mapping_row(conn, name="shows", cloud_cid="2000", cloud_path="/shows", local_root=str(m2.local_root), emby_root="")
                life_journal_insert(conn, [_ev(101, 2, "f2", "2000", "S01E01.mkv")], poll_id=101, poll_time=1_700_000_200)
                pull_enqueue(conn, "3000", kind="relist", reason="test")
                pull_store_payload(conn, "3000", gzip.compress(json.dumps({"kind": "relist", "root_cid": "3000", "dirs": [], "files": []}).encode()), pulled_at=1_700_000_200)
                _, _, _, partial = LifeEngine(cfg)._apply_under_write_lock(conn, list(cfg.mappings), LifeTickReport())
                st = life_get_state(conn)
                self.assertEqual((partial, int(st["needs_full"]), int(st["applied_id"])), (True, 1, 100))
                self.assertEqual(conn.execute("SELECT state FROM life_events WHERE id = 101").fetchone()["state"], "new")
                self.assertIsNotNone(conn.execute("SELECT cid FROM life_pending_pull WHERE cid = '3000'").fetchone())
                conn.execute("DELETE FROM life_events"); conn.execute("DELETE FROM life_pending_pull")
                pull_enqueue(conn, "1000", kind="relist", reason="test")
                rel = {"kind": "relist", "root_cid": "1000", "dirs": [], "files": [{"fid": "f1", "pid": "1000", "name": "A.mkv", "size": 1024, "sha1": _SHA1, "pickcode": _pc("f1"), "mtime": 1_700_000_000}]}
                pull_store_payload(conn, "1000", gzip.compress(json.dumps(rel).encode()), pulled_at=1_700_000_250)
                with patch("hub115.sync.life.save_tree_cache", return_value=False):
                    LifeEngine(cfg)._apply_under_write_lock(conn, [m1], LifeTickReport())
                self.assertIsNotNone(conn.execute("SELECT cid FROM life_pending_pull WHERE cid = '1000'").fetchone())
            finally:
                conn.close()

    def test_deferred_probe_pids_global_barrier(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td), max_del=50)
            _seed(cfg, cfg.mappings[0], {"f0": _rf("f0", "1000", "Base.mkv")}, cur=99)
            conn = connect(cfg.db_path, readonly=False)
            try:
                life_journal_insert(
                    conn,
                    [_ev(100, 2, "f1", "1000", "Before.mkv"), _ev(101, 2, "f2", "9001", "Def.mkv"),
                     _ev(102, 22, "f2", "9001", "Def.mkv"), _ev(103, 2, "f3", "1000", "After.mkv")],
                    poll_id=103, poll_time=1_700_000_103,
                )
                LifeEngine(cfg)._apply_under_write_lock(conn, list(cfg.mappings), LifeTickReport(), deferred_probe_pids={"9001"})
                rows = {r["id"]: r["state"] for r in conn.execute("SELECT id, state FROM life_events").fetchall()}
                self.assertEqual((rows, int(life_get_state(conn)["applied_id"])), ({100: "applied", 101: "new", 102: "new", 103: "new"}, 100))
            finally:
                conn.close()

    def test_no_subs_does_not_pollute_tree_cache_and_marks_stale_on_force_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td), max_del=50, subs=True); mcfg = cfg.mappings[0]
            files = {"f1": _rf("f1", "1000", "Movie.mkv", "video"), "s1": _rf("s1", "1000", "Movie.srt", "subtitle")}
            _seed(cfg, mcfg, files, cur=100, subs_ok=True)
            conn = connect(cfg.db_path, readonly=False); life_set_state(conn, applied_id=101); conn.close()
            run_sync(cfg, apply=True, no_subs=True, no_emby=True)
            hit = load_tree_cache(cfg, mcfg, include_subtitles=True); assert hit is not None
            self.assertTrue(hit[0].subs_complete and "s1" in hit[0].files)
            fresh = RemoteTree(
                mapping=mcfg, scan_cid="1000", scan_path="/movies", dirs={}, all_descendant_cids=set(),
                files={"f1": files["f1"], "f2": _rf("f2", "1000", "Added.mkv", "video")},
                unresolved_fids=set(), reported_count=2, listed_count=2, complete=True,
                snapshot_at=1_700_000_000, life_cursor=101, subs_complete=False,
            )
            sess = SimpleNamespace(api=object(), gate=SimpleNamespace(call_count=1, summary_line=lambda: "ok"))
            with patch("hub115.sync.SyncSession", return_value=contextlib.nullcontext(sess)), patch("hub115.sync.load_remote_tree", return_value=fresh):
                with patch("hub115.sync.save_tree_cache", return_value=False):
                    self.assertEqual(run_sync(cfg, apply=True, force_refresh=True, no_subs=False, no_emby=True).exit_code, 4)
                with patch("hub115.sync._mapping_has_local_baseline", return_value=True):
                    r_race = run_sync(cfg, apply=True, no_emby=True)
                self.assertEqual((r_race.exit_code, r_race.mappings[0].aborted, (mcfg.local_root / "Added.strm").is_file()), (3, True, True))
                conn_a = connect(cfg.db_path, readonly=False)
                try:
                    life_set_state(conn_a, uid="", poll_id=0, poll_time=0)
                    sa = SimpleNamespace(api=SimpleNamespace(latest_life_event=lambda **_k: (105, 1_700_000_500), ensure_life_recording=lambda: None), gate=SimpleNamespace(call_count=1))
                    with patch("hub115.sync.life.SyncSession", return_value=contextlib.nullcontext(sa)):
                        self.assertEqual((LifeEngine(cfg)._anchor_conn(conn_a, mode="auto")["mode"], int(life_get_state(conn_a)["needs_full"])), ("now", 1))
                    rm1 = load_mapping_row(conn_a, "movies"); assert rm1 is not None
                    self.assertEqual((rm1.life_flag, _mapping_has_local_baseline(conn_a, cfg, mcfg)), ("cache_stale", False))
                finally:
                    conn_a.close()
                cfg_h = _make_cfg(Path(td) / "held_case", max_del=1, subs=True); mh = cfg_h.mappings[0]
                _seed(cfg_h, mh, {"f0": _rf("f0", "1000", "K.mkv"), "f1": _rf("f1", "1000", "A.mkv"), "f2": _rf("f2", "1000", "B.mkv")}, cur=100, subs_ok=True)
                fresh_h = RemoteTree(
                    mapping=mh, scan_cid="1000", scan_path="/movies", dirs={}, all_descendant_cids=set(),
                    files={"f0": _rf("f0", "1000", "K.mkv"), "f3": _rf("f3", "1000", "NewC.mkv")},
                    unresolved_fids=set(), reported_count=2, listed_count=2, complete=True,
                    snapshot_at=1_700_000_000, life_cursor=100, subs_complete=False,
                )
                with patch("hub115.sync.load_remote_tree", return_value=fresh_h):
                    run_sync(cfg_h, apply=True, force_refresh=True, no_subs=True, no_emby=True)
                    conn_h = connect(cfg_h.db_path, readonly=True)
                    try:
                        rmh = load_mapping_row(conn_h, "movies"); assert rmh is not None
                        self.assertEqual((rmh.life_flag, int(life_get_state(conn_h)["needs_full"]), _mapping_has_local_baseline(conn_h, cfg_h, mh)), ("held", 1, False))
                    finally:
                        conn_h.close()
                    r_next = run_sync(cfg_h, apply=False, no_emby=True)
                    self.assertNotIn("f3", [op.fid for op in r_next.mappings[0].plan.ops if op.kind.value == "delete"])  # type: ignore[union-attr]
                # (c) First-time Life auto->now anchor + outside-event tick must NOT advance held mapping cursor or cache
                conn_h2 = connect(cfg_h.db_path, readonly=False)
                try:
                    mapping_set_life_cursor(conn_h2, "movies", 0, life_flag="held")
                    life_set_state(conn_h2, uid="", poll_id=0, poll_time=0, applied_id=0, needs_full=1)
                    sh = SimpleNamespace(api=SimpleNamespace(latest_life_event=lambda **_k: (105, 1_700_000_500), ensure_life_recording=lambda: None), gate=SimpleNamespace(call_count=1))
                    with patch("hub115.sync.life.SyncSession", return_value=contextlib.nullcontext(sh)):
                        self.assertEqual(LifeEngine(cfg_h)._anchor_conn(conn_h2, mode="auto")["mode"], "now")
                    life_journal_insert(conn_h2, [_ev(106, 2, "fout", "88888", "Out.mkv")], poll_id=106, poll_time=1_700_000_600)
                    LifeEngine(cfg_h)._apply_under_write_lock(conn_h2, list(cfg_h.mappings), LifeTickReport())
                    # Root rename event must NOT overwrite held flag or allow next tick / normal sync to drop NewC.strm
                    life_journal_insert(conn_h2, [_ev(107, 20, "1000", "0", "movies_renamed")], poll_id=107, poll_time=1_700_000_700)
                    LifeEngine(cfg_h)._apply_under_write_lock(conn_h2, list(cfg_h.mappings), LifeTickReport())
                    life_journal_insert(conn_h2, [_ev(108, 2, "fout2", "88888", "Out2.mkv")], poll_id=108, poll_time=1_700_000_800)
                    LifeEngine(cfg_h)._apply_under_write_lock(conn_h2, list(cfg_h.mappings), LifeTickReport())
                    rmh2 = load_mapping_row(conn_h2, "movies"); assert rmh2 is not None
                    hit_h = load_tree_cache(cfg_h, mh); assert hit_h is not None
                    self.assertEqual((rmh2.tree_life_id, rmh2.life_flag, int(life_get_state(conn_h2)["needs_full"]), hit_h[0].life_cursor), (0, "held", 1, 100))
                finally:
                    conn_h2.close()
                with patch("hub115.sync.load_remote_tree", return_value=fresh_h):
                    run_sync(cfg_h, apply=True, no_emby=True)
                self.assertTrue((mh.local_root / "NewC.strm").is_file())
            self.assertTrue(save_tree_cache(cfg, fresh))
            self.assertIsNone(load_tree_cache(cfg, mcfg, include_subtitles=True))


if __name__ == "__main__":
    unittest.main()
