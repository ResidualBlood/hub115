# -*- coding: utf-8 -*-
"""
「添加链接」反例测试：真实的 LinksApi / DriveService / 传输层 / 限速闸门，跑在一个假的 115 上。
只替换最底层的网络发送（_POOL.send）和 M115 加解密，绝不访问真实 115、不读取任何本机凭据。
"""

from __future__ import annotations

import base64
import http.client
import json
import logging
import os
import socket
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.parse
from pathlib import Path
from unittest.mock import patch

from api115 import transport
from api115.ratelimit import risk_pause_path
from hub115.core.config import load_config
from hub115.web.links_api import LinksApi, classify, parse_text, _scrub

_UID = "900000001"
_ROOT_MAPPED, _SUB_MAPPED, _OUTSIDE, _GONE = "3100000000000000001", "3100000000000000002", "3100000000000000003", "3100000000000000009"
_RC = "zz9q"
_MAGNET = "magnet:?xt=urn:btih:" + "a" * 40
_MAGNET2 = "magnet:?xt=urn:btih:" + "b" * 40
_HTTP = "https://files.example.invalid/a.bin?token=SECRETTOKEN"
_ED2K = "ed2k://|file|My Movie.mkv|1024|" + "C" * 32 + "|/"


class Fake115:
    """内存版 115：目录、离线任务、分享。faults 按端点名一次性注入故障。"""

    def __init__(self) -> None:
        self.dirs = {"0": ("", "根目录"), _ROOT_MAPPED: ("0", "Media"), _SUB_MAPPED: (_ROOT_MAPPED, "New"), _OUTSIDE: ("0", "Inbox")}
        self.tasks: list[dict] = []
        self.my_shares: list[dict] = [
            {
                "share_code": "swmy001", "receive_code": "ab12", "share_title": "Movie_Pack",
                "file_size": 1024 * 1024, "create_time": 1796888040, "share_ex_time": -1,
                "share_duration": "-1", "share_state": 1, "share_state_text": "正常",
                "receive_count": 3, "receive_user_limit": "5",
                "share_url": "https://115cdn.com/s/swmy001", "file_category": 0, "folder_count": "1",
            }
        ]
        self.quota = 10
        self.writes: list[tuple[str, dict]] = []
        self.requests: list[str] = []
        self.faults: dict[str, object] = {}
        self.add_delay = 0.0
        top = [{"cid": "41", "n": "Season <img src=x onerror=alert(1)>", "fc": 0}]
        top += [{"fid": str(1000 + i), "cid": "0", "n": f"file{i:03d}.mkv", "s": i, "fc": 1} for i in range(150)]
        self.shares = {
            "swgood": {"rc": _RC, "state": 1, "owner": "555", "tree": {"0": top, "41": [{"fid": "2001", "cid": "41", "n": "e01.mkv", "s": 5}]}},
            "swgone": {"rc": _RC, "state": 4, "owner": "555", "tree": {"0": []}},
            "swold": {"rc": _RC, "state": 7, "owner": "555", "tree": {"0": []}},
            "swmine": {"rc": _RC, "state": 1, "owner": _UID, "tree": {"0": []}},
        }

    # ------------------------------------------------ 传输层替身
    def send(self, method, url, *, body, headers, timeout, reuse=True):
        u = urllib.parse.urlsplit(url)
        q = dict(urllib.parse.parse_qsl(u.query))
        form = dict(urllib.parse.parse_qsl((body or b"").decode("utf-8")))
        if u.path.endswith("/files/uploadinfo"):  # 建客户端时现有代码的 Cookie 验活
            return self._json({"state": True, "user_id": int(_UID), "userkey": "k" * 32})
        ep = self._endpoint(u, q)
        self.requests.append(ep)
        if ep in ("add", "del", "receive", "share_cancel", "history_del", "file_top"):
            assert method == "POST" and reuse is False, f"写请求必须用新连接: {ep}"
            self.writes.append((ep, form))
        fault = self.faults.pop(ep, None)
        if fault == "risk911":
            return self._json({"state": False, "errno": 911, "error": "请验证账号"})
        if fault == "risk190044":
            return self._json({"state": False, "errNo": "190044"})
        if fault == "html":
            return 200, "OK", {}, b"<html>captcha</html>"
        if fault == "405":
            return 405, "Method Not Allowed", {}, b"<html>blocked</html>"
        if fault == "timeout_before":
            raise socket.timeout("timed out")
        out = getattr(self, "_" + ep)(q, form)
        if fault == "timeout_after":
            raise socket.timeout("timed out")
        return self._json(out)

    @staticmethod
    def _json(obj):
        return 200, "OK", {}, json.dumps(obj).encode("utf-8")

    @staticmethod
    def _endpoint(u, q) -> str:
        if u.path.endswith("/ufile/files"):
            return "dir"
        if u.path == "/lixianssp/":
            return "add"
        if u.path == "/lixian/":
            return {"task_lists": "tasks", "task_del": "del", "task_count": "task_count"}[q["ac"]]
        if u.hostname == "webapi.115.com" and u.path.startswith("/share/"):
            return {"snap": "snap", "receive": "receive", "slist": "slist", "updateshare": "share_cancel"}[u.path.rsplit("/", 1)[1]]
        if u.hostname == "webapi.115.com" and u.path.startswith("/history/"):
            return {"receive_list": "receive_list", "delete": "history_del"}[u.path.rsplit("/", 1)[1]]
        if u.hostname == "webapi.115.com" and u.path == "/files/top":
            return "file_top"
        raise AssertionError(f"意外的请求: {u.hostname}{u.path}")

    def _dir(self, q, _form):
        cid = q["cid"] if q["cid"] in self.dirs else "0"  # 115 对已删目录静默回到根目录
        chain = []
        while cid != "0":
            parent, name = self.dirs[cid]
            chain.insert(0, {"cid": cid, "name": name})
            cid = parent
        here = q["cid"] if q["cid"] in self.dirs else "0"
        kids = [{"cid": k, "pid": here, "n": n, "fc": 0} for k, (parent, n) in self.dirs.items() if parent == here and k != "0"]
        kids.sort(key=lambda x: str(x["n"]))
        off = max(0, int(q.get("offset") or 0))
        lim = max(1, int(q.get("limit") or 200))
        return {"state": True, "path": [{"cid": "0", "name": "文件"}, *chain], "data": kids[off : off + lim], "count": len(kids)}

    def _add(self, _q, form):
        payload = json.loads(base64.b64decode(form["data"]))
        assert payload["ac"] == "add_task_urls" and payload["uid"] == _UID and payload["wp_path_id"] in self.dirs
        result = []
        for i in range(len(payload) - 4):
            url = payload[f"url[{i}]"]
            h = f"{abs(hash(url)):040d}"[-40:]
            if "badlink" in url:
                result.append({"state": False, "errcode": "10004", "url": url})
            elif any(t["url"] == url for t in self.tasks):
                result.append({"state": False, "errcode": 10008, "info_hash": h, "url": url})
            elif self.quota <= 0:
                result.append({"state": False, "errcode": 10010, "url": url})
            else:
                self.quota -= 1
                self.tasks.append({"info_hash": h, "url": url, "name": f"<script>alert({i})</script>", "size": 1, "percentDone": 40, "status": 1})
                result.append({"state": True, "errcode": 0, "info_hash": h, "url": url})
        inner = {"state": True, "errno": 0, "result": result}
        return {"state": True, "errno": 0, "data": base64.b64encode(json.dumps(inner).encode()).decode()}

    def _tasks(self, q, _form):
        stat = int(q.get("stat") or 0)
        rows = list(self.tasks)
        if stat == 10:
            rows = [t for t in rows if t.get("status") == 2]
        elif stat == 1:
            rows = [t for t in rows if t.get("status") == -1]
        elif stat == 12:
            rows = [t for t in rows if t.get("status") not in (2, -1)]
        page = max(1, int(q.get("page") or 1))
        ps = max(1, int(q.get("page_size") or 30))
        total = len(rows)
        page_count = max(1, (total + ps - 1) // ps)
        sliced = rows[(page - 1) * ps : page * ps]
        return {
            "state": True, "page": page, "page_count": page_count, "count": total,
            "tasks": sliced or None, "quota": self.quota, "total": 10,
        }

    def _task_count(self, _q, _form):
        done = sum(1 for t in self.tasks if t.get("status") == 2)
        fail = sum(1 for t in self.tasks if t.get("status") == -1)
        run = len(self.tasks) - done - fail
        return {
            "state": True,
            "total_count": len(self.tasks),
            "downloading_count": run,
            "failed_count": fail,
            "finished_count": done,
        }

    def _file_top(self, _q, form):
        return {"state": True, "errno": 0, "file_id": form.get("file_id"), "top": form.get("top")}

    def _del(self, _q, form):
        assert form["flag"] == "0", "绝不能删除源文件"
        rm = {v for k, v in form.items() if k.startswith("hash[")}
        self.tasks = [t for t in self.tasks if t["info_hash"] not in rm]
        return {"state": True}

    def _snap(self, q, _form):
        share = self.shares.get(q["share_code"])
        if share is None:
            return {"state": False, "errno": 4100026, "error": "该文件分享链接不存在或已被删除"}
        if q["receive_code"] != share["rc"]:
            return {"state": False, "errno": 4100008, "error": "访问码错误"}
        rows = share["tree"].get(q["cid"], [])
        off, lim = int(q["offset"]), int(q["limit"])
        return {"state": True, "data": {
            "userinfo": {"user_id": share["owner"]},
            "shareinfo": {"share_title": "Title <b>x</b>", "share_state": share["state"]},
            "count": len(rows), "list": rows[off:off + lim]}}

    def _receive(self, _q, form):
        assert form["user_id"] == _UID
        if getattr(self, "receive_reply", None) is not None:
            return self.receive_reply
        return {"state": True}

    def _slist(self, q, _form):
        off, lim = int(q["offset"]), int(q["limit"])
        rows = list(self.my_shares)
        if str(q.get("share_state") or "") == "1":
            rows = [x for x in rows if str(x.get("share_state")) == "1"]
        return {"state": True, "count": len(rows), "list": rows[off:off + lim]}

    def _share_cancel(self, _q, form):
        codes = {c.strip() for c in str(form.get("share_code") or "").split(",") if c.strip()}
        hit = [it for it in self.my_shares if it["share_code"] in codes]
        if not hit:
            return {"state": False, "errno": 4100026, "error": "分享不存在"}
        for it in hit:
            if form.get("action") == "cancel":
                it["share_state"] = 4
                it["share_state_text"] = "已取消"
            if "receive_code" in form:
                it["receive_code"] = "z9x8" if form["receive_code"] == "1" else form["receive_code"]
            if "skip_login" in form:
                it["skip_login_state"] = str(form["skip_login"])
            if "auto_renewal" in form:
                it["auto_renewal"] = int(form["auto_renewal"])
            if "auto_fill_recvcode" in form:
                it["auto_fill_recvcode"] = int(form["auto_fill_recvcode"])
            if "share_duration" in form:
                it["share_duration"] = str(form["share_duration"])
            if str(form.get("reset_receive_user") or "") == "1":
                it["receive_count"] = 0
        return {"state": True, "data": {"receive_code": hit[0]["receive_code"]}}

    def _receive_list(self, q, _form):
        rows = getattr(self, "received_rows", [
            {
                "id": "90001", "file_id": "", "parent_id": _OUTSIDE, "parent_name": "Inbox",
                "file_name": "Demo.iso等2个文件", "file_category": 2, "file_size": 2048,
                "create_time": 1796650039, "share_state": 1, "share_state_text": "正常",
            }
        ])
        self.received_rows = rows
        off, lim = int(q["offset"]), int(q["limit"])
        return {"state": True, "data": {"total": len(rows), "list": rows[off:off + lim]}}

    def _history_del(self, _q, form):
        assert form["with_file"] == "0", "删除最近接收记录绝不能删除源文件"
        rm = {x.strip() for x in str(form.get("id") or "").split(",") if x.strip()}
        self.received_rows = [r for r in getattr(self, "received_rows", []) if r["id"] not in rm]
        return {"state": True}


def write_config(tmp: Path) -> Path:
    cookie = tmp / "cookies-115.txt"
    cookie.write_text(f"UID={_UID}_A1_1; CID=fakecid; SEID=fakeseid", encoding="utf-8")
    cfg = tmp / "config.json"
    cfg.write_text(json.dumps({
        "base_url": "http://127.0.0.1:8098",
        "db_path": str(tmp / "data" / "hub115.db"),
        "log_dir": str(tmp / "logs"),
        "account": {"cookie_path": str(cookie), "auth_cookie_path": str(tmp / "no-auth-cookie.txt"),
                    "open_token_path": str(tmp / "open-token.json"), "cookie_only": True, "rate": 3},
        "life": {"enabled": False},
        "emby": {"enabled": False},
        "proxy": {"vault_key_path": str(tmp / "vault.key")},
        "mappings": [{"name": "lib", "cloud": "/Media", "local_root": str(tmp / "strm"), "emby_root": "/strm"}],
    }), encoding="utf-8")
    return cfg


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.fake = Fake115()
        for p in (
            patch.dict(os.environ, {"P115_LOCK_DIR": str(self.tmp / "locks"), "P115_AUTH_COOKIE": str(self.tmp / "none")}),
            patch.object(transport._POOL, "send", self.fake.send),
            patch.object(transport, "rsa_encrypt", lambda b: base64.b64encode(b)),
            patch.object(transport, "rsa_decrypt", lambda s: base64.b64decode(s)),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.cfg = load_config(write_config(self.tmp))
        from hub115.drive.service import DriveService

        self.logs: list[str] = []
        self.drive = DriveService(lambda: self.cfg, logger=self.logs.append)
        self.api = LinksApi(self.drive, logger=self.logs.append)

    def add(self, urls, cid=_SUB_MAPPED, path="/Media/New", **kw):
        return self.api.handle("offline/add", {"cid": cid, "path": path, "urls": urls, **kw})

    def receive(self, ids, code="swgood", rc=_RC, cid=_SUB_MAPPED, path="/Media/New", **kw):
        return self.api.handle("share/receive", {"cid": cid, "path": path,
                                                 "share_code": code, "receive_code": rc, "ids": ids, **kw})

    def statuses(self, out):
        return [r["status"] for r in out["results"]]

    def wrote(self, ep):
        return sum(1 for name, _ in self.fake.writes if name == ep)

    def refused(self, fn, *args, contains: str = "", **kw):
        from hub115.drive.service import DriveError

        with self.assertRaises(DriveError) as cm:
            fn(*args, **kw)
        self.assertIn(contains, str(cm.exception))
        return cm.exception


class ParseTest(unittest.TestCase):
    def test_mixed_paste(self) -> None:
        text = "\n".join([
            _MAGNET, _ED2K, _HTTP, "",
            "链接: https://115cdn.com/s/swabc123?password=k9x2# 复制整段", "https://115.com/s/swdef456", "访问码：ab12",
            "ftp://h/x", "javascript:alert(1)", "file:///etc/passwd", "随便写点什么",
            "https://115.com/?cid=1&mode=wangpan", "https://evil.example/s/swabc123?password=k9x2",
            "http://has space.example/x", _MAGNET, "data:text/html,x", "https://115.com.evil.example/s/abc",
        ])
        items = parse_text(text)
        kinds = [i["kind"] for i in items]
        self.assertEqual(kinds, ["offline", "offline", "offline", "share", "share", "invalid", "invalid", "invalid", "invalid",
                                 "invalid", "offline", "invalid", "invalid", "invalid", "offline"])
        self.assertEqual((items[3]["share_code"], items[3]["receive_code"]), ("swabc123", "k9x2"))
        self.assertEqual((items[4]["share_code"], items[4]["receive_code"]), ("swdef456", "ab12"))
        self.assertIn("重复", items[-3]["reason"])

    def test_bare_link_forms_and_limits(self) -> None:
        self.assertEqual(classify("https://share.115.com/swabc?password=1a2b")["kind"], "share")
        self.assertEqual(classify("https://anxia.com/s/swabc")["kind"], "share")
        self.assertEqual(classify("magnet:?xt=urn:btih:x\x00")["kind"], "invalid")
        self.assertEqual(classify("https://x/" + "a" * 5000)["kind"], "invalid")


class OfflineTest(_Base):
    def test_partial_batch_then_retry_only_failed(self) -> None:
        self.fake.tasks.append({"info_hash": "f" * 40, "url": _MAGNET2, "name": "old", "status": 2})
        self.fake.quota = 1
        out = self.add([_MAGNET, _MAGNET2, "http://x.example/badlink", _HTTP])
        self.assertEqual(self.statuses(out), ["added", "exists", "failed", "failed"])
        self.assertIn("链接无效", out["results"][2]["message"])
        self.assertIn("配额已用完", out["results"][3]["message"])
        self.fake.quota = 5
        self.assertEqual(self.statuses(self.add([_HTTP])), ["added"])

    def sent_urls(self):
        sent = [json.loads(base64.b64decode(form["data"])) for ep, form in self.fake.writes if ep == "add"]
        return [[v for k, v in payload.items() if k.startswith("url[")] for payload in sent]

    def test_repeat_is_answered_from_memory_until_explicit_resubmit(self) -> None:
        self.add([_MAGNET])
        again = self.add([_MAGNET])["results"][0]
        self.assertEqual((again["status"], again["repeat"]), ("added", True))
        self.assertEqual(self.wrote("add"), 1)
        self.assertEqual(self.statuses(self.add([_MAGNET], resubmit=True)), ["exists"])
        self.assertEqual(self.wrote("add"), 2)

    def test_appending_after_lost_reply_sends_only_the_new_link(self) -> None:
        self.add([_MAGNET])  # 页面没收到这次结果
        out = self.add([_MAGNET, _HTTP])
        self.assertEqual([(r["url_index"], r["status"], r.get("repeat", False)) for r in out["results"]],
                         [(0, "added", True), (1, "added", False)])
        self.assertEqual(self.sent_urls(), [[_MAGNET], [_HTTP]])

    def test_same_resource_written_differently_is_not_resent(self) -> None:
        self.add([_MAGNET, "http://EXAMPLE.test/a.bin"])
        out = self.add([_MAGNET + "&dn=other&tr=udp://t", "HTTP://example.test/a.bin#frag"])
        self.assertEqual([r.get("repeat") for r in out["results"]], [True, True])
        self.assertEqual(self.wrote("add"), 1)

    def test_other_directory_is_a_new_submission(self) -> None:
        self.add([_MAGNET])
        self.add([_MAGNET], cid=_OUTSIDE, path=self.api.handle("target", {"cid": _OUTSIDE})["path"])
        self.assertEqual(self.wrote("add"), 2)

    def test_explicitly_failed_item_can_be_retried_directly(self) -> None:
        self.fake.faults["add"] = "risk911"
        self.assertEqual(self.statuses(self.add([_MAGNET])), ["failed"])
        risk_pause_path().unlink(missing_ok=True)
        self.drive.close()
        self.drive._write_api = self.drive._write_gate = None
        self.assertEqual(self.statuses(self.add([_MAGNET])), ["added"])

    def test_remembered_hit_survives_eviction_when_memory_is_full(self) -> None:
        with mock.patch("hub115.web.links_api.MAX_SEEN", 2):
            self.add([_MAGNET])
            self.add([_MAGNET2])
            self.add([_MAGNET, _HTTP])  # 命中最早的一条，同时记入一条新的
            self.assertTrue(self.add([_MAGNET])["results"][0]["repeat"])
        self.assertEqual(self.wrote("add"), 3)

    def test_failed_resubmit_clears_the_old_record(self) -> None:
        self.add([_MAGNET])
        self.fake.faults["add"] = "risk911"
        self.assertEqual(self.statuses(self.add([_MAGNET], resubmit=True)), ["failed"])
        risk_pause_path().unlink(missing_ok=True)
        self.drive.close()
        self.drive._write_api = self.drive._write_gate = None
        retried = self.add([_MAGNET])["results"][0]
        self.assertNotIn("repeat", retried)
        self.assertEqual(self.wrote("add"), 3)

    def test_concurrent_submissions_from_two_tabs_send_once(self) -> None:
        gate, release = threading.Event(), threading.Event()
        original = self.fake._add

        def slow(q, form):
            gate.set()
            release.wait(5)
            return original(q, form)

        self.fake._add = slow
        t = threading.Thread(target=self.add, args=([_MAGNET],))
        t.start()
        self.assertTrue(gate.wait(5))
        exc = self.refused(self.add, [_MAGNET, _HTTP], contains="正在提交")
        self.assertEqual(exc.extra["submitted"], "pending")
        release.set()
        t.join(5)
        self.assertEqual(self.wrote("add"), 1)

    def test_timeout_after_accept_is_unknown_and_not_resent(self) -> None:
        self.fake.faults["add"] = "timeout_after"
        self.assertEqual(self.statuses(self.add([_MAGNET])), ["unknown"])
        self.assertEqual(len(self.api.handle("offline/list", {})["tasks"]), 1)
        again = self.add([_MAGNET])["results"][0]
        self.assertEqual((again["status"], again["repeat"]), ("unknown", True))
        self.assertEqual(self.wrote("add"), 1)
        self.assertEqual(self.statuses(self.add([_MAGNET], resubmit=True)), ["exists"])

    def test_target_deleted_or_moved_before_submit(self) -> None:
        self.refused(self.add, [_MAGNET], cid=_GONE, contains="不存在")
        self.fake.dirs[_SUB_MAPPED] = (_OUTSIDE, "New")
        exc = self.refused(self.add, [_MAGNET], contains="移动或改名")
        self.assertIs(exc.extra["submitted"], False)
        self.refused(self.add, [_MAGNET], cid="0", path="/", contains="根目录")
        self.assertEqual(self.fake.writes, [])

    def test_risk_control_stops_following_requests(self) -> None:
        for fault, expect in (("risk911", "failed"), ("risk190044", "failed"), ("405", "failed"), ("html", "unknown")):
            with self.subTest(fault=fault):
                self.drive.close()
                self.drive._write_api = self.drive._write_gate = None
                self.drive._read_api = self.drive._read_gate = None
                risk_pause_path().unlink(missing_ok=True)
                self.api._seen.clear()
                self.fake.faults["add"] = fault
                before = self.wrote("add")
                out = self.add([_MAGNET])
                self.assertEqual(self.statuses(out), [expect])
                self.assertIn("风控" if expect == "failed" else "结果不明", out["results"][0]["message"])
                sent = len(self.fake.requests)
                t0 = time.monotonic()
                self.refused(self.add, [_MAGNET2], contains="冷却")
                self.refused(self.api.handle, "offline/list", {}, contains="冷却")
                self.assertEqual(len(self.fake.requests), sent)
                self.assertEqual(self.wrote("add"), before + 1)
                self.assertLess(time.monotonic() - t0, 2)

    def test_risk_during_directory_check_sends_no_write_and_no_retry(self) -> None:
        self.fake.faults["dir"] = "risk911"
        self.refused(self.add, [_MAGNET], contains="风控")
        self.assertEqual(self.fake.requests, ["dir"])

    def test_tidy_job_running_blocks_writes(self) -> None:
        self.drive.set_external_busy_fn(lambda: True)
        self.refused(self.add, [_MAGNET], contains="整理")
        self.assertEqual(self.fake.writes, [])

    def test_only_whitelisted_links_are_submitted(self) -> None:
        for bad in (["ftp://h/x"], ["https://115.com/s/swabc"], ["file:///etc/passwd"], [], [_MAGNET] * 0 + [f"{_HTTP}{i}" for i in range(51)]):
            self.refused(self.add, bad)
        self.assertEqual(self.fake.requests, [])

    def test_task_list_and_remove_record_keeps_files(self) -> None:
        self.add([_HTTP])
        out = self.api.handle("offline/list", {})
        self.assertEqual((out["quota"], out["quota_total"]), (9, 10))
        self.assertNotIn("SECRETTOKEN", json.dumps(out))
        res = self.api.handle("offline/delete", {"info_hash": out["tasks"][0]["info_hash"]})
        self.assertEqual(res["status"], "removed")
        self.assertEqual(self.api.handle("offline/list", {})["tasks"], [])

    def test_offline_list_stat_page_size_counts_and_magnet_strip(self) -> None:
        mag_tr = _MAGNET + "&dn=Demo.mkv&tr=https%3A%2F%2Fpt.example%2Fannounce%3Fpasskey%3DTOPSECRET99"
        self.fake.tasks = [
            {"info_hash": "a" * 40, "url": mag_tr, "name": "running.mkv", "status": 1, "percentDone": 50},
            {"info_hash": "b" * 40, "url": _HTTP, "name": "failed.mkv", "status": -1},
            {"info_hash": "c" * 40, "url": _ED2K, "name": "done1.mkv", "status": 2, "percentDone": 100},
            {"info_hash": "d" * 40, "url": _MAGNET2, "name": "done2.mkv", "status": 2, "percentDone": 100},
        ]
        out_all = self.api.handle("offline/list", {"page": 1, "page_size": 2, "with_counts": True})
        self.assertEqual((out_all["count"], out_all["page_count"], len(out_all["tasks"])), (4, 2, 2))
        self.assertEqual(out_all["counts"], {"all": 4, "downloading": 1, "failed": 1, "done": 2})
        self.assertNotIn("TOPSECRET99", out_all["tasks"][0]["url"])
        self.assertNotIn("tr=", out_all["tasks"][0]["url"])
        self.assertIn("xt=urn:btih:", out_all["tasks"][0]["url"])
        self.assertEqual(out_all["tasks"][1]["url"], "")

        out_done = self.api.handle("offline/list", {"page": 1, "page_size": 1, "filter": "done", "with_counts": True})
        self.assertEqual((out_done["count"], out_done["page_count"], out_done["tasks"][0]["name"]), (2, 2, "done1.mkv"))

        # task_count 故障时优雅降级为不返回 counts，不阻塞主列表
        self.fake.faults["task_count"] = "html"
        out_deg = self.api.handle("offline/list", {"page": 1, "page_size": 10, "with_counts": True})
        self.assertNotIn("counts", out_deg)
        self.assertEqual(len(out_deg["tasks"]), 4)

    def test_offline_delete_batch_and_over_limit(self) -> None:
        self.fake.tasks = [
            {"info_hash": "a" * 40, "url": _MAGNET, "name": "t1", "status": 2},
            {"info_hash": "b" * 40, "url": _MAGNET2, "name": "t2", "status": 2},
        ]
        res = self.api.handle("offline/delete", {"info_hashes": ["a" * 40, "b" * 40]})
        self.assertEqual((res["status"], res["count"]), ("removed", 2))
        self.assertEqual(self.fake.tasks, [])
        too_many = [f"{i:040x}" for i in range(201)]
        self.refused(self.api.handle, "offline/delete", {"info_hashes": too_many}, contains="单次最多移除 200 条")

    def test_logs_and_errors_carry_no_links_codes_or_cookie(self) -> None:
        self.fake.receive_reply = {"state": False, "errno": 1, "error": f"bad {_HTTP} {_RC} swgood"}
        self.add([_HTTP])
        out = self.receive(["41"])
        self.fake.faults["add"] = "timeout_after"
        self.add([_MAGNET])
        blob = "\n".join(self.logs) + json.dumps(out, ensure_ascii=False)
        for secret in (_RC, "SECRETTOKEN", "magnet:", "fakeseid", "swgood"):
            self.assertNotIn(secret, blob)


    def test_offline_rows_are_never_shared_between_urls(self) -> None:
        def statuses(rows):
            return [r["status"] for r in self.api._offline_results(None, ["magnet:?a", "magnet:?b"], {"state": True, "result": rows})]

        ok_a = {"state": True, "url": "magnet:?a"}
        self.assertEqual(statuses([ok_a, {"state": False, "errcode": 10004, "url": "magnet:?a"}]), ["unknown", "unknown"])
        failed_b = {"state": False, "errcode": 10004, "url": "magnet:?b"}
        self.assertEqual(statuses([failed_b, {"state": True}]), ["added", "failed"])  # 顺序颠倒且 A 缺 url
        self.assertEqual(statuses([failed_b]), ["unknown", "failed"])

    def test_failed_or_unknown_replies_never_echo_links_or_cookie(self) -> None:
        for fault in ("timeout_after", "risk911"):
            self.fake.faults["add"] = fault
            blob = json.dumps(self.add([_HTTP]), ensure_ascii=False)
            self.assertNotIn("SECRETTOKEN", blob)
            risk_pause_path().unlink(missing_ok=True)
            self.drive.close()
            self.drive._write_api = self.drive._write_gate = None
            self.api._seen.clear()
        self.assertNotIn("abc123", _scrub("bad UID=abc123; SEID=abc123 " + _HTTP))

    def test_risk_seen_elsewhere_during_preflight_blocks_the_write(self) -> None:
        original = self.fake._dir

        def dir_then_risk(q, form):
            risk_pause_path().write_text(str(time.time() + 60), encoding="ascii")  # 别的通道/进程刚命中风控
            return original(q, form)

        self.fake._dir = dir_then_risk
        exc = self.refused(self.add, [_MAGNET], contains="冷却")
        self.assertIs(exc.extra["submitted"], False)
        self.assertEqual(self.fake.writes, [])

    def test_risk_seen_during_rate_limit_wait_blocks_the_write(self) -> None:
        with self.api._session("write") as api:
            original = api.gate.limiter.wait

        def wait_then_risk(*args):
            original(*args)
            if self.fake.requests.count("dir"):  # 目录预检已完成，下一次等待属于写请求
                risk_pause_path().write_text(str(time.time() + 60), encoding="ascii")

        api.gate.limiter.wait = wait_then_risk
        exc = self.refused(self.add, [_MAGNET], contains="冷却")
        self.assertIs(exc.extra["submitted"], False)
        self.assertEqual(self.fake.writes, [])

class ShareTest(_Base):
    def listing(self, **kw):
        return self.api.handle("share/list", {"share_code": "swgood", "receive_code": _RC, **kw})

    def test_paging_and_subfolders(self) -> None:
        first = self.listing()
        self.assertEqual((len(first["items"]), first["count"], first["has_more"]), (100, 151, True))
        second = self.listing(offset=first["next_offset"])
        self.assertEqual((len(second["items"]), second["has_more"]), (51, False))
        self.assertTrue(first["items"][0]["is_dir"])
        self.assertIn("onerror", first["items"][0]["name"])  # 原样返回，由页面转义
        child = self.listing(cid=first["items"][0]["id"])
        self.assertEqual(child["items"], [{"id": "2001", "name": "e01.mkv", "is_dir": False, "size": 5}])
        out = self.receive(["41", "1000"])
        self.assertEqual(self.statuses(out), ["added"])
        self.assertEqual(self.fake.writes[-1][1]["file_id"], "41,1000")

    def test_bad_code_dead_share_and_own_share_never_receive(self) -> None:
        for code, rc, text in (("swgood", "0000", "提取码错误"), ("swnone", _RC, "不存在"), ("swgone", _RC, "取消"),
                               ("swold", _RC, "过期"), ("swmine", _RC, "自己账号")):
            with self.subTest(code=code, rc=rc):
                self.refused(self.receive, ["1000"], code=code, rc=rc, contains=text)
        self.assertEqual(self.wrote("receive"), 0)
        self.assertTrue(self.api.handle("share/list", {"share_code": "swmine", "receive_code": _RC})["own"])

    def test_receive_errors_are_explained(self) -> None:
        for reply, status, text in (
            ({"state": False, "errno": 4100030}, "failed", "数量限制"),
            ({"state": False, "errno": 1, "error": "空间不足，接收失败"}, "failed", "空间不足"),
            ({"state": False, "errno": 4100024, "error": "无需重复接收"}, "exists", "接收过"),
            ({}, "unknown", "结果不明"),
        ):
            with self.subTest(text=text):
                self.api._seen.clear()
                self.fake.receive_reply = reply
                out = self.receive(["1000"])
                self.assertEqual(self.statuses(out), [status])
                self.assertIn(text, out["results"][0]["message"])

    def test_selection_limit_and_ids(self) -> None:
        self.refused(self.receive, [str(i) for i in range(1, 502)], contains="超出数量限制")
        self.refused(self.receive, [1000], contains="勾选")
        self.refused(self.receive, ["1,2"], contains="勾选")
        self.assertEqual(self.fake.requests, [])

    def test_timeout_then_double_submit(self) -> None:
        self.fake.faults["receive"] = "timeout_after"
        self.assertEqual(self.statuses(self.receive(["1000"])), ["unknown"])
        self.assertEqual(self.statuses(self.receive(["1000"])), ["unknown"])
        self.assertEqual(self.wrote("receive"), 1)

    def test_overlapping_selection_sends_only_new_items(self) -> None:
        self.fake.faults["receive"] = "timeout_after"
        self.receive(["41", "42"])
        only_old = self.receive(["41"])["results"][0]
        self.assertEqual((only_old["status"], only_old["repeat"]), ("unknown", True))
        self.assertEqual(self.wrote("receive"), 1)
        mixed = self.receive(["42", "43"])["results"][0]
        self.assertEqual((mixed["status"], mixed["repeat"]), ("added", True))
        self.assertIn("另有 1 项", mixed["message"])
        self.assertEqual(self.fake.writes[-1][1]["file_id"], "43")
        self.receive(["41"], resubmit=True)
        self.assertEqual(self.fake.writes[-1][1]["file_id"], "41")

    def test_strm_hint(self) -> None:
        inside = self.api.handle("target", {"cid": _SUB_MAPPED})
        self.assertEqual((inside["path"], inside["strm"]["generates"]), ("/Media/New", True))
        self.assertFalse(self.api.handle("target", {"cid": _OUTSIDE})["strm"]["generates"])

    def test_my_shares_list_and_cancel(self) -> None:
        res = self.api.handle("share/my", {"offset": 0, "limit": 50})
        self.assertEqual(res["count"], 1)
        it = res["items"][0]
        self.assertEqual((it["share_code"], it["state"], it["receive_count"], it["receive_limit"]), ("swmy001", 1, 3, 5))
        self.assertEqual(it["copy_url"], "https://115cdn.com/s/swmy001?password=ab12")
        self.assertEqual(it["copy_text"], "https://115cdn.com/s/swmy001?password=ab12&#\nMovie_Pack\n访问码：ab12")
        self.assertTrue(it["is_dir"])

        self.refused(self.api.handle, "share/cancel", {"share_code": "../bad"}, contains="格式错误")
        u1 = self.api.handle("share/update", {"share_code": "swmy001", "receive_code": "xy78", "skip_login": 1, "reset_receive_user": 1})
        self.assertEqual(u1["status"], "updated")
        res_mid = self.api.handle("share/my", {"offset": 0, "limit": 50})["items"][0]
        self.assertEqual((res_mid["receive_code"], res_mid["skip_login_state"], res_mid["receive_count"]), ("xy78", 1, 0))

        out = self.api.handle("share/cancel", {"share_code": "swmy001"})
        self.assertEqual(out["status"], "cancelled")
        self.assertEqual(self.wrote("share_cancel"), 2)
        res2 = self.api.handle("share/my", {"offset": 0, "limit": 50})
        self.assertEqual(res2["items"][0]["state"], 4)

    def test_received_history_list_and_delete(self) -> None:
        r = self.api.handle("received/list", {"offset": 0, "limit": 20})
        self.assertEqual(r["count"], 1)
        self.assertEqual((r["items"][0]["id"], r["items"][0]["parent_name"]), ("90001", "Inbox"))
        self.refused(self.api.handle, "received/delete", {"id": "bad"}, contains="格式错误")
        self.refused(self.api.handle, "received/delete", {"ids": [str(i) for i in range(1, 202)]}, contains="单次最多删除 200 条")
        out = self.api.handle("received/delete", {"ids": ["90001"]})
        self.assertEqual(out["status"], "removed")
        self.assertEqual(self.wrote("history_del"), 1)
        self.assertEqual(self.api.handle("received/list", {"offset": 0, "limit": 20})["count"], 0)

    def test_my_shares_filter_ok_expired_and_cache_invalidation(self) -> None:
        self.fake.my_shares.append({
            "share_code": "swexp002", "receive_code": "", "share_title": "Expired_Pack",
            "file_size": 512, "create_time": 1796880000, "share_ex_time": 1796880100,
            "share_duration": "7", "share_state": 7, "share_state_text": "已过期",
            "receive_count": 0, "receive_user_limit": "0",
            "share_url": "https://115cdn.com/s/swexp002", "file_category": 1, "folder_count": "0",
        })
        ok_res = self.api.handle("share/my", {"offset": 0, "limit": 20, "filter": "ok", "with_counts": True})
        self.assertEqual([x["share_code"] for x in ok_res["items"]], ["swmy001"])
        self.assertEqual(ok_res["counts"], {"all": 2, "ok": 1, "expired": 1})

        reqs_before = self.fake.requests.count("slist")
        exp1 = self.api.handle("share/my", {"offset": 0, "limit": 20, "filter": "expired", "with_counts": True})
        self.assertEqual([x["share_code"] for x in exp1["items"]], ["swexp002"])
        self.assertEqual(exp1["counts"], {"all": 2, "ok": 1, "expired": 1})
        reqs_after_1 = self.fake.requests.count("slist")
        self.assertEqual(reqs_after_1, reqs_before + 1)

        # 30s TTL 缓存命中：翻页/重复查询不触发新的 115 slist 请求
        exp2 = self.api.handle("share/my", {"offset": 0, "limit": 10, "filter": "expired", "with_counts": True})
        self.assertEqual(len(exp2["items"]), 1)
        self.assertEqual(self.fake.requests.count("slist"), reqs_after_1)

        # share/update 成功后失效缓存，使取消后的分享立刻出现在已失效列表
        self.api.handle("share/cancel", {"share_code": "swmy001"})
        exp3 = self.api.handle("share/my", {"offset": 0, "limit": 20, "filter": "expired", "with_counts": True})
        self.assertEqual(len(exp3["items"]), 2)
        self.assertGreater(self.fake.requests.count("slist"), reqs_after_1)

    def test_share_update_validation_and_batch_limit(self) -> None:
        self.refused(self.api.handle, "share/update", {"share_code": "swmy001", "action": "delete"}, contains="不支持")
        self.refused(self.api.handle, "share/update", {"share_code": "swmy001", "receive_code": "ab"}, contains="4 位")
        self.refused(self.api.handle, "share/update", {"share_code": "swmy001", "share_duration": 0}, contains="时长")
        self.refused(self.api.handle, "share/update", {"share_code": "swmy001", "receive_user_limit": -1}, contains="超出范围")
        self.refused(self.api.handle, "share/update", {"share_code": "swmy001"}, contains="未指定")
        too_many = [f"sw{i:06d}" for i in range(201)]
        self.refused(self.api.handle, "share/update", {"share_codes": too_many, "action": "cancel"}, contains="单次最多批量操作 200 条")


class DriveTopAndIsolationTest(_Base):
    def test_subtree_is_top_disk_roundtrip_and_reconcile(self) -> None:
        from hub115.drive.subtree import P115SubtreeSnapshot

        snap = P115SubtreeSnapshot(
            root_cid="10",
            root_path=[{"cid": "10", "name": "Root"}],
            dirs=[
                {"id": "11", "parent_id": "10", "name": "B_Normal", "is_dir": True, "is_top": 0},
                {"id": "12", "parent_id": "10", "name": "Z_Pinned", "is_dir": True, "is_top": 1},
            ],
            files=[
                {"id": "21", "parent_id": "10", "name": "a_file.mkv", "is_dir": False, "size": 100, "is_top": 0},
                {"id": "22", "parent_id": "10", "name": "z_pinned.mkv", "is_dir": False, "size": 200, "is_top": 1},
            ],
        )
        # 文件夹始终优先于文件，且各自组内置顶在前
        page = snap.list_folder("10", order="file_name", asc=True, folders_first=True)
        self.assertEqual([x["id"] for x in page["items"]], ["12", "11", "22", "21"])

        # 落盘往返保留 is_top
        raw = snap.to_disk_dict()
        restored = P115SubtreeSnapshot.from_disk_dict(raw, ttl=900.0)
        self.assertEqual(restored.items_by_id["12"]["is_top"], 1)
        self.assertEqual(restored.items_by_id["11"]["is_top"], 0)
        self.assertEqual(restored.items_by_id["22"]["is_top"], 1)

        # 对账同步已有节点 is_top（取消 12 置顶、开启 11 置顶）
        rec_res = restored.reconcile_dirs({
            "10": [
                {"id": "11", "parent_id": "10", "name": "B_Normal", "is_dir": True, "is_top": 1},
                {"id": "12", "parent_id": "10", "name": "Z_Pinned", "is_dir": True, "is_top": 0},
                {"id": "21", "parent_id": "10", "name": "a_file.mkv", "is_dir": False, "size": 100, "is_top": 0},
                {"id": "22", "parent_id": "10", "name": "z_pinned.mkv", "is_dir": False, "size": 200, "is_top": 1},
            ]
        })
        self.assertGreaterEqual(rec_res["updated"], 2)
        self.assertEqual((restored.items_by_id["11"]["is_top"], restored.items_by_id["12"]["is_top"]), (1, 0))

        # patch_top 原地修补并递增 rev
        rev_before = restored.rev
        self.assertTrue(restored.patch_top(["12"], top=True))
        self.assertEqual(restored.items_by_id["12"]["is_top"], 1)
        self.assertGreater(restored.rev, rev_before)

        # 局部嫁接保留原树 is_top（当平铺响应缺省 is_top 字段时）
        restored.replace_subtree(
            "10",
            dirs=[
                {"id": "11", "parent_id": "10", "name": "B_Normal", "is_dir": True},
                {"id": "12", "parent_id": "10", "name": "Z_Pinned", "is_dir": True},
            ],
            files=[{"id": "22", "parent_id": "10", "name": "z_pinned.mkv", "is_dir": False, "size": 200}],
        )
        self.assertEqual(restored.items_by_id["11"]["is_top"], 1)
        self.assertEqual(restored.items_by_id["12"]["is_top"], 1)
        self.assertEqual(restored.items_by_id["22"]["is_top"], 1)

    def test_set_top_live_bypass_and_busy_guard(self) -> None:
        self.drive.set_external_busy_fn(lambda: True)
        self.refused(self.drive.set_top, fids=[_OUTSIDE], from_cid="0", top=True, contains="整理")
        self.assertEqual(self.wrote("file_top"), 0)

        self.drive.set_external_busy_fn(lambda: False)
        res = self.drive.set_top(fids=[_OUTSIDE], from_cid=_SUB_MAPPED, top=True)
        self.assertEqual((res["top"], res["fids"]), (True, [_OUTSIDE]))
        self.assertEqual(self.wrote("file_top"), 1)
        self.assertTrue(self.drive._is_live_bypassed(_SUB_MAPPED))

    def test_sys_root_folders_rename_forbidden(self) -> None:
        from hub115.drive.service import DriveForbiddenError

        self.fake.dirs["3100000000000000101"] = ("0", "手机相册")
        self.fake.dirs["3100000000000000102"] = ("0", "云下载")
        self.fake.dirs["3100000000000000103"] = ("0", "最近接收")
        for cid, nm in (
            ("3100000000000000101", "手机相册"),
            ("3100000000000000102", "云下载"),
            ("3100000000000000103", "最近接收"),
        ):
            with self.subTest(name=nm):
                with self.assertRaises(DriveForbiddenError):
                    self.drive.rename(fid=cid, from_cid="0", new_name="NewName")
        self.assertEqual(self.fake.writes, [])

    def test_non_master_risk_pause_isolated_from_master(self) -> None:
        from hub115.drive.service import DriveService

        sub_drive = DriveService(
            lambda: self.cfg,
            logger=self.logs.append,
            account_id=99,
            provider="p115:99",
        )
        sub_api = LinksApi(sub_drive, logger=self.logs.append)
        risk_pause_path().unlink(missing_ok=True)

        self.fake.faults["add"] = "risk911"
        out = sub_api.handle("offline/add", {"cid": _OUTSIDE, "path": "/Inbox", "urls": [_MAGNET]})
        self.assertEqual(out["results"][0]["status"], "failed")
        # 副号命中风控不得写入全局冷却文件，不得波及主号
        self.assertFalse(risk_pause_path().exists())
        # 副号自身进入冷却，但主号仍可正常读取列表
        self.refused(sub_api.handle, "offline/list", {}, contains="冷却")
        master_list = self.api.handle("offline/list", {})
        self.assertIn("tasks", master_list)

    def test_root_sys_dirs_always_pinned_on_page_one_with_custom_page_size(self) -> None:
        # 构造 19 个根目录文件夹（15 个 ASCII 名称 + 3 个中文系统目录 + tmp），每页 15 条时三大系统目录必须留在第 1 页首位
        for i in range(1, 16):
            self.fake.dirs[f"3100000000000001{i:03d}"] = ("0", f"{i:02d}_Folder")
        self.fake.dirs["3100000000000001201"] = ("0", "手机相册")
        self.fake.dirs["3100000000000001202"] = ("0", "云下载")
        self.fake.dirs["3100000000000001203"] = ("0", "最近接收")
        self.fake.dirs["3100000000000001204"] = ("0", "tmp")

        reqs_before = self.fake.requests.count("dir")
        pg1 = self.drive.list_dir("0", offset=0, limit=15, order="file_name", asc=True)
        pg2 = self.drive.list_dir("0", offset=15, limit=15, order="file_name", asc=True)
        # 全根拉取 + 缓存切片：翻第 2 页 0 次额外 115 API
        self.assertEqual(self.fake.requests.count("dir"), reqs_before + 1)

        names1 = [x["name"] for x in pg1["items"]]
        names2 = [x["name"] for x in pg2["items"]]
        self.assertEqual(names1[:3], ["手机相册", "云下载", "最近接收"])
        self.assertEqual(len(names1), 15)
        for sys_nm in ("手机相册", "云下载", "最近接收"):
            self.assertNotIn(sys_nm, names2)
        self.assertIn("tmp", names2)

    def test_root_over_2000_boundary_no_gap_with_custom_page_size(self) -> None:
        # 2150 个根目录项、每页 150 条：off=1950 时 off+lim=2100 > 2000，应整页走原生偏移，不能丢弃 2000..2099
        for i in range(2150):
            self.fake.dirs[f"320000000000{i:06d}"] = ("0", f"R_{i:04d}")
        pg_edge = self.drive.list_dir("0", offset=1950, limit=150, order="file_name", asc=True)
        self.assertEqual(len(pg_edge["items"]), 150)

    def test_links_cache_generation_blocks_stale_refill_and_thread_safe(self) -> None:
        # 模拟读请求在 share/cancel 之前发出、之后才返回：旧读结果不得写回 120s 缓存
        gate, release = threading.Event(), threading.Event()
        orig_slist = self.fake._slist
        first_call = {"hit": False}

        def slow_slist(q, form):
            if not first_call["hit"]:
                first_call["hit"] = True
                gate.set()
                release.wait(5)
            return orig_slist(q, form)

        self.fake._slist = slow_slist
        res_holder: list[dict] = []
        t = threading.Thread(target=lambda: res_holder.append(self.api.handle("share/my", {"offset": 0, "limit": 30})))
        t.start()
        self.assertTrue(gate.wait(5))
        # 读请求在途期间执行取消分享，缓存代际递增
        self.api.handle("share/cancel", {"share_code": "swmy001"})
        release.set()
        t.join(5)
        self.assertEqual(len(res_holder), 1)
        # 随后再次读取必须穿透拉到已取消（state=4）的最新结果，绝不能被旧读污染
        fresh = self.api.handle("share/my", {"offset": 0, "limit": 30})
        self.assertEqual(fresh["items"][0]["state"], 4)


class WebGuardTest(_Base):
    def test_login_and_csrf_required(self) -> None:
        from hub115.web.server import WebApp, _make_handler, _Server

        log = logging.getLogger("test-links")
        log.addHandler(logging.NullHandler())
        app = WebApp(self.cfg, log)
        srv = _Server(("127.0.0.1", 0), _make_handler(app, verbose=False))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        def post_path(full_path, headers, payload=None):
            conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
            try:
                body = json.dumps(payload if payload is not None else {"cid": _OUTSIDE, "text": _MAGNET})
                conn.request("POST", full_path, body=body, headers=headers)
                res = conn.getresponse()
                return res.status, json.loads(res.read())
            finally:
                conn.close()

        def post(sub, headers):
            return post_path(f"/api/links/{sub}", headers)

        from hub115.web.server import COOKIE_NAME

        session = {"Cookie": f"{COOKIE_NAME}={app.auth.issue_token(1)}"}
        for sub in ("parse", "target", "offline/add", "offline/list", "offline/delete", "share/list", "share/receive", "share/my", "share/cancel", "share/update", "received/list", "received/delete"):
            self.assertEqual(post(sub, {"X-Hub115": "1"})[0], 401, sub)
            self.assertEqual(post(sub, session)[0], 403, sub)
            self.assertEqual(post_path(f"/api/p115/1/links/{sub}", {"X-Hub115": "1"})[0], 401, f"p115/{sub}")
            self.assertEqual(post_path(f"/api/p115/1/links/{sub}", session)[0], 403, f"p115/{sub}")
        # /api/drive/top 与 /api/p115/<aid>/top 鉴权、CSRF 及严格布尔校验
        for top_ep in ("/api/drive/top", "/api/p115/1/top"):
            self.assertEqual(post_path(top_ep, {"X-Hub115": "1"}, {"fids": [_OUTSIDE], "top": True})[0], 401, top_ep)
            self.assertEqual(post_path(top_ep, session, {"fids": [_OUTSIDE], "top": True})[0], 403, top_ep)
        st_bad_bool, data_bad_bool = post_path("/api/drive/top", {**session, "X-Hub115": "1"}, {"fids": [_OUTSIDE], "top": "0"})
        self.assertEqual(st_bad_bool, 400)
        self.assertIn("布尔值", data_bad_bool.get("error", ""))

        self.assertEqual(self.fake.requests, [])
        status, data = post("parse", {**session, "X-Hub115": "1"})
        self.assertEqual((status, data["items"][0]["kind"]), (200, "offline"))
        self.assertEqual(self.fake.requests, [])
        status, data = post("nope", {**session, "X-Hub115": "1"})
        self.assertEqual((status, data["submitted"]), (404, False))


if __name__ == "__main__":
    unittest.main()
