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
        if ep in ("add", "del", "receive", "share_cancel"):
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
            return {"task_lists": "tasks", "task_del": "del"}[q["ac"]]
        if u.hostname == "webapi.115.com" and u.path.startswith("/share/"):
            return {"snap": "snap", "receive": "receive", "slist": "slist", "updateshare": "share_cancel"}[u.path.rsplit("/", 1)[1]]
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
        return {"state": True, "path": [{"cid": "0", "name": "文件"}, *chain], "data": kids, "count": len(kids)}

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
        return {"state": True, "page": int(q["page"]), "page_count": 1, "tasks": self.tasks or None, "quota": self.quota, "total": 10}

    def _del(self, _q, form):
        assert form["flag"] == "0", "绝不能删除源文件"
        self.tasks = [t for t in self.tasks if t["info_hash"] != form["hash[0]"]]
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
        return {"state": True, "count": len(self.my_shares), "list": self.my_shares[off:off + lim]}

    def _share_cancel(self, _q, form):
        assert form["action"] == "cancel"
        sc = form["share_code"]
        for it in self.my_shares:
            if it["share_code"] == sc:
                it["share_state"] = 4
                it["share_state_text"] = "已取消"
                return {"state": True}
        return {"state": False, "errno": 4100026, "error": "分享不存在"}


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
        self.assertTrue(it["is_dir"])

        self.refused(self.api.handle, "share/cancel", {"share_code": "../bad"}, contains="格式错误")
        out = self.api.handle("share/cancel", {"share_code": "swmy001"})
        self.assertEqual(out["status"], "cancelled")
        self.assertEqual(self.wrote("share_cancel"), 1)
        res2 = self.api.handle("share/my", {"offset": 0, "limit": 50})
        self.assertEqual(res2["items"][0]["state"], 4)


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

        def post(sub, headers):
            conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
            try:
                conn.request("POST", f"/api/links/{sub}", body=json.dumps({"cid": _OUTSIDE, "text": _MAGNET}), headers=headers)
                res = conn.getresponse()
                return res.status, json.loads(res.read())
            finally:
                conn.close()

        from hub115.web.server import COOKIE_NAME

        session = {"Cookie": f"{COOKIE_NAME}={app.auth.issue_token(1)}"}
        for sub in ("parse", "target", "offline/add", "offline/list", "offline/delete", "share/list", "share/receive", "share/my", "share/cancel"):
            self.assertEqual(post(sub, {"X-Hub115": "1"})[0], 401, sub)
            self.assertEqual(post(sub, session)[0], 403, sub)
        self.assertEqual(self.fake.requests, [])
        status, data = post("parse", {**session, "X-Hub115": "1"})
        self.assertEqual((status, data["items"][0]["kind"]), (200, "offline"))
        self.assertEqual(self.fake.requests, [])
        status, data = post("nope", {**session, "X-Hub115": "1"})
        self.assertEqual((status, data["submitted"]), (404, False))


if __name__ == "__main__":
    unittest.main()
