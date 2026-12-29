# -*- coding: utf-8 -*-

from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from hub115.backup.transfer_engine import UniversalTransferEngine
from hub115.core.config import MappingCfg
from hub115.core.db import connect, fs_ops_get
from hub115.drive.linkage import apply_pending_fs_ops
from hub115.rapid.dao import rapid_job_create
from hub115.rapid.engine import RapidEngine
from test_pr7_life_consistency_guards import _make_cfg, _seed


class FsOpsFinalizeTests(unittest.TestCase):
    @contextmanager
    def job(self, engine_class):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp, mappings=(MappingCfg(name="backup", cloud="10", local_root=tmp / "backup"),))
            path = cfg.db_path
            with closing(connect(path)) as conn:
                job_id = rapid_job_create(
                    conn, drive_id=None, drive_name="", src_items=[], dst_cid="10",
                    dst_path="/backup", options={},
                )
                conn.execute("UPDATE rapid_jobs SET state='done', error='已有任务提示' WHERE id=?", (job_id,))
                conn.execute(
                    "INSERT INTO rapid_job_items(job_id, gd_id, rel_dir, name, state, fid, updated_at) "
                    "VALUES (?, 'source', '', 'file.mkv', 'ok', '42', 0)",
                    (job_id,),
                )
                logs = []
                engine = engine_class(cfg, job_id, logger=logs.append)
                engine._conn = conn
                engine._target_mappings = ["backup"]
                if engine_class is RapidEngine:
                    engine._controlled = True
                    batch = engine._fs_pending_items
                else:
                    batch = engine._fs_ops_buf
                batch.append({"fid": "42", "name": "file.mkv"})
                yield path, conn, engine, logs

    def test_writer_lock_is_retried_and_tail_committed_once(self):
        for engine_class in (UniversalTransferEngine, RapidEngine):
            with self.subTest(engine=engine_class.__name__), self.job(engine_class) as (path, conn, engine, logs):
                with closing(connect(path)) as writer:
                    conn.execute("PRAGMA busy_timeout=5")
                    writer.execute("BEGIN IMMEDIATE")
                    attempts = []

                    def release_on_retry(sql):
                        if sql == "BEGIN IMMEDIATE":
                            attempts.append(sql)
                            if len(attempts) == 2:
                                writer.execute("COMMIT")

                    conn.set_trace_callback(release_on_retry)
                    try:
                        engine._finalize_fs_ops()
                    finally:
                        conn.set_trace_callback(None)

                self.assertEqual(len(attempts), 2)
                self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], 5)
                with closing(connect(path, readonly=True)) as reader:
                    rows = reader.execute("SELECT op, payload, cloud_state, local_state FROM fs_ops").fetchall()
                    self.assertEqual(len(rows), 1)
                    op, payload, cloud, local = rows[0]
                    self.assertEqual((op, cloud, local), ("upload", "done", "queued"))
                    self.assertEqual(json.loads(payload)["items"], [{"fid": "42", "name": "file.mkv"}])
                    self.assertTrue(json.loads(payload)["flush_all_emby"])
                    self.assertEqual(reader.execute("SELECT fs_ops_seq FROM rapid_jobs").fetchone()[0], 1)
                self.assertFalse(logs)

    def test_persistent_failure_is_reported_and_rolls_back_batch(self):
        cases = (
            ("fs_ops", "INSERT", "WHEN NEW.payload LIKE '%file.mkv%'", "disk full"),
            ("rapid_jobs", "UPDATE OF fs_ops_seq", "", "sequence write failed"),
        )
        for engine_class in (UniversalTransferEngine, RapidEngine):
            for table, event, condition, reason in cases:
                with self.subTest(engine=engine_class.__name__, reason=reason), self.job(engine_class) as (
                    path, conn, engine, logs,
                ):
                    conn.execute(
                        f"CREATE TEMP TRIGGER reject_write BEFORE {event} ON {table} {condition} "
                        f"BEGIN SELECT RAISE(ABORT, '{reason}'); END"
                    )
                    engine._fs_emby_deferred = True
                    engine._finalize_fs_ops()

                    with closing(connect(path, readonly=True)) as reader:
                        rows = reader.execute("SELECT op FROM fs_ops").fetchall()
                        job = reader.execute("SELECT state, fs_ops_seq, error FROM rapid_jobs").fetchone()
                        item = reader.execute("SELECT state, fid FROM rapid_job_items").fetchone()
                    self.assertEqual(rows, [])
                    self.assertEqual((job["state"], job["fs_ops_seq"]), ("done", 0))
                    self.assertEqual(tuple(item), ("ok", "42"))
                    self.assertIn("已有任务提示", job["error"])
                    self.assertIn("联动", job["error"])
                    self.assertIn(reason, job["error"])
                    self.assertIn("未落盘", "\n".join(logs))
                    self.assertNotIn("已回退待重试", "\n".join(logs))

    def test_failure_is_logged_even_when_job_error_cannot_be_written(self):
        for engine_class in (UniversalTransferEngine, RapidEngine):
            with self.subTest(engine=engine_class.__name__), self.job(engine_class) as (_, conn, engine, logs):
                conn.executescript("""
                    CREATE TEMP TRIGGER reject_upload BEFORE INSERT ON fs_ops
                    BEGIN SELECT RAISE(ABORT, 'disk full'); END;
                    CREATE TEMP TRIGGER reject_warning BEFORE UPDATE OF error ON rapid_jobs
                    BEGIN SELECT RAISE(ABORT, 'warning write failed'); END;
                """)
                engine._finalize_fs_ops()

                self.assertEqual(conn.execute("SELECT COUNT(*) FROM fs_ops").fetchone()[0], 0)
                self.assertEqual(len(logs), 1)
                self.assertIn("1 条变更未落盘", logs[0])
                self.assertIn("disk full", logs[0])
                self.assertIn("warning write failed", logs[0])

    def test_empty_tail_flushes_only_previously_deferred_work(self):
        for engine_class in (UniversalTransferEngine, RapidEngine):
            with self.subTest(engine=engine_class.__name__), self.job(engine_class) as (_, conn, engine, logs):
                if engine_class is RapidEngine:
                    engine._fs_pending_items.clear()
                else:
                    engine._fs_ops_buf.clear()
                engine._finalize_fs_ops()
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM fs_ops").fetchone()[0], 0)
                self.assertEqual(conn.execute("SELECT fs_ops_seq FROM rapid_jobs").fetchone()[0], 0)

                engine._fs_emby_deferred = True
                engine._finalize_fs_ops()
                rows = conn.execute("SELECT id, op, payload FROM fs_ops").fetchall()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["op"], "upload")
                payload = json.loads(rows[0]["payload"])
                self.assertTrue(payload["flush_all_emby"])
                self.assertTrue(payload["emby_flush"])
                self.assertEqual(payload["items"], [])
                self.assertEqual(conn.execute("SELECT fs_ops_seq FROM rapid_jobs").fetchone()[0], 1)
                self.assertFalse(engine._fs_emby_deferred)
                self.assertFalse(logs)
                cfg = replace(engine._cfg, emby=replace(engine._cfg.emby, enabled=True))
                mapping = cfg.mappings[0]
                _seed(cfg, mapping, {}, cid=mapping.cloud)
                with patch("hub115.drive.linkage.EmbyQueue.flush", return_value=(True, 1, "ok")) as flush:
                    result = apply_pending_fs_ops(cfg)
                self.assertEqual((result["applied"], result["emby_sent"]), (1, 1))
                flush.assert_called_once()
                self.assertTrue(flush.call_args.kwargs["force"])
                self.assertFalse(flush.call_args.kwargs["single_batch"])
                self.assertEqual(fs_ops_get(conn, rows[0]["id"])["local_detail"], {"emby_flush": True})
