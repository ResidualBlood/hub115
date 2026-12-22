# -*- coding: utf-8 -*-
"""外发 Webhook：默认关闭、事件判定、重启去重、接收端故障、密钥脱敏。"""

from __future__ import annotations

import http.client
import json
import logging
import os
import socket
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from hub115.core.config import load_config
from hub115.web import webhook
from hub115.web.config_store import ConfigError, ConfigStore
from hub115.web.server import WebApp, _make_handler, _Server, effective_settings

_SECRET = "Bearer s3cret-value"
_PATH_TOKEN = "path-t0ken"


class _Receiver(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        self.got: list[tuple[str, dict, dict]] = []
        self.status = 204
        self.delay = 0.0
        super().__init__(("127.0.0.1", 0), _Hook)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def handle_error(self, request, client_address):
        pass


class _Hook(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.got.append((self.path, dict(self.headers), json.loads(body)))
        time.sleep(self.server.delay)
        self.send_response(self.server.status)
        if 300 <= self.server.status < 400:
            self.send_header("Location", "/elsewhere")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        env = patch.dict(os.environ, {"P115_LOCK_DIR": str(self.tmp / "locks"), "HTTP_PROXY": "http://127.0.0.1:1"})
        env.start()
        self.addCleanup(env.stop)
        self.rx = _Receiver()
        self.addCleanup(self.rx.server_close)
        self.addCleanup(self.rx.shutdown)
        self.url = f"http://127.0.0.1:{self.rx.server_address[1]}/hook/{_PATH_TOKEN}"
        self.cfg_path = self.tmp / "config.json"
        self.write_config({"enabled": True, "url": self.url, "header_value": _SECRET})
        self.log = logging.getLogger("test_webhook")

    def write_config(self, hook) -> None:
        raw = {
            "base_url": "http://127.0.0.1:8098",
            "db_path": str(self.tmp / "data" / "hub115.db"),
            "log_dir": str(self.tmp / "logs"),
            "account": {"cookie_path": str(self.tmp / "no-cookie"), "cookie_only": True},
            "emby": {"enabled": False},
            "proxy": {"vault_key_path": str(self.tmp / "vault.key")},
            "mappings": [{"name": "SecretLib", "cloud": "/SecretDir", "local_root": str(self.tmp / "strm"), "emby_root": "/strm"}],
        }
        if hook is not None:
            raw["webhook"] = hook
        self.cfg_path.write_text(json.dumps(raw), encoding="utf-8")
        self.cfg = load_config(self.cfg_path)


class TestEvents(_Base):
    def setUp(self) -> None:
        super().setUp()
        (self.tmp / "data").mkdir()
        self.values = {"life": "ok", "master_cookie": "ok", "last_task": "none", "risk_pause": "none"}
        fake = patch.object(webhook, "components", lambda *_: dict(self.values))
        fake.start()
        self.addCleanup(fake.stop)
        delays = patch.object(webhook, "_RETRY_DELAYS", (0.0, 0.01, 0.01))
        delays.start()
        self.addCleanup(delays.stop)
        self.notifier = self.restart()

    def restart(self) -> webhook.WebhookNotifier:
        n = webhook.WebhookNotifier(lambda: self.cfg, self.tmp / "data" / "web_tasks.json", self.log)
        n._load()
        return n

    def tick(self, times: int = 2, **values) -> list[tuple[str, str, str, str]]:
        self.values.update(values)
        start = len(self.rx.got)
        for _ in range(times):
            self.notifier._tick()
        return [(b["event"], b["component"], b["old_state"], b["new_state"]) for _, _, b in self.rx.got[start:]]

    def test_change_and_recovery_fire_once_each(self) -> None:
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.tick(4, life="error"), [("alert", "life", "ok", "error")])
        self.assertEqual(self.tick(4, life="stopped"), [("alert", "life", "error", "stopped")])
        self.assertEqual(self.tick(4, life="ok"), [("recovery", "life", "stopped", "ok")])
        self.assertEqual(self.tick(4, risk_pause="active"), [("alert", "risk_pause", "none", "active")])
        self.assertEqual(self.tick(4, risk_pause="none"), [("recovery", "risk_pause", "active", "none")])
        path, headers, body = self.rx.got[0]
        self.assertEqual(path, f"/hook/{_PATH_TOKEN}")
        self.assertEqual(headers["Authorization"], _SECRET)
        self.assertEqual(set(body), {"event", "component", "old_state", "new_state", "time", "message"})
        for private in ("SecretLib", "SecretDir", str(self.tmp), "s3cret", _PATH_TOKEN):
            self.assertNotIn(private, json.dumps([b for _, _, b in self.rx.got]))

    def test_unknown_disabled_and_jitter_are_not_events(self) -> None:
        self.tick()
        self.assertEqual(self.tick(life="unknown", master_cookie="unknown", risk_pause="unknown"), [])
        self.assertEqual(self.tick(life="disabled", last_task="stopped"), [])
        for value in ("error", "ok", "error", "ok"):
            self.assertEqual(self.tick(1, life=value), [])
        self.tick(life="error")
        self.assertEqual(self.tick(life="unknown"), [])  # 不当作恢复
        self.assertEqual(self.tick(life="ok"), [("recovery", "life", "error", "ok")])

    def test_first_seen_bad_alerts_and_restart_does_not_repeat(self) -> None:
        self.assertEqual(self.tick(master_cookie="missing"), [("alert", "master_cookie", "unknown", "missing")])
        self.notifier = self.restart()
        self.assertEqual(self.tick(4), [])
        self.notifier = self.restart()
        self.assertEqual(self.tick(master_cookie="ok"), [("recovery", "master_cookie", "missing", "ok")])

    def test_failures_are_bounded_logged_without_secrets_and_not_resent(self) -> None:
        self.tick()
        closed = socket.socket()
        closed.bind(("127.0.0.1", 0))
        refused = f"http://127.0.0.1:{closed.getsockname()[1]}/{_PATH_TOKEN}"
        closed.close()
        for case, value in (("500", "error"), ("302", "stopped"), ("timeout", "partial"), ("refused", "error")):
            with self.subTest(case=case), patch.object(webhook, "_TIMEOUT", 0.2):
                self.rx.status = int(case) if case.isdigit() else 204
                self.rx.delay = 0.5 if case == "timeout" else 0.0
                if case == "refused":
                    self.write_config({"enabled": True, "url": refused, "header_value": _SECRET})
                start = len(self.rx.got)
                with self.assertLogs(self.log, "WARNING") as logs:
                    self.tick(life=value)
                self.assertEqual(len(logs.output), 3)
                self.assertEqual(len(self.rx.got) - start, 0 if case == "refused" else 3)
                self.assertEqual({p for p, _, _ in self.rx.got}, {f"/hook/{_PATH_TOKEN}"})  # 不跟随重定向
                text = "\n".join(logs.output)
                self.assertNotIn("s3cret", text)
                self.assertNotIn(_PATH_TOKEN, text)
                with self.assertNoLogs(self.log, "WARNING"):
                    self.tick(4)

    def test_exit_or_config_change_during_retry_is_resent_later(self) -> None:
        self.tick()
        self.rx.status = 500
        self.notifier._stop.set()
        self.tick(life="error")
        self.rx.status = 204
        self.notifier = self.restart()
        self.assertEqual(self.tick(), [("alert", "life", "ok", "error")])

    def test_switching_off_between_polls_sends_nothing(self) -> None:
        self.tick()
        self.tick(1, life="error")
        self.write_config({"enabled": False, "url": self.url})
        self.assertEqual(self.tick(), [])

    def test_corrupt_state_file_does_not_stop_notifications(self) -> None:
        (self.tmp / "data" / "webhook_state.json").write_text("[broken", encoding="utf-8")
        with self.assertLogs(self.log, "WARNING"):
            self.notifier = self.restart()
        self.assertEqual(self.tick(life="error"), [("alert", "life", "unknown", "error")])


class TestThreadAndPanel(_Base):
    def serve(self) -> tuple[WebApp, object]:
        app = WebApp(self.cfg, self.log)
        self.addCleanup(lambda: [t.join(10) for t in self.threads()])
        self.addCleanup(app.webhook.stop)
        app.auth.load_or_init()
        srv = _Server(("127.0.0.1", 0), _make_handler(app, verbose=False))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        def call(method: str, path: str, body=None):
            conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
            try:
                with patch.object(app.auth, "verify_token", return_value=True):
                    conn.request(method, path, json.dumps(body) if body is not None else None, {"X-Hub115": "1"})
                    resp = conn.getresponse()
                    return resp.status, resp.read().decode("utf-8")
            finally:
                conn.close()

        return app, call

    @staticmethod
    def threads() -> list[threading.Thread]:
        return [t for t in threading.enumerate() if t.name == "hub115-webhook" and t.is_alive()]

    def test_disabled_by_default_starts_nothing(self) -> None:
        for hook in (None, {"enabled": False, "url": self.url}):
            with self.subTest(hook=hook):
                self.write_config(hook)
                app, _ = self.serve()
                app.webhook.sync()
                app.reload_cfg()
                self.assertEqual(self.threads(), [])
                self.assertFalse((self.tmp / "data" / "webhook_state.json").exists())
        self.assertEqual(self.rx.got, [])

    def test_thread_follows_the_enabled_switch(self) -> None:
        with patch.object(webhook, "_POLL_SECONDS", 0.05):
            app, _ = self.serve()
            app.webhook.sync()
            app.webhook.sync()
            self.assertEqual(len(self.threads()), 1)
            thread = self.threads()[0]
            app.reload_config_with(lambda store: store.save_settings({"webhook": {"enabled": False}}))
            thread.join(2)
            self.assertFalse(thread.is_alive())
            app.reload_config_with(lambda store: store.save_settings({"webhook": {"enabled": True}}))
            self.assertEqual(len(self.threads()), 1)
            thread = self.threads()[0]
            app.webhook.stop()
            thread.join(2)
            self.assertFalse(thread.is_alive())

    def test_health_stays_fast_while_receiver_hangs(self) -> None:
        self.rx.delay = 2.0
        with patch.object(webhook, "_POLL_SECONDS", 0.05):
            app, call = self.serve()
            app.webhook.sync()
            deadline = time.monotonic() + 5
            while not self.rx.got and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(self.rx.got)
            started = time.monotonic()
            self.assertEqual(call("GET", "/health")[0], 200)
            self.assertLess(time.monotonic() - started, 1.0)

    def test_settings_and_test_endpoint_never_expose_secrets(self) -> None:
        app, call = self.serve()
        status, body = call("GET", "/api/settings")
        self.assertEqual(status, 200)
        self.assertNotIn("s3cret", body)
        self.assertNotIn(_PATH_TOKEN, body)
        hook = json.loads(body)["webhook"]
        self.assertEqual((hook["url_set"], hook["header_value_set"]), (True, True))
        self.assertEqual(hook["url_display"], self.url.split("/hook")[0])

        status, body = call("POST", "/api/webhook/test", {})
        self.assertEqual(json.loads(body), {"ok": True, "error": ""})
        self.assertEqual(self.rx.got[-1][2]["event"], "test")
        self.rx.status = 500
        status, body = call("POST", "/api/webhook/test", {})
        self.assertEqual(json.loads(body), {"ok": False, "error": "HTTP 500"})

        # 面板回传空串时保留原值
        status, body = call("POST", "/api/settings", {"webhook": {"enabled": True, "url": "", "header_value": ""}})
        self.assertEqual(status, 200)
        self.assertEqual((app.cfg.webhook.url, app.cfg.webhook.header_value), (self.url, _SECRET))

    def test_save_rejects_bad_values_and_secret_reuse_on_new_url(self) -> None:
        store = ConfigStore(self.cfg_path)
        before = self.cfg_path.read_bytes()
        for patch_ in (
            {"url": "ftp://x/y"}, {"url": f"http://u:{_PATH_TOKEN}@host/x"}, {"url": "http://host:abc/"},
            {"url": "http://other.invalid/x"}, {"header_name": "Host"}, {"header_value": "a\r\nb: c"},
        ):
            with self.subTest(patch=patch_), self.assertRaises(ConfigError) as ctx:
                store.save_settings({"webhook": patch_})
            self.assertNotIn(_PATH_TOKEN, str(ctx.exception))
            self.assertNotIn("s3cret", str(ctx.exception))
        self.assertEqual(self.cfg_path.read_bytes(), before)
        cfg = store.save_settings({"webhook": {"url": "http://other.invalid/x", "clear_header_value": True}})
        self.assertEqual((cfg.webhook.url, cfg.webhook.header_value), ("http://other.invalid/x", ""))

    def test_bad_hand_written_config_only_disables_the_webhook(self) -> None:
        for hook in (
            {"enabled": True}, {"enabled": True, "url": f"file:///{_PATH_TOKEN}"}, {"enabled": "false", "url": self.url}, "junk",
        ):
            with self.subTest(hook=hook):
                self.write_config(hook)
                self.assertFalse(self.cfg.webhook.enabled)
                self.assertTrue(any("webhook" in w for w in self.cfg.warnings))
                self.assertNotIn(_PATH_TOKEN, "".join(self.cfg.warnings))


if __name__ == "__main__":
    unittest.main()
