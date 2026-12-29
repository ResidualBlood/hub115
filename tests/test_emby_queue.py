from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock, patch

from hub115.core.config import EmbyCfg
from hub115.core.db import MIGRATIONS, connect, emby_enqueue, emby_list_pending
from hub115.sync.emby import EmbyQueue


class EmbyQueueTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db_path = self.root / "hub.db"
        self.conn = connect(self.db_path)
        self.addCleanup(self.conn.close)
        self.other = connect(self.db_path)
        self.addCleanup(self.other.close)
        self.queue = EmbyQueue(EmbyCfg(enabled=True, batch_size=1))
        http = patch("hub115.sync.emby.urllib.request.urlopen")
        self.http = http.start()
        self.addCleanup(http.stop)
        self.http.return_value = self.response()

    @staticmethod
    def response():
        response = MagicMock()
        response.__enter__.return_value.status = 204
        return response

    def enqueue(self, path, kind="Created", *, mapping_id=1, conn=None):
        local_parent = self.root / Path(path).parent.name
        local_parent.mkdir(exist_ok=True)
        emby_enqueue(conn or self.conn, [(path, mapping_id, kind, True, str(local_parent))])

    def updates(self):
        return [update for call in self.http.call_args_list for update in json.loads(call.args[0].data)["Updates"]]

    def test_success_preserves_change_enqueued_in_flight_in_same_second(self):
        path = "/emby/show/a.strm"

        def notify(*args, **kwargs):
            self.assertFalse(self.conn.in_transaction)
            self.enqueue(path, "Deleted", conn=self.other)
            return self.response()

        self.http.side_effect = notify
        with patch("hub115.core.db.time.time", return_value=100):
            self.enqueue(path)
            self.assertEqual(self.queue.flush(self.conn, force=True), (True, 1, "ok"))
        self.assertEqual(self.updates(), [{"Path": path, "UpdateType": "Created"}])
        self.assertEqual([(r["path"], r["kind"], r["last_at"]) for r in emby_list_pending(self.other)],
                         [(path, "Modified", 100)])
        self.http.side_effect = None
        self.assertEqual(self.queue.flush(self.other, force=True), (True, 1, "ok"))
        self.assertEqual(self.updates()[-1], {"Path": path, "UpdateType": "Modified"})
        self.assertEqual(emby_list_pending(self.conn), [])

    def test_overlapping_flushes_on_separate_connections_send_once(self):
        self.enqueue("/emby/show/a.strm")
        other_queue = EmbyQueue(EmbyCfg(enabled=True))
        second_result = []

        def notify(*args, **kwargs):
            if self.http.call_count == 1:
                second_result.append(other_queue.flush(self.other, force=True))
            return self.response()

        self.http.side_effect = notify
        self.assertEqual(self.queue.flush(self.conn, force=True), (True, 1, "ok"))
        self.assertEqual(self.http.call_count, 1)
        self.assertEqual(second_result[0][:2], (True, 0))
        self.assertEqual(emby_list_pending(self.other), [])

    def test_http_failure_and_timeout_release_claim_for_retry(self):
        for error in (urllib.error.HTTPError("http://emby", 503, "busy", None, None), TimeoutError("late")):
            with self.subTest(error=type(error).__name__):
                path = "/emby/show/a.strm"
                self.enqueue(path)
                self.http.side_effect = error
                self.assertEqual(self.queue.flush(self.conn, force=True)[:2], (False, 0))
                self.assertEqual([r["path"] for r in emby_list_pending(self.other)], [path])
                self.http.side_effect = None
                self.assertEqual(self.queue.flush(self.other, force=True), (True, 1, "ok"))
                self.assertEqual(emby_list_pending(self.conn), [])

    def test_excluded_mapping_neither_claimed_nor_folded(self):
        active = "/emby/show/a.strm"
        excluded = "/emby/show/b.strm"
        self.enqueue(active)
        self.enqueue(excluded, mapping_id=2)
        self.assertEqual(self.queue.flush(self.conn, force=True, exclude_mapping_ids={2}), (True, 1, "ok"))
        self.assertEqual([r["path"] for r in emby_list_pending(self.other)], [excluded])
        self.assertEqual(self.queue.flush(self.conn, force=True, exclude_mapping_ids={2}),
                         (True, 0, "deferred_by_job"))
        self.assertEqual(self.queue.flush(self.other, force=True), (True, 1, "ok"))
        self.assertEqual([update["Path"] for update in self.updates()], [active, excluded])

    def test_folded_paths_wait_for_success_of_their_representative(self):
        first = "/emby/first/a.strm"
        representative = "/emby/show/a.strm"
        folded = "/emby/show/b.strm"
        for path in (first, representative, folded):
            self.enqueue(path)

        self.assertEqual(self.queue.flush(self.conn, force=True, single_batch=True), (True, 1, "ok"))
        self.assertEqual([r["path"] for r in emby_list_pending(self.other)], [representative, folded])

        self.http.side_effect = TimeoutError("late")
        self.assertEqual(self.queue.flush(self.other, force=True)[:2], (False, 0))
        self.assertEqual([r["path"] for r in emby_list_pending(self.conn)], [representative, folded])

        def notify(*args, **kwargs):
            self.enqueue(folded, "Deleted", conn=self.other)
            return self.response()

        self.http.side_effect = notify
        self.assertEqual(self.queue.flush(self.conn, force=True), (True, 1, "ok"))
        self.assertEqual([(r["path"], r["kind"]) for r in emby_list_pending(self.other)], [(folded, "Modified")])

    def test_partial_success_retries_only_unsent_rows(self):
        first = "/emby/first/a.strm"
        second = "/emby/show/b.strm"
        self.enqueue(first)
        self.enqueue(second)
        self.http.side_effect = [self.response(), TimeoutError("late")]
        with patch("hub115.sync.emby.time.sleep"):
            self.assertEqual(self.queue.flush(self.conn, force=True)[:2], (False, 1))
        self.assertEqual([r["path"] for r in emby_list_pending(self.other)], [second])
        self.http.side_effect = None
        self.assertEqual(self.queue.flush(self.other, force=True), (True, 1, "ok"))
        self.assertEqual([update["Path"] for update in self.updates()], [first, second, second])

    def test_recovers_claim_after_sender_process_exits(self):
        self.enqueue("/emby/show/a.strm")
        script = """
import os
import sys
from pathlib import Path
from unittest.mock import patch
from hub115.core.config import EmbyCfg
from hub115.core.db import connect
from hub115.sync.emby import EmbyQueue
with patch('hub115.sync.emby.urllib.request.urlopen', side_effect=lambda *a, **k: os._exit(17)):
    EmbyQueue(EmbyCfg(enabled=True)).flush(connect(Path(sys.argv[1])), force=True)
"""
        child = subprocess.run([sys.executable, "-B", "-c", script, str(self.db_path)], timeout=10)
        self.assertEqual(child.returncode, 17)
        self.assertIsNotNone(self.conn.execute("SELECT claim_token FROM emby_pending").fetchone()[0])
        self.assertEqual(self.queue.flush(self.conn, force=True), (True, 1, "ok"))
        self.assertEqual(emby_list_pending(self.other), [])

    def test_v10_migration_preserves_pending_rows_and_legacy_writes(self):
        legacy_path = self.root / "legacy.db"
        old_path = "/emby/show/old.strm"
        legacy_insert = (
            "INSERT INTO emby_pending(path, mapping_id, kind, is_file, local_path, first_at, last_at) "
            "VALUES (?, 1, 'Created', 1, ?, 100, 101)"
        )
        with closing(sqlite3.connect(legacy_path)) as conn:
            for version, sql in MIGRATIONS:
                if version <= 10:
                    conn.executescript(sql)
            conn.execute("PRAGMA user_version = 10")
            conn.execute(legacy_insert, (old_path, str(self.root)))
            conn.commit()

        with closing(connect(legacy_path)) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 10)
            self.assertEqual([(r["path"], r["first_at"], r["last_at"]) for r in emby_list_pending(conn)],
                             [(old_path, 100, 101)])
            self.assertEqual(self.queue.flush(conn, now_ts=105), (True, 0, "debouncing(1)"))
            self.assertEqual(self.queue.flush(conn, now_ts=161), (True, 1, "ok"))
            new_path = "/emby/show/new.strm"
            conn.execute(legacy_insert, (new_path, str(self.root)))
            self.assertEqual(self.queue.flush(conn, force=True), (True, 1, "ok"))
            self.assertEqual([update["Path"] for update in self.updates()], [old_path, new_path])
