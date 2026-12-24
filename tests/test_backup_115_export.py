# -*- coding: utf-8 -*-
"""本机 → 115 增量备份：已存在目录很多时用原生导出批量核对，导出不可信时退回逐目录列举。"""

from __future__ import annotations

import base64
import io
import threading
import tracemalloc
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from unittest import mock

from fake115 import ROOT, base, risk_405, te
from test_backup_115_listing import _Listing

from api115 import P115ApiClient
from api115.errors import BatchError
from api115.transport import NativeCookieClient
from api115.utils import iter_export_tree


class ExportCheckTests(_Listing):
    def setUp(self) -> None:
        super().setUp()
        for name, value in (("_EXPORT_MIN_DIRS", 3), ("_FLAT_MAX_DIRS", 1)):
            patcher = mock.patch.object(te, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for i in range(6):
            base._write(self.src, f"w{i}/a.mkv")
            self.drive.add(f"w{i}/a.mkv")
        base._write(self.src, "w5/new.mkv")
        self.drive._new(self.drive.add("w0/"), "a.mkv", False, 10)  # 同目录同名文件
        self.drive.add("empty/")  # 空目录按叶子导出

    def _assert_right_result(self, job: dict) -> None:
        self.assertEqual((job["state"], self.drive.uploaded), ("done", ["new.mkv"]))
        self.assertEqual(sorted(job["items"].values()), ["exists"] * 6 + ["ok"])

    def test_export_replaces_per_folder_listing_and_scheduled_runs_do_not_repeat_it(self) -> None:
        rid = self._rule()
        self._assert_right_result(self._exec(self._make(rule_id=rid, scheduled=True)))
        w5 = next(k for k, v in self.drive.nodes.items() if v[1] == "w5")
        self.assertEqual([c for c in self.drive.calls if c[0] == "list"], [("list", ROOT), ("list", w5)])
        self.assertEqual([c for c in self.drive.calls if c[0] == "delete"], [("delete", "txt1")])
        self._exec(self._make(rule_id=rid, scheduled=True))
        self.assertEqual(self.drive.calls, [])
        self._exec(self._make(rule_id=rid))
        self.assertIn("export", self._apis())
        self.assertEqual(self.drive.uploaded, [])

    def test_only_copy_skip_with_many_existing_folders_exports(self) -> None:
        self._exec(self._make(conflict="replace"))
        self.assertNotIn("export", self._apis())
        with mock.patch.object(te, "_EXPORT_MIN_DIRS", 50):
            self._exec(self._make())
        self.assertNotIn("export", self._apis())

    def test_only_a_tiny_shortfall_is_accepted(self) -> None:
        for i in range(2000):
            self.drive.add(f"w0/{i}.jpg")
        real = self.drive.fs_info_open
        for extra, accepted in ((1, True), (5, False)):
            self.drive.fs_info_open = lambda p, n=extra: {"state": True, "data": {**(d := real(p)["data"]), "count": d["count"] + n}}
            self._exec(self._make())
            self.assertEqual(any("目录树导出核对：" in line for line in self.logs), accepted)

    def test_unusable_export_falls_back_to_listing(self) -> None:
        full = self.drive.export_text
        cases = {
            "目标层名字不符": mock.patch.object(self.drive, "export_text", lambda: full().replace("| |-backup\n", "| |-other\n")),
            "目标层不唯一": mock.patch.object(self.drive, "export_text", lambda: full() + "| |-backup\n"),
            "没有根节点": mock.patch.object(self.drive, "export_text", lambda: "| |-w0\n"),
            "已有任务在跑": mock.patch.object(self.drive, "export_reply", {"state": False, "message": "已有导出任务"}),
            "超时": mock.patch.object(te.P115ApiClient, "export_timeout_sec", -1.0),
        }
        for label, broken in cases.items():
            with self.subTest(label), broken:
                self.drive.nodes = {k: v for k, v in self.drive.nodes.items() if v[1] != "new.mkv"}
                self._assert_right_result(self._exec(self._make()))
                self.assertEqual(self._apis().count("list"), 7)

    def test_risk_on_export_stops(self) -> None:
        self.drive.hook = lambda api, cid: risk_405() if api == "export" else None
        job = self._exec(self._make())
        self.assertEqual((job["state"], job["wait_reason"], self.drive.uploaded), ("queued", "risk", []))
        self.assertEqual(self._apis()[-1], "export")

    def test_cancel_while_waiting_for_export(self) -> None:
        jid = self._make()

        def hook(api: str, cid: str) -> None:
            if api == "export":
                self._sql("UPDATE rapid_jobs SET control='cancel' WHERE id=?", jid)

        self.export_poll, self.drive.hook = 30.0, hook
        job = self._exec(jid)
        self.assertEqual((job["state"], self._apis()[-1], self.drive.uploaded), ("cancelled", "export", []))

    def test_names_that_115_rewrote_are_listed_not_uploaded(self) -> None:
        base._write(self.src, "w0/voice.")
        self.drive.add("w0/voice")
        job = self._exec(self._make())
        self.assertEqual((self.drive.uploaded, job["items"]["w0/voice."]), (["new.mkv"], "exists"))

    def test_empty_or_differently_spelled_folders_do_not_count_as_the_file(self) -> None:
        base._write(self.src, "w0/extra", "w1/README", "dir/x.mkv")
        for rel in ("w0/extra/", "w1/README", "dir/", "Dir/x.mkv"):
            self.drive.add(rel)
        job = self._exec(self._make())
        self.assertEqual(sorted(self.drive.uploaded), ["extra", "new.mkv", "x.mkv"])
        self.assertEqual((job["items"]["w1/README"], job["items"]["dir/x.mkv"]), ("exists", "ok"))

    def test_resumed_items_are_checked_by_export_too(self) -> None:
        jid = self._make()
        self.drive.hook = lambda api, cid: self._sql("UPDATE rapid_jobs SET control='pause' WHERE id=?", jid)
        self._exec(jid)
        self._sql("UPDATE rapid_job_items SET state='need_upload' WHERE rel_dir IN ('w0','w1')")
        self._sql("UPDATE rapid_job_items SET state='quota_deferred', defer_until=1 WHERE rel_dir IN ('w2','w3')")
        self._sql("UPDATE rapid_jobs SET state='queued' WHERE id=?", jid)
        self.drive.hook = lambda api, cid: None
        self._assert_right_result(self._exec(jid))
        self.assertEqual(self._apis().count("list"), 2)


class ExportFormatTests(unittest.TestCase):
    def _serve(self, body: bytes, sent: int) -> str:
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(memoryview(body)[:sent])

            log_message = lambda *_: None

        server = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.handle_request)
        thread.start()
        self.addCleanup(thread.join)
        return f"http://127.0.0.1:{server.server_port}/x"

    def _parse(self, url: str) -> int:
        api = SimpleNamespace(_check_abort=lambda: None)
        return sum(1 for _ in iter_export_tree(P115ApiClient._read_export(api, url)))

    def test_cut_off_download_is_rejected(self) -> None:
        body = "|——根\n| |-目标\n| | |-movie.mkv.nfo\n".encode("utf-16")
        with self.assertRaisesRegex(BatchError, "下载不完整"):
            self._parse(self._serve(body, len(body) - 10))

    def test_memory_does_not_grow_with_the_export(self) -> None:
        body = ("|——根\n| |-目标\n" + "| | |-some-file-name.jpg\n" * 100_000).encode("utf-16")
        url = self._serve(body, len(body))
        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        self.assertEqual(self._parse(url), 100_002)
        self.assertLess(tracemalloc.get_traced_memory()[1], 1_000_000)

    def test_depth_and_names_with_line_breaks(self) -> None:
        text = "|——root\r\n| |-a\r\n| | |-b\nc\n| |-d\n"
        self.assertEqual(list(iter_export_tree(io.StringIO(text))), [(0, "root"), (1, "a"), (2, "b\nc"), (1, "d")])
        with self.assertRaisesRegex(ValueError, "层级跳增"):
            list(iter_export_tree(io.StringIO("|——根\n| |-目标\n| | | |-x\n")))

    def test_real_client_wire_format_and_utf16_download(self) -> None:
        cli, sent = NativeCookieClient("UID=1_A1_1; CID=c; SEID=s"), []
        cli._request = lambda url, **kw: sent.append((url, kw.get("method"), kw.get("data") or kw.get("params"))) or {}
        cli.export_dir("50")
        cli.export_dir_status("e1")
        url = "https://webapi.115.com/files/export_dir"
        self.assertEqual(sent, [(url, "POST", {"file_ids": "50", "target": "U_1_0"}), (url, "GET", {"export_id": "e1"})])
        api = SimpleNamespace(_check_abort=lambda: None)
        body = base64.b64encode("|——根\n| |-a\n".encode("utf-16")).decode()
        self.assertEqual("".join(P115ApiClient._read_export(api, "data:text/plain;base64," + body)), "|——根\n| |-a\n")


if __name__ == "__main__":
    unittest.main()
