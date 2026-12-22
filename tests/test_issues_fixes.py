# -*- coding: utf-8 -*-
"""回归单元测试：覆盖 Issue #10 / #11 / #15 / #16 / #17 / #18 / #20(config) / #21 修复。"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

import hub115.backup.transfer_engine as te
import hub115.rapid.engine as rapid
from api115 import BatchError, id_to_pickcode
from api115.life import LifeEvent, LifeFetchResult
from hub115.clouds.gdrive.api import GDriveApiError, GDriveClient
from hub115.clouds.gdrive.upload import GDriveUploadQuotaError, GDriveWriter
from hub115.core.config import AccountCfg, EmbyCfg, FilterCfg, HubConfig, MappingCfg, SafetyCfg, SubtitleCfg, load_config
from hub115.core.db import connect
from hub115.core.fsutil import atomic_write_bytes
from hub115.core.naming import build_strm_url
from hub115.drive.linkage import apply_pending_fs_ops
from hub115.rapid.dao import rapid_job_create
from hub115.sync import run_sync
from hub115.sync.life import LifeEngine
from hub115.tidy import worker as tidy_worker
from hub115.tidy.dao import tidy_job_create, tidy_job_finish, tidy_job_get
from hub115.tidy.settings import get_job_dir

MB = 1024 * 1024
SHA = "A" * 40


def _make_backup_env():
    t = Path(tempfile.mkdtemp())
    (t / "src").mkdir()
    (t / "dst").mkdir()
    cfg = HubConfig(
        config_path=t / "config.json",
        base_url="http://127.0.0.1:8098",
        db_path=t / "hub.db",
        log_dir=t / "logs",
        account=AccountCfg(cookie_path=str(t / "cookie")),
        filters=FilterCfg(video_exts=frozenset({".mkv"})),
        subtitles=SubtitleCfg(),
        safety=SafetyCfg(),
        mappings=(),
        emby=EmbyCfg(enabled=False),
    )
    return t, cfg


def _run_universal(cfg: HubConfig, src: dict, dst: dict, **opts) -> None:
    conn = connect(cfg.db_path)
    job = rapid_job_create(
        conn,
        drive_id=None,
        drive_name="x",
        src_items=[],
        dst_cid=str(dst.get("id") or "0"),
        dst_path=dst["path"],
        options={"src_endpoint": src, "dst_endpoint": dst, "sync_mode": "sync", "conflict": "skip", **opts},
    )
    conn.close()
    te.UniversalTransferEngine(cfg, job).run()


class TestIssueFixes(unittest.TestCase):
    # Issue #17: fsync=False must flush before fstat so local_size and mtime match disk
    def test_issue17_atomic_write_flushes_before_fstat(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "x.strm"
            data = b"http://127.0.0.1:8098/d/abc\n"
            for fsync in (False, True):
                st = atomic_write_bytes(p, data, fsync=fsync)
                real = os.stat(p)
                self.assertEqual(st.st_size, len(data))
                self.assertEqual(st.st_size, real.st_size)
                self.assertEqual(st.st_mtime_ns, real.st_mtime_ns)

    # Issue #10: GDriveWriter create_folder / trash_file / error parsing
    def test_issue10_gdrive_writer_api_json_and_error_parse(self):
        def _mk_writer(status: int, body: bytes = b'{"id":"f1"}'):
            gd = GDriveClient.__new__(GDriveClient)
            gd.auth = NS(get_token=lambda **k: "t")
            gd._bucket = NS(wait=lambda: None)
            gd._timeout = 5
            gd.pool = NS(request=lambda *a, **k: NS(status=status, body=body, headers={}))
            return GDriveWriter(gd)

        res = _mk_writer(200, b'{"id":"dir1","name":"x"}').create_folder("root", "x")
        self.assertEqual(res["id"], "dir1")
        _mk_writer(200, b"{}").trash_file("abcdefghijklmnop")

        quota_body = json.dumps({"error": {"errors": [{"reason": "quotaExceeded", "message": "limit"}]}}).encode()
        with self.assertRaises(GDriveUploadQuotaError):
            _mk_writer(403, quota_body)._initiate_resumable(parent_id="root", filename="a", size=1)

        with self.assertRaises(GDriveApiError):
            _mk_writer(400, b'{"error":{"message":"bad"}}')._initiate_resumable(parent_id="root", filename="a", size=1)

    # Issue #15: UniversalTransferEngine keep_root must not prune outside outer root dir
    def test_issue15_keep_root_scopes_mirror_prune(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            src, dst = tmp / "Movies", tmp / "backup"
            for p in (src / "a.mkv", dst / "Movies/a.mkv", dst / "Movies/extra.mkv", dst / "unrelated.txt", dst / "Photos/p.jpg"):
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"x")
            cfg = HubConfig(
                config_path=tmp / "config.json",
                base_url="http://127.0.0.1:8098",
                db_path=tmp / "hub.db",
                log_dir=tmp / "logs",
                account=AccountCfg(cookie_path=str(tmp / "cookie")),
                filters=FilterCfg(video_exts=frozenset({".mkv"})),
                subtitles=SubtitleCfg(),
                safety=SafetyCfg(),
                mappings=(),
                emby=EmbyCfg(enabled=False),
            )
            _run_universal(
                cfg,
                {"kind": "local", "path": str(src)},
                {"kind": "local", "path": str(dst)},
                dir_mode="keep_root",
            )
            left = sorted(p.relative_to(dst).as_posix() for p in dst.rglob("*") if p.is_file())
            self.assertEqual(left, ["Movies/a.mkv", "Photos/p.jpg", "unrelated.txt"])

    # Issue #16: 115 duplicate names, RapidEngine empty dir check, local stat failure
    def test_issue16_duplicate_names_empty_dirs_and_stat_failure(self):
        def _target_115(src_files, spec, dirs, **opts):
            t, cfg = _make_backup_env()
            for n in src_files:
                (t / "src" / n).write_bytes(b"x")
            files = [{"id": i, "parent_id": p, "name": n, "size": z, "sha1": SHA} for i, p, n, z in spec]
            deleted: list[str] = []
            api = NS(
                list_dirs_flat=lambda c: dirs,
                list_files_flat=lambda c: (files, [], len(files)),
                batch_delete=lambda ids, chunk_size=200: deleted.extend(ids),
            )
            cls = te.UniversalTransferEngine
            with mock.patch.object(cls, "_make_115_client", lambda s, a: (api, NS(close=lambda: None), "1")), \
                 mock.patch.object(cls, "_save_115_disk_snapshot", lambda *a, **k: None), \
                 mock.patch.object(cls, "_try_load_115_disk_snapshot", lambda *a, **k: None):
                _run_universal(cfg, {"kind": "local", "path": str(t / "src")}, {"kind": "115", "id": "50", "path": "/backup"}, **opts)
            return deleted

        # 16a-1: dir "100" has duplicate "f.mkv" (small excluded, big matched) -> dir "100" must NOT be deleted
        del_1a = _target_115(
            ["a.mkv"],
            [("a", "50", "a.mkv", 2 * MB), ("small", "100", "f.mkv", 10), ("big", "100", "f.mkv", 2 * MB)],
            [{"id": "100", "parent_id": "50", "name": "old"}],
            filters={"min_size_mb": 1},
        )
        self.assertNotIn("100", del_1a)

        # 16a-2: 10 real files (including 2 same-name) with empty source -> breaker trips, 0 deleted
        ten = [(f"n{i}", "50", f"n{i}.mkv", 10) for i in range(8)] + [(f"t{i}", "50", "same.mkv", 10) for i in range(2)]
        self.assertEqual(len(_target_115([], ten, [])), 0)

        # 16b: RapidEngine._cleanup_empty_dirs must not delete parent dir that still has a file
        _, cfg_r = _make_backup_env()
        deleted_r: list[str] = []
        engine = rapid.RapidEngine(cfg_r, 1)
        engine._clean_empty = True
        by_cid = {
            "100": [{"name": "sub", "is_dir": True}, {"name": "movie.mkv", "is_dir": False}],
            "101": [{"name": "nested.mkv", "is_dir": False}],
        }
        engine._api = NS(
            list_dir_page=lambda c, limit=200: {"items": by_cid.get(c, [])[:limit], "count": len(by_cid.get(c, []))},
            batch_delete=lambda ids, chunk_size=200: deleted_r.extend(ids) or {"deleted_fids": ids},
        )
        for rel, parent, cid in (("old", "", "100"), ("old/sub", "old", "101")):
            engine._rel_to_dir[rel] = rapid._DirMeta(
                rel_dir=rel, parent_rel=parent, name=rel.rsplit("/", 1)[-1], cid=cid,
                parent_cid="50", created_by_job=True, fresh_in_proc=False,
            )
        engine._cleanup_empty_dirs()
        self.assertEqual(deleted_r, [])

        # 16c: Local target file with stat() OSError must be kept
        t3, cfg3 = _make_backup_env()
        (t3 / "src/a.mkv").write_bytes(b"x")
        (t3 / "dst/a.mkv").write_bytes(b"x")
        (t3 / "dst/big.mkv").write_bytes(b"x" * (2 * MB))
        real_scandir = os.scandir

        class _Ent:
            def __init__(self, e):
                self.e, self.name, self.path = e, e.name, e.path
            def is_dir(self, **k):
                return self.e.is_dir(**k)
            def stat(self, **k):
                if self.name == "big.mkv":
                    raise OSError(5, "I/O error")
                return self.e.stat(**k)

        class _Listing(list):
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        def _fake_scandir(path="."):
            if str(path) != str(t3 / "dst"):
                return real_scandir(path)
            with real_scandir(path) as it:
                return _Listing(_Ent(e) for e in it)

        with mock.patch("os.scandir", _fake_scandir):
            _run_universal(
                cfg3,
                {"kind": "local", "path": str(t3 / "src")},
                {"kind": "local", "path": str(t3 / "dst")},
                filters={"max_size_mb": 1},
            )
        self.assertEqual(sorted(os.listdir(t3 / "dst")), ["a.mkv", "big.mkv"])

    # Issue #11: Partial merge undo must only delete STRMs for actually restored fids
    def test_issue11_partial_merge_undo_preserves_unrestored_strm(self):
        import test_pr7_life_consistency_guards as T

        fids = ("f1", "f2", "f3")

        class _FakeApi:
            user_id = "11111"
            gate = NS(summary_line=lambda: "")
            def __init__(self, fs, fail):
                self.fs, self.fail = fs, fail
            def list_dir_children(self, cid, dirs_only=False):
                return [dict(id=f, name=n, sha1=SHA) for f, (p, n) in self.fs.items() if p == str(cid)]
            def batch_move(self, move_fids, dst, **k):
                if dst in self.fail:
                    raise RuntimeError("simulated timeout")
                for f in move_fids:
                    self.fs[f] = (dst, self.fs[f][1])
                return {"moved_fids": list(move_fids), "skipped_conflicts": []}

        def _run_case(extra=None, fail=()):
            cfg = T._make_cfg(Path(tempfile.mkdtemp()), max_del=500)
            m = cfg.mappings[0]
            files = {f: T._rf(f, "1000", f"{f}.mkv") for f in fids}
            T._seed(cfg, m, files)
            c = connect(cfg.db_path, readonly=False)
            for rf in files.values():
                p = m.local_root / f"{rf.fid}.strm"
                (m.local_root / f"{rf.name}.strm").rename(p)
                p.write_text(build_strm_url(cfg.base_url, rf.pickcode, rf.sha1, rf.name) + "\n", encoding="utf-8")
                st = p.stat()
                c.execute(
                    "UPDATE master_files SET local_rel=?, local_key=?, local_size=?, local_mtime_ns=? WHERE fid=?",
                    (p.name, p.name, st.st_size, st.st_mtime_ns, rf.fid),
                )
            parent = tidy_job_create(c, kind="apply", uid="11111", scan_cid="500", options={"task_mode": "merge"})
            tidy_job_finish(c, parent, state="done", summary={"mode": "emby", "fs_ops_mappings": ["movies"]})
            job = tidy_job_get(c, tidy_job_create(c, kind="undo_cloud", uid="11111", parent_id=parent, scan_cid="500"))
            c.commit()
            c.close()
            ops = [dict(phase="meta", user_id="11111", scan_cid="500")] + [
                dict(phase="move", fid=f, old_pid="50" + f[1], old_name=f"{f}.mkv", old_rel_dir=f,
                     new_pid="1000", new_name=f"{f}.mkv", sha1=SHA, size=1024)
                for f in fids
            ]
            (get_job_dir(cfg, parent, ensure=True) / "ops_115_x.jsonl").write_text("\n".join(map(json.dumps, ops)), encoding="utf-8")
            fs = {f: ("1000", f"{f}.mkv") for f in fids}
            if extra:
                fs.update(extra)
            out: dict = {}
            with mock.patch.object(tidy_worker, "_build_api", lambda *a, **k: (_FakeApi(fs, fail), NS(close=lambda: None, summary_line=lambda: ""))), \
                 mock.patch.object(tidy_worker, "_emit", lambda s: None):
                tidy_worker._do_undo_cloud(
                    cfg, job, get_job_dir(cfg, job["id"], ensure=True), set(),
                    lambda *a, **k: None, lambda state, **k: out.update(k["summary"]),
                )
            apply_pending_fs_ops(cfg)
            return sorted(p.name for p in m.local_root.rglob("*.strm"))

        self.assertEqual(_run_case(), [])
        self.assertEqual(_run_case(extra={"other": ("502", "f2.mkv")}), ["f2.strm"])
        self.assertEqual(_run_case(fail=("502",)), ["f2.strm"])

    # Issue #18: Directory copied during full tree fetch gets subtree pull in Life
    def test_issue18_dir_copied_during_tree_fetch_pulled_by_life(self):
        class _Cloud:
            user_id = "11111"
            def __init__(self):
                self.files, self.dirs, self.events, self.eid, self.copy_next = [], [], [], 100, False
                self._add_file("2001", "1000", "Old.mkv", 9001)
            def _add_file(self, fid, pid, name, n):
                self.files.append(dict(id=fid, parent_id=pid, name=name, size=1024, sha1=SHA,
                                       pickcode=id_to_pickcode(n, prefix="a"), mtime=1_700_000_000))
            def list_files_flat(self, cid, **_):
                if str(cid) == "3000":
                    out = [dict(f) for f in self.files if f["parent_id"] == "3000"]
                    return out, [("1000", "lib"), ("3000", "Copied")], len(out)
                out = [dict(f) for f in self.files]
                if self.copy_next:
                    self.copy_next = False
                    self.dirs.append(dict(id="3000", parent_id="1000", name="Copied"))
                    self._add_file("3001", "3000", "New.mkv", 9002)
                    self.eid += 1
                    self.events.append(LifeEvent(
                        id=self.eid, type=18, file_id="3000", parent_id="1000", name="Copied",
                        sha1="", size=0, pickcode="", update_time=int(time.time()), is_dir_hint=True,
                    ))
                return out, [("1000", "lib")], len(out)
            def list_dirs_flat(self, cid):
                return [] if str(cid) == "3000" else [dict(d) for d in self.dirs]
            def get_dir_ancestors(self, cid):
                return [("1000", "lib")]
            def latest_life_event(self, **_):
                return self.eid, int(time.time())
            def ensure_life_recording(self):
                pass
            def iter_life_events(self, **_):
                evs, self.events = self.events, []
                return LifeFetchResult(events=evs, max_id=self.eid, max_time=int(time.time()),
                                       channel="app", raw_count=len(evs), truncated=False)

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            (tmp / "cookie.txt").write_text("UID=11111_A1_1700000000; CID=x; SEID=y\n", encoding="utf-8")
            (tmp / "out").mkdir()
            (tmp / "config.json").write_text(json.dumps({
                "base_url": "http://127.0.0.1:8098", "db_path": "data/hub115.db", "log_dir": "logs",
                "account": {"cookie_path": str(tmp / "cookie.txt"), "cookie_only": True},
                "subtitles": {"enabled": False}, "emby": {"enabled": False}, "life": {"enabled": True},
                "mappings": [{"name": "lib", "cloud": "1000", "local_root": str(tmp / "out"), "enabled": True}],
            }), encoding="utf-8")
            cfg = load_config(tmp / "config.json")
            cloud = _Cloud()
            sess = lambda *a, **k: contextlib.nullcontext(NS(api=cloud, gate=NS(call_count=1, summary_line=lambda: "")))
            with mock.patch("hub115.sync.SyncSession", sess), mock.patch("hub115.sync.life.SyncSession", sess):
                run_sync(cfg, apply=True, force_refresh=True, mapping_names=["lib"])
                LifeEngine(cfg).tick(force=True)
                cloud.copy_next = True
                run_sync(cfg, apply=True, force_refresh=True, mapping_names=["lib"])
                LifeEngine(cfg).tick(force=True)
                LifeEngine(cfg).tick(force=True)
            strms = sorted(p.relative_to(tmp / "out").as_posix() for p in (tmp / "out").rglob("*.strm"))
            self.assertEqual(strms, ["Copied/New.strm", "Old.strm"])

    # Issue #21: Moving video across mappings must preserve user-edited STRM regardless of sync order
    def test_issue21_cross_mapping_move_preserves_edited_strm_both_orders(self):
        class _Cloud:
            user_id = "11111"
            def __init__(self):
                self.files = {"9001": ("1000", "A.mkv"), "9002": ("1000", "B.mkv"), "9003": ("2000", "C.mkv")}
            def list_files_flat(self, cid, **_):
                out = [
                    dict(id=f, parent_id=p, name=n, size=1024, sha1=n[0] * 40,
                         pickcode=id_to_pickcode(int(f), prefix="a"), mtime=1_700_000_000)
                    for f, (p, n) in self.files.items() if p == str(cid)
                ]
                return out, [(str(cid), "lib" + str(cid))], len(out)
            def list_dirs_flat(self, _cid):
                return []
            def get_dir_ancestors(self, cid):
                return [(str(cid), "lib" + str(cid))]
            def latest_life_event(self, **_):
                return 100, 1_700_000_000

        for order in ("ab", "ba"):
            with tempfile.TemporaryDirectory() as td:
                tmp = Path(td)
                (tmp / "cookie.txt").write_text("UID=11111_A1_1700000000; CID=x; SEID=y\n", encoding="utf-8")
                for n in "ab":
                    (tmp / n).mkdir()
                (tmp / "config.json").write_text(json.dumps({
                    "base_url": "http://127.0.0.1:8098", "db_path": "data/hub115.db", "log_dir": "logs",
                    "account": {"cookie_path": str(tmp / "cookie.txt"), "cookie_only": True},
                    "safety": {"fsync": False}, "subtitles": {"enabled": False}, "emby": {"enabled": False},
                    "mappings": [{"name": n, "cloud": c, "local_root": str(tmp / n), "enabled": True} for n, c in (("a", "1000"), ("b", "2000"))],
                }), encoding="utf-8")
                cfg = load_config(tmp / "config.json")
                cloud = _Cloud()
                sess = lambda *a, **k: contextlib.nullcontext(NS(api=cloud, gate=NS(call_count=1, summary_line=lambda: "")))
                with mock.patch("hub115.sync.SyncSession", sess):
                    run_sync(cfg, apply=True, force_refresh=True)
                    strm = tmp / "a" / "B.strm"
                    strm.write_text("user edited\n", encoding="utf-8")
                    cloud.files["9002"] = ("2000", "B.mkv")
                    for n in order:
                        run_sync(cfg, apply=True, force_refresh=True, mapping_names=[n])
                self.assertTrue(strm.exists(), f"order={order} should preserve edited STRM")

    # Issue #20 config consistency: emby.api_key falls back to proxy.emby_api_key
    def test_issue20_emby_api_key_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            (tmp / "cookie.txt").write_text("UID=11111_A1_1700000000; CID=x; SEID=y\n", encoding="utf-8")
            (tmp / "m").mkdir()
            (tmp / "config.json").write_text(json.dumps({
                "base_url": "http://127.0.0.1:8098", "db_path": "data/hub115.db", "log_dir": "logs",
                "account": {"cookie_path": str(tmp / "cookie.txt"), "cookie_only": True},
                "proxy": {"emby_api_key": "shared_key_123"},
                "emby": {"enabled": True, "url": "http://127.0.0.1:8096", "api_key": ""},
                "mappings": [{"name": "m", "cloud": "1000", "local_root": str(tmp / "m"), "enabled": True}],
            }), encoding="utf-8")
            cfg = load_config(tmp / "config.json")
            self.assertEqual(cfg.emby.api_key, "shared_key_123")

    # Life unknown-parent probe: deleted parent (20018) must cache as outside and not permanently deadlock barrier
    def test_life_probe_deleted_parent_does_not_deadlock_barrier(self):
        from hub115.core.db import dir_probe_get, ensure_mapping_row, life_journal_insert

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            (tmp / "cookie.txt").write_text("UID=11111_A1_1700000000; CID=x; SEID=y\n", encoding="utf-8")
            (tmp / "out").mkdir()
            (tmp / "config.json").write_text(json.dumps({
                "base_url": "http://127.0.0.1:8098", "db_path": "data/hub115.db", "log_dir": "logs",
                "account": {"cookie_path": str(tmp / "cookie.txt"), "cookie_only": True},
                "subtitles": {"enabled": False}, "emby": {"enabled": False}, "life": {"enabled": True},
                "mappings": [{"name": "lib", "cloud": "1000", "local_root": str(tmp / "out"), "enabled": True}],
            }), encoding="utf-8")
            cfg = load_config(tmp / "config.json")
            conn = connect(cfg.db_path, readonly=False)
            try:
                ensure_mapping_row(conn, name="lib", cloud_cid="1000", cloud_path="/lib", local_root=str(tmp / "out"), emby_root="")
                life_journal_insert(
                    conn,
                    [
                        LifeEvent(
                            id=1001,
                            type=6,
                            file_id="2001",
                            parent_id="999999",
                            name="GoneDir.mkv",
                            sha1=SHA,
                            size=1024,
                            pickcode="pc1",
                            update_time=1700000001,
                            is_dir_hint=False,
                        )
                    ],
                    poll_id=1001,
                    poll_time=1700000001,
                )
                eng = LifeEngine(cfg)

                class _FakeApi:
                    def ensure_open_client(self):
                        return True
                    def get_dir_ancestors(self, pid):
                        err = BatchError("OpenAPI fs_files_open_anc 失败: code=20018 msg=文件不存在或已删除。")
                        err.errno = "20018"  # 客户端对 115 业务响应附带的结构化错误码
                        raise err

                sess = NS(api=_FakeApi(), gate=NS(call_count=0))
                probed, pulled, deferred = eng._probe_unknown_parents(conn, sess, list(cfg.mappings))
                self.assertEqual(probed, 1)
                self.assertEqual(pulled, 0)
                self.assertEqual(deferred, set())
                self.assertEqual((dir_probe_get(conn, "999999") or {}).get("verdict"), "outside")
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
