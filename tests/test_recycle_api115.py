# -*- coding: utf-8 -*-
"""115 回收站底层协议解析、参数防呆与分片客户端离线单元测试。"""

from __future__ import annotations

import threading
import unittest
from unittest import mock

from api115 import (
    NativeOpenClient,
    P115ApiClient,
    PartialBatchError,
    RecycleOpenRequiredError,
    parse_rb_list,
    validate_tids,
)


class _CountingGate:
    """最小假门控：统计 gate.lock 持有状态并直通调用。"""

    def __init__(self):
        self._rlock = threading.RLock()
        self.lock_depth = 0
        self.calls: list[tuple[str, str, int]] = []
        self.lock = self._LockProxy(self)

    class _LockProxy:
        def __init__(self, parent: "_CountingGate"):
            self._p = parent

        def __enter__(self):
            self._p._rlock.acquire()
            self._p.lock_depth += 1
            return self

        def __exit__(self, exc_type, exc, tb):
            self._p.lock_depth -= 1
            self._p._rlock.release()
            return False

    def call(self, api_name: str, fn, *args, channel: str = "open", **kwargs):
        self.calls.append((api_name, channel, self.lock_depth))
        return fn(*args, **kwargs)


class _DummyCookieClient:
    def __init__(self):
        self.web_calls: list[tuple[int, int]] = []

    def recycle_list_web(self, offset: int = 0, limit: int = 50):
        self.web_calls.append((offset, limit))
        return {
            "state": True,
            "count": 2,
            "data": [
                {
                    "id": "3456789012345678901",
                    "file_name": "demo.mkv",
                    "file_size": 1024,
                    "type": "1",
                    "ico": "MKV",
                    "cid": "111",
                    "parent_name": "Movies",
                    "dtime": "1766000200",
                },
                {
                    "id": "3456789012345678902",
                    "file_name": "Season 01",
                    "file_size": "999999",
                    "type": "2",
                    "cid": "222",
                    "parent_name": "Shows",
                    "dtime": "1766000100",
                },
            ],
        }


class _DummyOpenClient:
    def __init__(self, *, fail_on_call: int = 0):
        self.delete_calls: list[list[str]] = []
        self.revert_calls: list[list[str]] = []
        self.clear_calls = 0
        self.fail_on_call = fail_on_call

    def recycle_delete_open(self, tids):
        self.delete_calls.append(list(tids))
        if self.fail_on_call and len(self.delete_calls) == self.fail_on_call:
            return {"state": False, "code": 50001, "message": "mock chunk error"}
        return {"state": True}

    def recycle_revert_open(self, tids):
        self.revert_calls.append(list(tids))
        return {"state": True}

    def recycle_clear_open(self):
        self.clear_calls += 1
        return {"state": True}


