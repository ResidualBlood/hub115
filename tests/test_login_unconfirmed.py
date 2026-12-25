# -*- coding: utf-8 -*-
"""没能从 115 问到登录状态（断网、SSL、超时、代理、5xx、风控）不算 Cookie 失效；115 明确拒绝才算。

走真实 Life tick / 网盘服务 -> 客户端 -> transport，只替换最底层的 HTTP 发送。
"""

from __future__ import annotations

import http.client
import json
import logging
import ssl
import unittest
from dataclasses import replace
from unittest.mock import patch

from api115.auth import login_unconfirmed
from api115.errors import BatchError, HttpApiError
from api115.transport import _POOL
from hub115.drive.service import DriveError
from hub115.sync.life import LifeEngine
from hub115.web.server import WebApp
from test_health_components import _UID, _Base

_OK_USER = {"state": True, "user_id": int(_UID), "userkey": "k"}


def _reply(status: int, body):
    raw = (json.dumps(body) if isinstance(body, dict) else body).encode("utf-8")
    return lambda *_a, **_k: (status, "x", {}, raw)


def _broken(exc: Exception):
    def send(*_a, **_k):
        raise exc

    return send


UNREACHED = {
    "SSL 断连": _broken(ssl.SSLEOFError(8, "[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred (_ssl.c:1006)")),
    "对端直接断开": _broken(http.client.RemoteDisconnected("Remote end closed connection without response")),
    "超时": _broken(TimeoutError("timed out")),
    "代理隧道 502": _broken(OSError("Tunnel connection failed: 502 Bad Gateway")),
    "连接被拒": _broken(ConnectionRefusedError(111, "Connection refused")),
    "HTTP 503": _reply(503, "Service Unavailable"),
    "HTTP 502 页面含 99": _reply(502, "<html><style>body{width:99%}</style>Bad Gateway</html>"),
    "HTTP 429": _reply(429, "too many requests"),
    "HTTP 408": _reply(408, "Request Timeout"),
    "HTTP 200 验证页": _reply(200, "<html>captcha</html>"),
    "风控业务响应": _reply(200, {"state": False, "errno": 911, "error": "请验证账号"}),
}
REJECTED = {
    "errno 990001": _reply(200, {"state": False, "errno": 990001, "error": "登录超时，请重新登录"}),
    "errno 99": _reply(200, {"state": False, "errno": 99, "error": "请重新登录"}),
    "HTTP 401 JSON": _reply(401, {"state": False, "error": "unauthorized"}),
    "HTTP 401 空体": _reply(401, ""),
    "HTTP 401 带安全验证": _reply(401, {"code": 1001, "message": "请完成安全验证"}),
    "登录页": _reply(200, "<html>请重新登录</html>"),
    "403 登录页": _reply(403, "<html>登录已失效</html>"),
    "登录已失效带安全验证": _reply(200, {"state": False, "error": "登录已失效，请完成安全验证"}),
    "429 带请重新登录": _reply(429, {"errno": 99, "error": "请重新登录"}),
}


class _Case(_Base):
    def setUp(self) -> None:
        super().setUp()
        self.auth_cookie = self.tmp / "auth.txt"
        self.auth_cookie.write_text(f"UID={_UID}_D1_1; CID=c; SEID=s", encoding="utf-8")
        self._account(False)

    def _account(self, with_auth: bool) -> None:
        # 显式指定或禁用母 Cookie，避免读到本机默认路径上的文件
        auth = str(self.auth_cookie) if with_auth else False
        self.cfg = replace(self.cfg, account=replace(self.cfg.account, auth_cookie_path=auth))

    def send(self, fn) -> list[str]:
        urls: list[str] = []

        def recorded(method, url, **kw):
            urls.append(url)
            return fn(method, url, **kw)

        p = patch.object(_POOL, "send", recorded)
        p.start()
        self.addCleanup(p.stop)
        return urls

    def app(self) -> WebApp:
        with patch.object(WebApp, "_prewarm_ipgeo_async"):  # 后台读库线程会和临时目录清理抢文件
            app = WebApp(self.cfg, logging.getLogger("test_login_unconfirmed"))
        self.addCleanup(app.drive.close)  # 先停目录树线程，再删临时目录
        return app

    def tick(self):
        self.life(poll_id=1, next_poll_at=0)
        return LifeEngine(self.cfg, lambda _m: None).tick(force=True)


