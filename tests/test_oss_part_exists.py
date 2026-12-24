# -*- coding: utf-8 -*-
"""分片已落盘但响应丢失：重发得 409 PartAlreadyExist 时按 ListParts 对账，内容一致才算已上传。"""

from __future__ import annotations

import hashlib
import io
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from fake115 import Base
from fake_oss import FakeOss, token

from api115 import OssError, OssMultipartClient
from hub115.core.db import connect
from hub115.rapid.budget import ByteRateLimiter, TransferBudget
from hub115.rapid.quota import QuotaLedger
from hub115.rapid.transfer import StreamingUploader

MB = 1024 * 1024
PART = 8 * MB
INIT = {"status": 1, "bucket": "bkt", "object": "obj", "callback": {"callback": "{}", "callback_var": "{}"}}


class ClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self.oss = FakeOss().start(self)
        self.client = OssMultipartClient(token)
        self.addCleanup(self.client.close)
        self.uid = self.client.initiate("bkt", "obj")
        self.data = os.urandom(MB)

    def put(self, **kw) -> str:
        return self.client.upload_part("bkt", "obj", self.uid, 1, self.data, **kw)

    def etag(self) -> str:
        return f'"{hashlib.md5(self.data).hexdigest().upper()}"'

    def test_response_lost_by_disconnect(self) -> None:
        self.oss.faults[1] = "drop"
        self.assertEqual(self.put(), self.etag())
        self.assertEqual((len(self.oss.puts), self.oss.lists), (2, 1))

    def test_response_never_arrives(self) -> None:
        self.oss.faults[1] = "hang"
        self.assertEqual(self.put(timeout=0.5), self.etag())

    def assert_rejected(self) -> OssError:
        with self.assertRaises(OssError) as cm:
            self.put()
        self.assertIn("对账", str(cm.exception))
        self.assertEqual((len(self.oss.puts), self.oss.lists), (2, 1))
        return cm.exception

    def test_different_content_is_not_success(self) -> None:
        self.oss.faults[1] = "corrupt"
        self.assertEqual(self.assert_rejected().oss_code, "PartAlreadyExist")

    def test_part_missing_from_list_is_not_success(self) -> None:
        self.oss.faults[1] = "vanish"
        with self.assertRaises(OssError) as cm:
            self.put()
        self.assertIn("对账", str(cm.exception))
        self.assertEqual((len(self.oss.puts), self.oss.lists), (1, 1))

    def test_list_parts_failure_is_not_success(self) -> None:
        self.oss.faults[1], self.oss.list_error = "drop", 400
        exc = self.assert_rejected()
        self.assertEqual((exc.status_code, exc.oss_code), (400, "InvalidArgument"))


class _Gd:
    def __init__(self, data: bytes) -> None:
        self.data = data

    def open_stream(self, _fid, offset=0, **_k):
        stream = io.BytesIO(self.data[offset:])
        stream.abort = stream.close
        return stream


class _Api:
    def upload_init_full(self, **_k):
        return dict(INIT)


