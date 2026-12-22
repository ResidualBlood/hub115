# -*- coding: utf-8 -*-
"""备份镜像模式清理安全：过滤器范围、源端扫描不完整、默认同步模式。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import hub115.backup.transfer_engine as te
import hub115.rapid.engine as re_mod
from hub115.backup.endpoints import LocalBrowseService
from hub115.backup.rules import backup_rule_create, backup_rule_update
from hub115.core.config import (
    AccountCfg, EmbyCfg, FilterCfg, HubConfig, MappingCfg, SafetyCfg, SubtitleCfg,
)
from hub115.core.db import connect
from hub115.rapid.dao import rapid_job_create, rapid_job_get
from hub115.storages.local_driver import LocalStorageDriver

_META = {"preset": "custom", "include_exts": [".nfo", ".jpg"]}
_SHA = "A" * 40


def _cfg(tmp: Path) -> HubConfig:
    cfg = HubConfig(
        config_path=tmp / "config.json",
        base_url="http://127.0.0.1:8098",
        db_path=tmp / "data" / "hub115.db",
        log_dir=tmp / "logs",
        account=AccountCfg(cookie_path=str(tmp / "cookie.txt")),
        subtitles=SubtitleCfg(),
        safety=SafetyCfg(),
        emby=EmbyCfg(enabled=False),
        filters=FilterCfg(video_exts=frozenset({".mkv"})),
        mappings=(MappingCfg(name="m", cloud="1000", local_root=tmp / "media", enabled=True),),
    )
    cfg.db_path.parent.mkdir(parents=True, exist_ok=True)
    return cfg


def _write(root: Path, *rels: str) -> None:
    for rel in rels:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * 10)


def _files(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.src = self.tmp / "src"
        self.dst = self.tmp / "dst"
        self.src.mkdir()
        self.dst.mkdir()
        self.cfg = _cfg(self.tmp)

    def _job(self, src_ep: dict, dst_ep: dict, **opts) -> int:
        conn = connect(self.cfg.db_path)
        options = {"src_endpoint": src_ep, "dst_endpoint": dst_ep, "sync_mode": "sync", "conflict": "replace", **opts}
        jid = rapid_job_create(
            conn, drive_id=None, drive_name="x", src_items=[], dst_cid=str(dst_ep.get("id") or "0"),
            dst_path=str(dst_ep["path"]), options=options,
        )
        conn.close()
        return jid

    def _run(self, jid: int) -> dict:
        self.logs: list[str] = []
        self.assertEqual(te.UniversalTransferEngine(self.cfg, jid, logger=self.logs.append).run(), 0)
        conn = connect(self.cfg.db_path)
        job = rapid_job_get(conn, jid)
        conn.close()
        return job

    def _run_local(self, **opts) -> dict:
        return self._run(self._job(
            {"kind": "local", "path": str(self.src)}, {"kind": "local", "path": str(self.dst)}, **opts
        ))

    def _assert_held(self, job: dict) -> None:
        self.assertIn("源端扫描不完整", job["error"])
        self.assertIn("源端扫描不完整", job["sync_stats"]["scan_incomplete"])
        self.assertIn("暂缓镜像清理", job["sync_stats"]["prune_held"])
        self.assertTrue(any("结束" in x and "结果不完整" in x for x in self.logs), self.logs)


class FilterScopeTests(_Base):
    def test_local_target_keeps_excluded_files_and_their_dirs(self) -> None:
        keep = [f"M{i}/{n}" for i in range(5) for n in ("movie.nfo", "poster.jpg", "fanart.jpg")]
        _write(self.src, *keep)
        _write(self.dst, *keep, *[f"M{i}/M{i}.mkv" for i in range(5)])
        _write(self.dst, "M0/old.jpg", "gone/only.mkv", "stale/old.nfo", "M1/Extras/clip.jpg")

        job = self._run_local(filters={**_META, "exclude_patterns": ["Extras"]})

        left = _files(self.dst)
        self.assertEqual({x for x in left if x.endswith(".mkv")}, {f"M{i}/M{i}.mkv" for i in range(5)} | {"gone/only.mkv"})
        self.assertIn("M1/Extras/clip.jpg", left)
        # 范围内真正多余的文件与空目录仍要清掉
        self.assertNotIn("M0/old.jpg", left)
        self.assertFalse((self.dst / "stale").exists())
        self.assertEqual(job["error"], "")

    def test_size_filtered_source_file_keeps_its_target(self) -> None:
        _write(self.src, "a.nfo")
        _write(self.dst, "a.nfo")
        (self.dst / "a.nfo").write_bytes(b"x" * (2 * 1024 * 1024))
        self._run_local(filters={"min_size_mb": 1})
        self.assertIn("a.nfo", _files(self.dst))

    def test_excluded_files_do_not_dilute_ratio_breaker(self) -> None:
        _write(self.dst, *[f"v{i}.mkv" for i in range(40)], *[f"n{i}.nfo" for i in range(12)])
        job = self._run_local(filters=_META)
        self.assertEqual(len(_files(self.dst)), 52)
        self.assertIn("安全熔断", job["sync_stats"]["prune_held"])

    def test_excluded_file_does_not_disarm_breaker_below_threshold(self) -> None:
        _write(self.dst, "v.mkv", *[f"n{i}.nfo" for i in range(9)])
        job = self._run_local(filters=_META)
        self.assertEqual(len(_files(self.dst)), 10)
        self.assertIn("安全熔断", job["sync_stats"]["prune_held"])

    def test_recently_written_target_respects_min_age(self) -> None:
        _write(self.src, "a.mkv")
        os.utime(self.src / "a.mkv", (1, 1))
        _write(self.dst, "a.mkv", "fresh.mkv")
        self._run_local(filters={"min_age_sec": 600})
        self.assertIn("fresh.mkv", _files(self.dst))

    def test_mount_target_never_removes_non_empty_dir(self) -> None:
        _write(self.src, "a.mkv")
        _write(self.dst, "a.mkv", "old/dl.mkv.hub115.part", "gone/x.mkv")
        mount = SimpleNamespace(options={}, root_path=str(self.dst), name="nas")

        def init(engine) -> None:
            engine._mount_dst = LocalStorageDriver(mount, LocalBrowseService(lambda: self.cfg))

        with mock.patch.object(te.UniversalTransferEngine, "_init_clients", init):
            self._run(self._job(
                {"kind": "local", "path": str(self.src)}, {"kind": "local", "mount_id": 1, "id": "", "path": "/"}
            ))
        self.assertIn("old/dl.mkv.hub115.part", _files(self.dst))
        self.assertFalse((self.dst / "gone").exists())

    def test_unfiltered_complete_scan_still_prunes(self) -> None:
        _write(self.src, "A/a.mkv", "B/b.mkv")
        _write(self.dst, "A/a.mkv", "B/b.mkv", "A/extra.mkv", "old/sub/x.mkv")
        job = self._run_local()
        self.assertEqual(_files(self.dst), {"A/a.mkv", "B/b.mkv"})
        self.assertFalse((self.dst / "old").exists())
        self.assertEqual((job["error"], job["state"]), ("", "done"))

    def test_115_target_keeps_excluded_files_and_their_dirs(self) -> None:
        _write(self.src, *[f"M{i}/{n}" for i in range(3) for n in ("movie.nfo", "poster.jpg")])
        dirs = [{"id": str(100 + i), "parent_id": "50", "name": f"M{i}"} for i in range(3)]
        dirs += [{"id": "200", "parent_id": "50", "name": "videos_only"}, {"id": "300", "parent_id": "50", "name": "stale"}]
        spec = [(f"{100 + i}", n) for i in range(3) for n in ("movie.nfo", "poster.jpg", f"M{i}.mkv")]
        spec += [("200", "v.mkv"), ("300", "old.nfo"), ("100", "old.jpg")]
        files = [
            {"id": f"{p}:{n}", "parent_id": p, "name": n, "size": 10, "sha1": _SHA, "mtime": 2**31, "pickcode": "a"}
            for p, n in spec
        ]
        deleted: list[str] = []
        api = SimpleNamespace(
            list_dirs_flat=lambda cid: dirs,
            list_files_flat=lambda cid: (files, [], len(files)),
            batch_delete=lambda ids, chunk_size=200: deleted.extend(ids),
        )
        cls = te.UniversalTransferEngine
        with mock.patch.object(cls, "_make_115_client", lambda self, a: (api, SimpleNamespace(close=lambda: None), "1")), \
             mock.patch.object(cls, "_save_115_disk_snapshot", lambda *a, **k: None), \
             mock.patch.object(cls, "_try_load_115_disk_snapshot", lambda *a, **k: (dirs, files[:-3], "stale")):
            self._run(self._job(
                {"kind": "local", "path": str(self.src)}, {"kind": "115", "id": "50", "path": "/backup"}, filters=_META
            ))
        self.assertEqual(sorted(deleted), sorted(["300:old.nfo", "100:old.jpg", "300"]))


    def _bfs_target(self, reported: int) -> tuple[list[str], dict]:
        """平铺接口不可用时逐目录扫描 115 目标；old/ 实际返回 1 项、接口报告 reported 项。"""
        def flat(cid):
            raise RuntimeError("flat unavailable")

        def page(cid, offset=0, **k):
            if cid == "50":
                return {"items": [{"id": "100", "name": "old", "is_dir": True}], "count": 1}
            return {"items": [{"id": "f1", "name": "x.nfo", "size": 10}], "count": reported}

        deleted: list[str] = []
        api = SimpleNamespace(
            list_dirs_flat=flat, list_dir_page=page,
            batch_delete=lambda ids, chunk_size=200: deleted.extend(ids),
        )
        cls = te.UniversalTransferEngine
        with mock.patch.object(cls, "_make_115_client", lambda s, a: (api, SimpleNamespace(close=lambda: None), "1")):
            job = self._run(self._job(
                {"kind": "local", "path": str(self.src)}, {"kind": "115", "id": "50", "path": "/backup"}
            ))
        return deleted, job

    def test_115_short_target_listing_holds_prune(self) -> None:
        deleted, job = self._bfs_target(reported=2)
        self.assertEqual(deleted, [])
        self.assertIn("目录列表不完整", job["sync_stats"]["prune_held"])

    def test_repeated_id_across_target_pages_holds_prune(self) -> None:
        dirs = [{"id": f"e{i}", "name": f"e{i}", "is_dir": True} for i in range(200)]

        def page(cid, offset=0, **k):
            if cid == "50":
                return {"items": [{"id": "100", "name": "old", "is_dir": True}], "count": 1}
            if cid != "100":
                return {"items": [], "count": 0}
            return {"items": dirs if offset == 0 else dirs[-1:], "count": 201}

        def flat(cid):
            raise RuntimeError("flat unavailable")

        deleted: list[str] = []
        api = SimpleNamespace(
            list_dirs_flat=flat, list_dir_page=page,
            batch_delete=lambda ids, chunk_size=200: deleted.extend(ids),
        )
        cls = te.UniversalTransferEngine
        with mock.patch.object(cls, "_make_115_client", lambda s, a: (api, SimpleNamespace(close=lambda: None), "1")):
            job = self._run(self._job(
                {"kind": "local", "path": str(self.src)}, {"kind": "115", "id": "50", "path": "/backup"}
            ))
        self.assertEqual(deleted, [])
        self.assertIn("目录列表不完整", job["sync_stats"]["prune_held"])

    def test_115_complete_target_listing_still_prunes(self) -> None:
        deleted, _job = self._bfs_target(reported=1)
        self.assertEqual(deleted, ["f1", "100"])


class IncompleteScanTests(_Base):
    def setUp(self) -> None:
        super().setUp()
        _write(self.src, "ok/a.mkv", "locked/b.mkv")
        _write(self.dst, "ok/a.mkv", "locked/b.mkv", "extra.mkv")
        self.all = _files(self.dst)

    def _deny_locked(self):
        real = os.scandir

        def fake(path="."):
            if str(path) == str(self.src / "locked"):
                raise PermissionError(13, "Permission denied", str(path))
            return real(path)

        return mock.patch("os.scandir", fake)

    def test_unreadable_local_source_dir_holds_prune(self) -> None:
        with self._deny_locked():
            job = self._run_local()
        self.assertEqual(_files(self.dst), self.all)
        self._assert_held(job)

    def test_resumed_job_stays_held(self) -> None:
        with self._deny_locked():
            jid = self._job({"kind": "local", "path": str(self.src)}, {"kind": "local", "path": str(self.dst)})
            self._run(jid)
        conn = connect(self.cfg.db_path)
        conn.execute("UPDATE rapid_jobs SET state='queued' WHERE id=?", (jid,))
        conn.commit()
        conn.close()
        job = self._run(jid)
        self.assertEqual(_files(self.dst), self.all)
        self._assert_held(job)

    def test_resumed_job_without_completeness_record_is_held(self) -> None:
        jid = self._job({"kind": "local", "path": str(self.src)}, {"kind": "local", "path": str(self.dst)})
        conn = connect(self.cfg.db_path)
        # 升级前版本留下的明细：源端只记到一个文件，且没有扫描完整性标记
        conn.execute(
            "INSERT INTO rapid_job_items(job_id, gd_id, rel_dir, name, size, sha1, mime, state, reason, updated_at) "
            "VALUES (?, 'x', 'ok', 'a.mkv', 10, '', '0', 'exists', '', 0)", (jid,),
        )
        conn.commit()
        conn.close()
        job = self._run(jid)
        self.assertEqual(_files(self.dst), self.all)
        self._assert_held(job)

    def test_too_deep_source_dir_holds_prune(self) -> None:
        _write(self.src, "/".join(["d"] * 41) + "/deep.mkv")
        job = self._run_local()
        self.assertIn("extra.mkv", _files(self.dst))
        self._assert_held(job)

    def test_excluded_dir_beyond_depth_limit_does_not_hold_prune(self) -> None:
        _write(self.src, "/".join(["d"] * 40) + "/@eaDir/thumb.jpg")
        for run in (self._run_local, self._run_mount):
            with self.subTest(run=run.__name__):
                _write(self.dst, "extra.mkv")
                job = run()
                self.assertEqual(job["error"], "")
                self.assertNotIn("extra.mkv", _files(self.dst))

    def _bfs_source(self, pages: list[dict]) -> dict:
        """115 源端平铺接口不可用，回退逐目录扫描；依次返回 pages。"""
        def flat(cid):
            raise RuntimeError("flat unavailable")

        it = iter(pages)
        api = SimpleNamespace(list_dirs_flat=flat, list_dir_page=lambda cid, **k: next(it))
        with mock.patch.object(te.UniversalTransferEngine, "_make_115_client",
                               lambda s, a: (api, SimpleNamespace(close=lambda: None), "1")):
            return self._run(self._job(
                {"kind": "115", "id": "50", "path": "/src"}, {"kind": "local", "path": str(self.dst)}
            ))

    def test_short_115_source_listing_holds_prune(self) -> None:
        job = self._bfs_source([{"items": [], "count": 1}])
        self.assertEqual(_files(self.dst), self.all)
        self._assert_held(job)

    def test_115_source_count_lost_on_later_page_holds_prune(self) -> None:
        item = {"id": "f", "name": "a.mkv", "size": 10, "sha1": _SHA}
        with mock.patch.object(te.UniversalTransferEngine, "_process_one_item", lambda *a: None):
            job = self._bfs_source([{"items": [item], "count": 2}, {"items": [], "count": 0}])
        self.assertEqual(_files(self.dst), self.all)
        self.assertIn("目录列表不完整", job["error"])

    def test_repeated_id_across_source_pages_holds_prune(self) -> None:
        item = {"id": "f", "name": "a.mkv", "size": 10, "sha1": _SHA}
        with mock.patch.object(te.UniversalTransferEngine, "_process_one_item", lambda *a: None):
            job = self._bfs_source([{"items": [item], "count": 2}, {"items": [item], "count": 2}])
        self.assertEqual(_files(self.dst), self.all)
        self.assertIn("目录列表不完整", job["error"])

    def test_complete_115_source_listing_still_prunes(self) -> None:
        job = self._bfs_source([{"items": [], "count": 0}])
        self.assertEqual((_files(self.dst), job["error"]), (set(), ""))

    def _run_mount(self) -> dict:
        mount = SimpleNamespace(options={}, root_path=str(self.src), name="nas")
        cfg = self.cfg

        def init(engine) -> None:
            engine._mount_src = LocalStorageDriver(mount, LocalBrowseService(lambda: cfg))

        with mock.patch.object(te.UniversalTransferEngine, "_init_clients", init):
            return self._run(self._job(
                {"kind": "local", "mount_id": 1, "id": "", "path": "/"}, {"kind": "local", "path": str(self.dst)}
            ))

    def test_unreadable_mount_source_dir_holds_prune(self) -> None:
        with self._deny_locked():
            job = self._run_mount()
        self.assertEqual(_files(self.dst), self.all)
        self._assert_held(job)

    def test_entry_silently_dropped_by_mount_driver_holds_prune(self) -> None:
        os.symlink(self.tmp / "unmounted-disk", self.src / "linked")
        job = self._run_mount()
        self.assertIn("extra.mkv", _files(self.dst))
        self._assert_held(job)


class GDriveTo115Tests(_Base):
    def _mirror(self, filters: dict, dst: list[tuple[str, str, int]], *, missing: int = 0, lost_dir: bool = False,
                old_dir: tuple[int, int] | None = None, in_old: str = "", batch_move=None) -> list[str]:
        """GD 源只有 movie.nfo；返回快速引擎提交删除的 115 文件 ID。"""
        def item(i: str, name: str, is_dir: bool = False) -> dict:
            return {"id": i, "name": name, "is_dir": is_dir, "size": 10, "sha1": _SHA}

        gd = SimpleNamespace(
            get_file=lambda i: item("root1", "lib", True),
            list_folder=lambda *a, **k: {"items": [item("g1", "movie.nfo")], "next_page_token": ""},
            close=lambda: None,
        )
        files = [
            {"id": i, "parent_id": "100" if i == in_old or (lost_dir and i == "f2") else "50", "name": n, "size": 10,
             "sha1": _SHA, "pickcode": "a", "mtime": m}
            for i, n, m in dst
        ]
        deleted: list[str] = []

        def batch_delete(ids, chunk_size=200):
            deleted.extend(ids)
            return {"deleted_fids": ids}

        info = {"50": (len(files), 0)}
        if old_dir is not None:  # 空目录 old/（cid 100），详情接口报告的 (文件数, 子目录数)
            info = {"50": (len(files), 1), "100": old_dir}
        api = SimpleNamespace(
            get_item_info=lambda cid: dict(zip(("file_count", "folder_count"), info[cid])),
            list_dirs_flat=lambda cid: [{"id": "100", "parent_id": "50", "name": "old"}],
            list_files_flat=lambda cid: (files, [], len(files) + missing),
            batch_delete=batch_delete,
            batch_move=batch_move,
        )
        runtime = SimpleNamespace(client_id="", client_secret="", refresh_token="", proxy="", rate=1.0, name="gd")
        conn = connect(self.cfg.db_path)
        jid = rapid_job_create(
            conn, drive_id=None, drive_name="gd", src_items=[{"id": "root1"}], dst_cid="50", dst_path="/backup",
            options={"sync_mode": "sync", "dir_mode": "contents", "filters": filters},
        )
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("UPDATE rapid_jobs SET drive_id=1 WHERE id=?", (jid,))
        conn.commit()
        conn.close()
        with mock.patch.object(re_mod, "CloudRegistry", lambda f: SimpleNamespace(get_drive_runtime=lambda d: runtime)), \
             mock.patch.object(re_mod, "GDriveClient", lambda **k: gd), \
             mock.patch.object(re_mod, "create_client", lambda **k: (api, SimpleNamespace(close=lambda: None))), \
             mock.patch.object(re_mod, "resolve_master_uid", lambda c: "1"):
            self.assertEqual(re_mod.RapidEngine(self.cfg, jid).run(), 0)
        return deleted

    def test_mirror_applies_rule_filters_to_target(self) -> None:
        dst = [("f1", "movie.nfo", 1), ("f2", "movie.mkv", 1), ("f3", "old.nfo", 1)]
        self.assertEqual(self._mirror(_META, dst), ["f3"])

    def test_surplus_dir_with_unlisted_entries_holds_prune(self) -> None:
        dst = [("f1", "movie.nfo", 1), ("f3", "old.nfo", 1)]
        for reported in ((1, 0), (0, 1)):
            with self.subTest(reported=reported):
                self.assertEqual(self._mirror(_META, dst, old_dir=reported), [])

    def test_moved_file_does_not_cover_for_unlisted_entry(self) -> None:
        # old/movie.nfo 会被移到根目录复用；old/ 里平铺接口漏列了另一个文件
        def moved(ids, cid, check_conflict=True):
            return {"moved_fids": ids}

        def unknown(ids, cid, check_conflict=True):
            raise RuntimeError("timeout after the files were moved")

        def instant_upload(engine, item) -> None:  # 移动结果不明的项随后秒传成功
            with engine._db_lock:
                engine._conn.execute("UPDATE rapid_job_items SET state = 'exists' WHERE id = ?", (item["id"],))
                engine._conn.commit()

        dst = [("f1", "movie.nfo", 1)]
        for move, reported, expected in ((moved, 1, []), (unknown, 1, []), (moved, 0, ["100"])):
            with self.subTest(move=move.__name__, reported=reported):
                with mock.patch.object(re_mod.RapidEngine, "_process_one_item", instant_upload):
                    got = self._mirror(_META, dst, old_dir=(reported, 0), in_old="f1", batch_move=move)
                self.assertEqual(got, expected)

    def test_surplus_dir_with_matching_totals_still_prunes(self) -> None:
        dst = [("f1", "movie.nfo", 1), ("f3", "old.nfo", 1)]
        self.assertEqual(self._mirror(_META, dst, old_dir=(0, 0)), ["f3", "100"])

    def test_short_target_listing_holds_prune(self) -> None:
        dst = [("f1", "movie.nfo", 1), ("f3", "old.nfo", 1)]
        self.assertEqual(self._mirror(_META, dst, missing=1), [])

    def test_target_file_without_listed_parent_holds_prune(self) -> None:
        dst = [("f1", "movie.nfo", 1), ("f2", "lost.nfo", 1), ("f3", "old.nfo", 1)]
        self.assertEqual(self._mirror(_META, dst, lost_dir=True), [])

    def test_recently_written_target_respects_min_age(self) -> None:
        dst = [("f1", "movie.nfo", 1), ("f2", "old.nfo", 1), ("f3", "fresh.nfo", 2**31)]
        self.assertEqual(self._mirror({"min_age_sec": 600}, dst), ["f2"])


class DefaultSyncModeTests(_Base):
    def test_new_rule_defaults_to_copy_and_existing_rule_keeps_mode(self) -> None:
        payload = {
            "name": "r1",
            "src_endpoint": {"kind": "local", "path": str(self.src)},
            "dst_endpoint": {"kind": "local", "path": str(self.dst)},
        }
        conn = connect(self.cfg.db_path)
        self.addCleanup(conn.close)
        self.assertEqual(backup_rule_create(conn, payload)["sync_mode"], "copy")
        old = backup_rule_create(conn, {**payload, "name": "r2", "sync_mode": "sync"})
        self.assertEqual(backup_rule_update(conn, old["id"], {"name": "r2b"})["sync_mode"], "sync")
        self.assertEqual(backup_rule_update(conn, old["id"], {"sync_mode": None})["sync_mode"], "sync")

    def test_web_form_defaults_to_copy(self) -> None:
        static = Path(te.__file__).resolve().parents[1] / "web" / "static"
        self.assertIn('id="bkRSyncMode" data-val="copy"', (static / "index.html").read_text(encoding="utf-8"))
        self.assertIn('setSegVal("#bkRSyncMode", "sm", "copy")', (static / "backup.js").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