class TestRecycleParsing(unittest.TestCase):
    def test_parse_open_mixed_dict_and_19digit_ids(self):
        big_id1 = "3456789012345678912"
        big_id2 = "3456789012345678919"
        raw = {
            "state": True,
            "data": {
                "offset": "0",
                "limit": "50",
                "count": "16714",
                "rb_pass": 1,
                "junk_scalar": "ignored",
                "0": {
                    "id": big_id1,
                    "file_name": "older.mp4",
                    "file_size": "2048",
                    "type": "1",
                    "ico": "MP4",
                    "cid": "8888",
                    "parent_name": "MovieDir",
                    "dtime": "1766000100",
                    "sha1": "ab" * 20,
                    "pick_code": "pc1",
                },
                # 条目内无 id 时回落使用外层 key
                big_id2: {
                    "file_name": "S01",
                    "file_size": "99999",
                    "type": "2",
                    "cid": "9999",
                    "parent_name": "SeriesDir",
                    "dtime": "1766000500",
                },
            },
        }
        items, total, meta = parse_rb_list(raw, req_offset=0, req_limit=50)
        self.assertEqual(total, 16714)
        self.assertTrue(meta["rb_pass"])
        self.assertEqual(len(items), 2)
        # 按 dtime 降序排列
        self.assertEqual(items[0]["id"], big_id2)
        self.assertIsInstance(items[0]["id"], str)
        self.assertTrue(items[0]["is_dir"])
        self.assertEqual(items[0]["size"], 0)
        self.assertEqual(items[0]["ext"], "")
        self.assertEqual(items[1]["id"], big_id1)
        self.assertFalse(items[1]["is_dir"])
        self.assertEqual(items[1]["size"], 2048)
        self.assertEqual(items[1]["ext"], "mp4")
        self.assertEqual(items[1]["sha1"], "AB" * 20)

    def test_parse_empty_list_and_none_and_bad_dtime(self):
        for empty_data in ([], {}, None):
            items, total, meta = parse_rb_list({"state": True, "data": empty_data})
            self.assertEqual(items, [])
            self.assertEqual(total, 0)
            self.assertFalse(meta["rb_pass"])

        items, total, meta = parse_rb_list(
            {
                "state": True,
                "count": "1",
                "rb_pass": "0",
                "data": [
                    {
                        "id": "1234567890123456789",
                        "file_name": "Sample.Sub.SRT",
                        "file_size": "512",
                        "type": "1",
                        "dtime": "not-a-ts",
                        "cid": "0",
                    }
                ],
            }
        )
        self.assertEqual(total, 1)
        self.assertFalse(meta["rb_pass"])
        self.assertEqual(items[0]["dtime"], 0)
        self.assertEqual(items[0]["ext"], "srt")

    def test_rb_pass_variants(self):
        for val, expected in ((1, True), ("1", True), (True, True), (0, False), ("0", False), ("", False)):
            _, _, meta = parse_rb_list({"state": True, "data": {"rb_pass": val, "count": 0}})
            self.assertEqual(meta["rb_pass"], expected)


class TestTransportGuards(unittest.TestCase):
    def test_recycle_delete_open_rejects_bad_tids_without_network(self):
        cli = NativeOpenClient(access_token="tok")
        with mock.patch.object(cli, "request_open") as req_mock:
            for bad in ([], [""], [None], ["abc"], ["1,2"], ["-5"], ["123 456"], ["１２"], ["١٢"]):
                with self.assertRaises(ValueError):
                    cli.recycle_delete_open(bad)
                with self.assertRaises(ValueError):
                    cli.recycle_revert_open(bad)
            req_mock.assert_not_called()

    def test_recycle_delete_open_valid_tids_payload(self):
        cli = NativeOpenClient(access_token="tok")
        with mock.patch.object(cli, "request_open", return_value={"state": True}) as req_mock:
            cli.recycle_delete_open(["1", "2", "1"])
            req_mock.assert_called_once()
            args, kwargs = req_mock.call_args
            self.assertEqual(args[0], "/open/rb/del")
            self.assertEqual(kwargs.get("method"), "POST")
            self.assertEqual(kwargs.get("data"), {"tid": "1,2"})

    def test_parse_rejects_unicode_cid(self):
        items, _, _ = parse_rb_list(
            {"state": True, "data": [{"id": "1001", "file_name": "x.mkv", "type": "1", "cid": "１２３"}]}
        )
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["cid"], "")

    def test_recycle_clear_open_sends_empty_dict_without_tid(self):
        cli = NativeOpenClient(access_token="tok")
        with mock.patch.object(cli, "request_open", return_value={"state": True}) as req_mock:
            cli.recycle_clear_open()
            req_mock.assert_called_once()
            args, kwargs = req_mock.call_args
            self.assertEqual(args[0], "/open/rb/del")
            self.assertEqual(kwargs.get("method"), "POST")
            self.assertEqual(kwargs.get("data"), {})
            self.assertNotIn("tid", kwargs.get("data", {}))

    def test_validate_tids_dedupes_and_preserves_order(self):
        self.assertEqual(validate_tids(["10", "20", "10", 30]), ["10", "20", "30"])
        with self.assertRaises(ValueError):
            validate_tids([])