class StreamingTests(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.conn = connect(Path(td.name) / "t.db", check_same_thread=False)
        self.addCleanup(self.conn.close)
        self.conn.execute("PRAGMA foreign_keys=OFF")
        self.oss = FakeOss().start(self)
        self.client = OssMultipartClient(token)
        self.addCleanup(self.client.close)
        self.quota = QuotaLedger()
        self.ctrl = ""

    def uploader(self, data: bytes) -> StreamingUploader:
        return StreamingUploader(
            conn=self.conn, db_lock=threading.Lock(), api=_Api(), oss=self.client, gd=_Gd(data), quota=self.quota,
            budget=TransferBudget(), rate_limiter=ByteRateLimiter(0), uid="1", job_id=1, preferred_part_mb=8,
            stop_event=threading.Event(), read_control_fn=lambda: self.ctrl,
        )

    def run_item(self, data: bytes):
        return self.uploader(data).transfer_item(
            item_id=1, gd_id="g", upload_name="f.bin", dst_cid="1", size=len(data),
            sha1=hashlib.sha1(data).hexdigest(),
        )

    def states(self) -> list[str]:
        return [r[0] for r in self.conn.execute("SELECT state FROM upload_sessions ORDER BY id")]

    def quota_used(self) -> int:
        return self.conn.execute("SELECT COALESCE(SUM(bytes), 0) FROM upload_quota_buckets").fetchone()[0]

    def assert_uploaded(self, result, data: bytes) -> None:
        self.assertEqual(result.status, "uploaded", result.reason)
        self.assertEqual(self.oss.objects, [data])
        self.assertEqual(self.quota_used(), sum(n for _, _, n in self.oss.puts))

    def test_single_part_file(self) -> None:
        data = os.urandom(5 * MB)
        self.oss.faults[1] = "drop"
        self.assert_uploaded(self.run_item(data), data)

    def test_last_part(self) -> None:
        data = os.urandom(2 * PART + MB)
        self.oss.faults[3] = "drop"
        self.assert_uploaded(self.run_item(data), data)
        self.assertEqual([p for _, p, _ in self.oss.puts], [1, 2, 3, 3])

    def seed_session(self, data: bytes, remote: list[bytes], recorded: int) -> None:
        uid = self.client.initiate("bkt", "obj")
        for number, chunk in enumerate(remote, 1):
            self.client.upload_part("bkt", "obj", uid, number, chunk)
        up = self.uploader(data)
        sid = up._create_session_row(
            item_id=1, bucket="bkt", obj_key="obj", upload_id=uid, callback={**INIT["callback"], "_oss_seq_sha1": True},
            part_size=PART, size=len(data), sha1=hashlib.sha1(data).hexdigest().upper(),
        )
        for number, chunk in enumerate(remote[:recorded], 1):
            up._record_part_done(sid, 1, number, hashlib.md5(chunk).hexdigest(), len(chunk), "")
        self.oss.puts.clear()

    def test_resume_with_one_more_part_on_oss_than_recorded(self) -> None:
        data = os.urandom(2 * PART + MB)
        self.seed_session(data, [data[:PART], data[PART : 2 * PART]], recorded=1)
        result = self.run_item(data)
        self.assertEqual(result.status, "uploaded", result.reason)
        self.assertEqual(self.oss.objects, [data])
        self.assertEqual([p for _, p, _ in self.oss.puts], [3])

    def test_unusable_session_is_dropped_and_next_run_starts_clean(self) -> None:
        data = os.urandom(PART + MB)
        self.seed_session(data, [data[:MB]], recorded=0)
        first = self.run_item(data)
        self.assertEqual((first.status, self.states(), self.oss.aborted), ("failed", ["aborted"], ["u1"]))
        self.assert_clean_rerun(data)

    def test_mismatched_part_drops_session(self) -> None:
        data = os.urandom(PART + MB)
        self.oss.faults[1] = "corrupt"
        first = self.run_item(data)
        self.assertEqual((first.status, self.states(), self.oss.objects), ("failed", ["aborted"], []))
        self.assertIn("不一致", first.reason)
        self.assert_clean_rerun(data)

    def assert_clean_rerun(self, data: bytes) -> None:
        second = self.run_item(data)
        self.assertEqual(second.status, "uploaded", second.reason)
        self.assertEqual(self.oss.objects, [data])

    def test_list_parts_failure_keeps_session_for_resume(self) -> None:
        data = os.urandom(PART + MB)
        self.oss.faults[1], self.oss.list_error = "drop", 400
        first = self.run_item(data)
        self.assertEqual((first.status, self.states(), self.oss.aborted), ("failed", ["active"], []))
        self.assertIn("对账", first.reason)
        self.oss.list_error = 0
        self.oss.puts.clear()
        self.assert_clean_rerun(data)
        self.assertEqual([p for _, p, _ in self.oss.puts], [2])

    def test_daily_quota_stops_resend_and_resume_skips_stored_part(self) -> None:
        data = os.urandom(PART + MB)
        self.oss.faults[1] = "drop"
        self.conn.execute(
            "INSERT INTO upload_quota_buckets(uid, minute_ts, bytes) VALUES ('1', ?, ?)",
            (int(time.time()) // 60 * 60, self.quota.limit_bytes - 12 * MB),
        )
        with mock.patch.object(self.quota, "reserve_file", return_value=(1, 0)):
            first = self.run_item(data)
        self.assertEqual((first.status, first.bytes_sent, len(self.oss.puts)), ("quota_deferred", PART, 1))
        self.conn.execute("DELETE FROM upload_quota_buckets")
        self.oss.puts.clear()
        self.assert_clean_rerun(data)
        self.assertEqual([p for _, p, _ in self.oss.puts], [2])

    def test_cancel_after_reconciled_part(self) -> None:
        data = os.urandom(5 * PART)
        self.oss.faults[1] = "drop"
        real = self.client.list_parts

        def cancel_while_listing(*args):
            self.ctrl = "cancel"
            return real(*args)

        with mock.patch.object(self.client, "list_parts", cancel_while_listing):
            result = self.run_item(data)
        self.assertEqual((result.status, self.states(), self.oss.objects), ("cancelled", ["aborted"], []))


class LocalBackupTests(Base):
    def setUp(self) -> None:
        super().setUp()
        self.oss = FakeOss().start(self)
        self.data = os.urandom(5 * MB)
        (self.src / "big.bin").write_bytes(self.data)

    def _client(self, account_id: int):
        api, gate, uid = super()._client(account_id)
        api.upload_init_full = _Api().upload_init_full
        api.get_upload_token = lambda force_refresh=False: token()
        return api, gate, uid

    def reason(self, jid: int) -> str:
        conn: sqlite3.Connection = connect(self.cfg.db_path)
        try:
            return conn.execute("SELECT reason FROM rapid_job_items WHERE job_id=?", (jid,)).fetchone()[0]
        finally:
            conn.close()

    def test_local_to_115_survives_lost_response(self) -> None:
        self.oss.faults[1] = "drop"
        jid = self._make()
        job = self._exec(jid)
        self.assertEqual(job["items"], {"big.bin": "ok"}, self.reason(jid))
        self.assertEqual(self.oss.objects, [self.data])

    def test_local_to_115_aborts_on_mismatch(self) -> None:
        self.oss.faults[1] = "corrupt"
        jid = self._make()
        job = self._exec(jid)
        self.assertEqual((job["items"], self.oss.objects, self.oss.aborted), ({"big.bin": "failed"}, [], ["u1"]))
        self.assertIn("对账", self.reason(jid))


if __name__ == "__main__":
    unittest.main()