class TestUnreachedIsNotLoginFailure(_Case):
    def test_life_and_health_do_not_blame_the_cookie(self) -> None:
        for with_auth in (False, True):
            for name, fn in UNREACHED.items():
                with self.subTest(name, auth_cookie=with_auth):
                    self._account(with_auth)
                    self.life(status="idle", last_error="", fail_streak=0)
                    urls = self.send(fn)
                    rep = self.tick()
                    self.assertNotIn("cookie 无效", rep.error)
                    self.assertNotIn("请检查母 cookie", rep.error)
                    self.assertIn("无法向 115 确认", rep.error)
                    self.assertEqual((self.get()["master_cookie"], self.get()["life"]), ("unknown", "ok"))
                    self.assertEqual(len(urls), 1, urls)  # 不为此续登，不多打 115

    def test_recovers_by_itself(self) -> None:
        self.send(UNREACHED["SSL 断连"])
        for expected_life in ("ok", "ok", "error"):
            self.tick()
            self.assertEqual((self.get()["master_cookie"], self.get()["life"]), ("unknown", expected_life))
        self.send(_reply(200, {**_OK_USER, "data": {"list": []}}))
        self.tick()
        self.assertEqual((self.get()["master_cookie"], self.get()["life"]), ("ok", "ok"))

    def test_drive_page_does_not_ask_for_login(self) -> None:
        self.send(UNREACHED["SSL 断连"])
        app = self.app()
        with self.assertRaises(DriveError) as ctx:
            app.drive.list_dir("0")
        self.assertNotIn("登录已失效", str(ctx.exception))
        self.assertNotIn("need_master_login", ctx.exception.extra)
        self.assertIn("无法向 115 确认", str(ctx.exception))

    def test_manual_verify_says_unconfirmed(self) -> None:
        self.send(UNREACHED["超时"])
        app = self.app()
        status = app.master_status(live=True)
        self.assertFalse(status["live_ok"])
        self.assertIn("无法向 115 确认", status["live_error"])


class TestRejectionWins(unittest.TestCase):
    def test_login_failure_wording_beats_risk_and_captcha_wording(self) -> None:
        rejections = ("请重新登录", "登录超时，请重新登录", "登录已失效", "Cookie 可能已失效", "code=990001", "code=99",
                      "upload_info 失败 (HTTP 401): code=1001")
        noise = ("", " 请验证账号", " 安全验证", " 操作过于频繁", " 异常操作，风控")
        for said in rejections:
            for extra in noise:
                with self.subTest(said=said, extra=extra):
                    self.assertFalse(login_unconfirmed(BatchError(said + extra)))
                    for status in (200, 403):
                        page = HttpApiError(f"HTTP {status}: <html>{said}{extra}</html>", status_code=status, non_json=True)
                        self.assertFalse(login_unconfirmed(page))


class TestRejectionStillReported(_Case):
    def test_reported_invalid_on_the_first_tick(self) -> None:
        for name, fn in REJECTED.items():
            with self.subTest(name):
                self.life(status="idle", last_error="", fail_streak=0)
                self.send(fn)
                rep = self.tick()
                self.assertIn("115 cookie 无效或已过期", rep.error)
                self.assertEqual((self.get()["master_cookie"], self.get()["life"]), ("invalid", "error"))

    def test_auth_cookie_still_tries_to_relogin(self) -> None:
        self._account(True)
        for name, fn in REJECTED.items():
            with self.subTest(name):
                self.life(status="idle", last_error="", fail_streak=0)
                urls = self.send(fn)
                self.tick()
                self.assertGreater(len(urls), 1, urls)

    def test_relogin_failures_report_life_error_on_first_tick(self) -> None:
        self._account(True)
        cases = (
            ("双端 HTTP 401", f"UID={_UID}_D1_1; CID=c; SEID=s", REJECTED["HTTP 401 空体"]),
            ("母与工作同设备端", f"UID={_UID}_A1_1; CID=c; SEID=s", REJECTED["HTTP 401 空体"]),
            ("母与工作不同 UID", "UID=900000002_D1_1; CID=c; SEID=s", REJECTED["HTTP 401 空体"]),
        )
        for name, auth_text, fn in cases:
            with self.subTest(name):
                self.auth_cookie.write_text(auth_text, encoding="utf-8")
                self.life(status="idle", last_error="", fail_streak=0)
                self.send(fn)
                rep = self.tick()
                self.assertEqual(rep.status, "error")
                self.assertEqual(self.get()["life"], "error")

    def test_relogin_interrupted_by_network_is_not_reported_as_bad_auth_cookie(self) -> None:
        self._account(True)

        def send(method, url, **kw):
            if "uploadinfo" in url:
                return REJECTED["errno 990001"](method, url, **kw)
            raise TimeoutError("timed out")

        self.send(send)
        rep = self.tick()
        self.assertIn("无法向 115 确认", rep.error)
        self.assertNotIn("请检查母 cookie", rep.error)

    def test_drive_page_asks_for_login(self) -> None:
        self.send(REJECTED["errno 990001"])
        app = self.app()
        with self.assertRaises(DriveError) as ctx:
            app.drive.list_dir("0")
        self.assertIn("登录已失效", str(ctx.exception))
        self.assertTrue(ctx.exception.extra["need_master_login"])


if __name__ == "__main__":
    unittest.main()