class TestClientRecycleOps(unittest.TestCase):
    def _make_client(self, open_client, *, cookie_only: bool = False):
        gate = _CountingGate()
        cookie = _DummyCookieClient()
        api = object.__new__(P115ApiClient)
        api.cookie_client = cookie
        api.open_client = open_client
        api.gate = gate
        api.cookie_only = cookie_only
        api.retries = 1
        api.relogin_mgr = None
        api._open_token_updated_at = 0.0
        api._open_init_attempted = True
        api._log = lambda msg: None
        return api, gate, cookie

    def test_recycle_delete_chunks_450_holds_gate_lock_and_not_idempotent(self):
        oc = _DummyOpenClient()
        api, gate, _ = self._make_client(oc)
        tids = [str(1000000000000000000 + i) for i in range(450)]
        seen_idempotent = []
        orig_call_open = api._call_open

        def _spy_call_open(api_name, fn_getter, *args, idempotent=True, **kwargs):
            seen_idempotent.append((api_name, idempotent, gate.lock_depth))
            return orig_call_open(api_name, fn_getter, *args, idempotent=idempotent, **kwargs)

        with mock.patch.object(api, "_call_open", side_effect=_spy_call_open):
            res = api.recycle_delete(tids)

        self.assertEqual(res["requested"], 450)
        self.assertEqual(res["deleted"], 450)
        self.assertEqual(res["chunks"], 3)
        self.assertEqual([len(c) for c in oc.delete_calls], [200, 200, 50])
        self.assertTrue(all(idem is False and depth >= 1 for _, idem, depth in seen_idempotent))

    def test_recycle_delete_partial_batch_error_on_chunk_2(self):
        oc = _DummyOpenClient(fail_on_call=2)
        api, _, _ = self._make_client(oc)
        tids = [str(1000 + i) for i in range(450)]
        with self.assertRaises(PartialBatchError) as ctx:
            api.recycle_delete(tids)
        pr = ctx.exception.partial_result or {}
        self.assertEqual(len(pr.get("done") or []), 200)
        self.assertEqual(len(pr.get("failed") or []), 250)
        self.assertEqual(pr["done"], tids[:200])

    def test_recycle_delete_empty_raises_value_error(self):
        oc = _DummyOpenClient()
        api, _, _ = self._make_client(oc)
        with self.assertRaises(ValueError):
            api.recycle_delete([])
        self.assertEqual(oc.delete_calls, [])

    def test_recycle_delete_990019_short_retry(self):
        oc = _DummyOpenClient()
        api, _, _ = self._make_client(oc)
        calls = {"n": 0}

        def _flaky(tids):
            calls["n"] += 1
            if calls["n"] < 3:
                return {"state": False, "code": 990019, "message": "上次异步任务尚未执行完成"}
            return {"state": True}

        oc.recycle_delete_open = _flaky
        with mock.patch("api115.client.time.sleep") as sleep_mock:
            res = api.recycle_delete(["1001", "1002"])
        self.assertEqual(res["deleted"], 2)
        self.assertEqual(calls["n"], 3)
        self.assertEqual(sleep_mock.call_count, 2)

    def test_no_open_raises_open_required_and_list_falls_back_to_cookie(self):
        api, _, cookie = self._make_client(None, cookie_only=False)
        with mock.patch.object(api, "ensure_open_client", return_value=False):
            with self.assertRaises(RecycleOpenRequiredError):
                api.recycle_delete(["123456"])
            with self.assertRaises(RecycleOpenRequiredError):
                api.recycle_clear()
            with self.assertRaises(RecycleOpenRequiredError):
                api.recycle_revert(["123456"])

            lst = api.recycle_list(offset=0, limit=50)
            self.assertEqual(lst["channel"], "cookie")
            self.assertEqual(lst["total"], 2)
            self.assertEqual(len(lst["items"]), 2)
            self.assertEqual(cookie.web_calls, [(0, 50)])


if __name__ == "__main__":
    unittest.main()
