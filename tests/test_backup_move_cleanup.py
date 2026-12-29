# -*- coding: utf-8 -*-

from __future__ import annotations

import hashlib
import os
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest import mock

import hub115.backup.transfer_engine as te
from hub115.core.db import MIGRATIONS, connect, ensure_schema
from hub115.rapid.dao import rapid_job_create
from hub115.storages.local_driver import LocalStorageDriver
from test_backup_mirror_prune import _Base, _files, _write


class MoveCleanupTests(_Base):
    def setUp(self) -> None:
        super().setUp()
        self.source = LocalStorageDriver(
            SimpleNamespace(name="source", options={}, root_path=str(self.src)),
            te.LocalBrowseService(lambda: self.cfg),
        )
        patcher = mock.patch.object(te.StorageBrowseService, "get_driver", return_value=self.source)
        self.addCleanup(patcher.stop)
        patcher.start()

    def test_existing_v10_database_gets_snapshot_column_without_version_bump(self) -> None:
        with closing(sqlite3.connect(self.cfg.db_path, isolation_level=None)) as legacy:
            legacy.execute("PRAGMA foreign_keys=ON")
            for version, sql in MIGRATIONS:
                if version <= 10:
                    legacy.executescript(sql)
            legacy.execute("PRAGMA user_version=10")
            jid = rapid_job_create(
                legacy, drive_id=None, drive_name="legacy", src_items=[],
                dst_cid="0", dst_path="/", options={},
            )
            legacy.execute(
                "INSERT INTO rapid_job_items(job_id, gd_id, rel_dir, name, size, state, updated_at) "
                "VALUES (?, 'album/A', 'album', 'A', 10, 'ok', 1)", (jid,),
            )
            self.assertNotIn("move_source_snapshot", {row[1] for row in legacy.execute("PRAGMA table_info(rapid_job_items)")})

        with closing(connect(self.cfg.db_path)) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 10)
            row = conn.execute(
                "SELECT gd_id, size, state, move_source_snapshot FROM rapid_job_items WHERE job_id=?", (jid,),
            ).fetchone()
            self.assertEqual(tuple(row), ("album/A", 10, "ok", ""))
            snapshot = '{"version":[1,2,3,4]}'
            conn.execute("UPDATE rapid_job_items SET move_source_snapshot=? WHERE job_id=?", (snapshot, jid))
            self.assertEqual(ensure_schema(conn), 10)
            self.assertEqual(conn.execute(
                "SELECT move_source_snapshot FROM rapid_job_items WHERE job_id=?", (jid,),
            ).fetchone()[0], snapshot)

    def _move_job(self, *, move: bool = True) -> int:
        return self._job(
            {"kind": "local", "mount_id": 1, "id": "", "path": "/"},
            {"kind": "local", "path": str(self.dst)},
            selected_items=[{"id": "album", "name": "album", "is_dir": True}],
            sync_mode="copy", move_delete_source=move, clean_empty_dirs=False, concurrency=1,
        )

    def _run_after_transfer(self, jid: int, callback) -> dict:
        save = te.UniversalTransferEngine._save_item_state

        def save_then_change(engine, *args, **kwargs):
            result = save(engine, *args, **kwargs)
            if kwargs.get("state") == "ok":
                callback()
            return result

        with mock.patch.object(te.UniversalTransferEngine, "_save_item_state", save_then_change):
            return self._run(jid)

    def test_new_file_during_transfer_is_kept(self) -> None:
        _write(self.src, "album/sub/A")
        job = self._run_after_transfer(self._move_job(), lambda: _write(self.src, "album/sub/B"))
        self.assertEqual(_files(self.src), {"album/sub/B"})
        self.assertEqual(_files(self.dst), {"album/sub/A"})
        self.assertTrue(job["error"])
        self.assertEqual(job["sync_stats"]["move_cleanup"]["files_deleted"], 1)

    def test_replacement_with_same_size_and_mtime_is_kept(self) -> None:
        _write(self.src, "album/A")
        src_file = self.src / "album/A"

        def replace_source() -> None:
            st = src_file.stat()
            replacement = self.src / "new"
            replacement.write_bytes(b"y" * st.st_size)
            os.utime(replacement, ns=(st.st_atime_ns, st.st_mtime_ns))
            replacement.replace(src_file)

        job = self._run_after_transfer(self._move_job(), replace_source)
        self.assertEqual(src_file.read_bytes(), b"y" * 10)
        self.assertEqual((self.dst / "album/A").read_bytes(), b"x" * 10)
        self.assertTrue(job["error"])
        self.assertEqual(job["sync_stats"]["move_cleanup"]["files_retained"], 1)

    def test_in_place_change_with_restored_mtime_is_kept(self) -> None:
        _write(self.src, "album/A")
        src_file = self.src / "album/A"

        def change_source() -> None:
            st = src_file.stat()
            src_file.write_bytes(b"y" * st.st_size)
            os.utime(src_file, ns=(st.st_atime_ns, st.st_mtime_ns))

        job = self._run_after_transfer(self._move_job(), change_source)
        self.assertEqual(src_file.read_bytes(), b"y" * 10)
        self.assertEqual((self.dst / "album/A").read_bytes(), b"x" * 10)
        self.assertEqual(job["sync_stats"]["move_cleanup"]["files_retained"], 1)

    def test_new_file_while_paused_is_kept_on_resume(self) -> None:
        _write(self.src, "album/A")
        jid = self._move_job()

        def pause() -> None:
            conn = connect(self.cfg.db_path)
            try:
                conn.execute("UPDATE rapid_jobs SET control='pause' WHERE id=?", (jid,))
            finally:
                conn.close()

        self.assertEqual(self._run_after_transfer(jid, pause)["state"], "paused")
        self.assertEqual(_files(self.src), {"album/A"})
        _write(self.src, "album/B")
        job = self._run(jid)
        self.assertEqual(job["state"], "done")
        self.assertEqual(_files(self.src), {"album/B"})
        self.assertEqual(_files(self.dst), {"album/A"})
        self.assertTrue(job["error"])

    def test_success_removes_files_and_empty_children(self) -> None:
        _write(self.src, "album/sub/nested/A", "album/B")
        (self.src / "album/empty").mkdir()
        job = self._run(self._move_job())
        self.assertEqual(list((self.src / "album").iterdir()), [])
        self.assertEqual(_files(self.dst), {"album/sub/nested/A", "album/B"})
        self.assertEqual(job["error"], "")
        self.assertEqual(job["sync_stats"]["move_cleanup"]["dirs_deleted"], 3)

    def test_same_size_skip_does_not_allow_source_cleanup(self) -> None:
        _write(self.src, "album/A")
        _write(self.dst, "album/A")
        (self.dst / "album/A").write_bytes(b"y" * 10)
        jid = self._move_job()
        with connect(self.cfg.db_path) as conn:
            conn.execute(
                "UPDATE rapid_jobs SET options_json=json_set(options_json, '$.conflict', 'skip') WHERE id=?",
                (jid,),
            )
        conn.close()
        job = self._run(jid)
        self.assertEqual((self.src / "album/A").read_bytes(), b"x" * 10)
        self.assertEqual((self.dst / "album/A").read_bytes(), b"y" * 10)
        self.assertEqual(job["sync_stats"]["move_cleanup"]["files_retained"], 1)

    def test_file_replaced_with_directory_before_unlink_keeps_children(self) -> None:
        _write(self.src, "album/A")
        unlink = self.source.unlink

        def replace_with_directory(path: str) -> None:
            (self.src / path).rename(self.tmp / "original")
            _write(self.src, f"{path}/new")
            unlink(path)

        with mock.patch.object(self.source, "unlink", side_effect=replace_with_directory):
            job = self._run(self._move_job())
        self.assertEqual(_files(self.src), {"album/A/new"})
        self.assertEqual(_files(self.dst), {"album/A"})
        self.assertEqual(job["sync_stats"]["move_cleanup"]["files_failed"], 1)
        self.assertIn("文件清理失败 1", job["error"])

    def test_copy_preserves_files_and_directories(self) -> None:
        _write(self.src, "album/sub/A")
        (self.src / "album/empty").mkdir()
        with mock.patch.object(self.source, "delete", wraps=self.source.delete) as delete, mock.patch.object(
            self.source, "rmdir", wraps=self.source.rmdir,
        ) as rmdir, mock.patch.object(self.source, "unlink", wraps=self.source.unlink) as unlink:
            job = self._run(self._move_job(move=False))
        delete.assert_not_called()
        rmdir.assert_not_called()
        unlink.assert_not_called()
        self.assertEqual(_files(self.src), {"album/sub/A"})
        self.assertTrue((self.src / "album/empty").is_dir())
        self.assertEqual(_files(self.dst), {"album/sub/A"})
        self.assertEqual(job["error"], "")
        self.assertNotIn("move_cleanup", job["sync_stats"])

    def test_115_deletes_only_the_confirmed_file_id_and_keeps_directories(self) -> None:
        content = b"x" * 10
        sha1 = hashlib.sha1(content).hexdigest().upper()
        scanned = [
            dict(id=fid, parent_id="10", name=name, size=len(content), mtime=123, sha1=sha1, pickcode=f"pc{fid}")
            for fid, name in (("20", "A"), ("21", "B"))
        ]
        live = {f["id"]: dict(f, is_dir=False) for f in scanned}
        live["21"]["mtime"] += 1
        live["22"] = dict(live["21"], id="22", name="new")

        def delete(ids):
            for fid in ids:
                del live[fid]
            return {"deleted_fids": ids}

        api = SimpleNamespace(
            list_dirs_flat=lambda _: [],
            list_files_flat=lambda _: (scanned, [], len(scanned)),
            get_item_info=live.__getitem__,
            batch_delete=mock.Mock(side_effect=delete),
        )
        jid = self._job(
            {"kind": "115", "id": "10", "path": "/album"},
            {"kind": "local", "path": str(self.dst)},
            selected_items=[{"id": "10", "name": "album", "is_dir": True}],
            sync_mode="copy", move_delete_source=True, clean_empty_dirs=False,
        )

        def fake_client(engine, _account):
            return api, None, "test"

        def open_source(engine, _src_id, _size):
            def read(offset, length, buf):
                chunk = content[offset:offset + length]
                buf[:len(chunk)] = chunk
                return len(chunk)
            return read, lambda: None

        with mock.patch.object(te.UniversalTransferEngine, "_make_115_client", fake_client), mock.patch.object(
            te.UniversalTransferEngine, "_open_src_reader", open_source,
        ):
            job = self._run(jid)
        api.batch_delete.assert_called_once_with(["20"])
        self.assertEqual(set(live), {"21", "22"})
        self.assertEqual(_files(self.dst), {"album/A", "album/B"})
        self.assertEqual(job["sync_stats"]["move_cleanup"]["files_retained"], 1)
        self.assertEqual(job["sync_stats"]["move_cleanup"]["dirs_retained"], 1)
