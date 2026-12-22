# -*- coding: utf-8 -*-
"""/health components：各枚举值、跨进程风控停顿、读取失败时的降级与脱敏。"""

from __future__ import annotations

import http.client
import json
import logging
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from api115.ratelimit import Pause, risk_pause_path
from hub115.core.config import load_config
from hub115.core.db import connect, life_set_state
from hub115.web.health import components
from hub115.web.server import WebApp, _make_handler, _Server

_UID = "900000001"
_MAPS = ("SecretLibA", "SecretLibB")


class _Base(unittest.TestCase):
    life_enabled = True

    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        env = patch.dict(os.environ, {"P115_LOCK_DIR": str(self.tmp / "locks")})
        env.start()
        self.addCleanup(env.stop)
        self.cookie = self.tmp / "cookie.txt"
        self.cookie.write_text(f"UID={_UID}_A1_1; CID=c; SEID=s", encoding="utf-8")
        old = time.time() - 7 * 86400
        os.utime(self.cookie, (old, old))
        cfg_path = self.tmp / "config.json"
        cfg_path.write_text(json.dumps({
            "base_url": "http://127.0.0.1:8098",
            "db_path": str(self.tmp / "data" / "hub115.db"),
            "log_dir": str(self.tmp / "logs"),
            "account": {"cookie_path": str(self.cookie), "cookie_only": True},
            "life": {"enabled": self.life_enabled},
            "emby": {"enabled": False},
            "proxy": {"vault_key_path": str(self.tmp / "vault.key")},
            "mappings": [
                {"name": n, "cloud": f"/{n}", "local_root": str(self.tmp / "strm" / n), "emby_root": f"/strm/{n}"}
                for n in _MAPS
            ],
        }), encoding="utf-8")
        self.cfg = load_config(cfg_path)
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            for i, name in enumerate(_MAPS):
                conn.execute(
                    "INSERT INTO mappings(name, cloud_cid, cloud_path, local_root, emby_root, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, '', '')", (name, str(100 + i), f"/{name}", "/x", "/y"),
                )
        finally:
            conn.close()
        self.history = self.cfg.db_path.parent / "web_tasks.json"
        self.life(status="idle", uid=_UID, last_poll_at=int(time.time()))

    def life(self, **kv) -> None:
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            life_set_state(conn, **kv)
        finally:
            conn.close()

    def hold(self, *names: str) -> None:
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            for name in names:
                conn.execute("UPDATE mappings SET life_flag = 'held' WHERE name = ?", (name,))
        finally:
            conn.close()

    def tasks(self, *records: dict) -> None:
        self.history.write_text(json.dumps(list(records)), encoding="utf-8")

    def get(self) -> dict[str, str]:
        return components(self.cfg, self.history)


def _task(status: str, *, api_calls: int = 0, fatal_error: str = "", age: int = 60) -> dict:
    return {"status": status, "api_calls": api_calls, "fatal_error": fatal_error, "finished_at": time.time() - age}


class TestLife(_Base):
    def test_ok_partial_stopped(self) -> None:
        self.assertEqual(self.get()["life"], "ok")
        self.hold(_MAPS[0])
        self.assertEqual(self.get()["life"], "partial")
        self.hold(_MAPS[1])
        self.assertEqual(self.get()["life"], "stopped")

    def test_stopped_states(self) -> None:
        for kv in ({"status": "tripped"}, {"status": "flood"}, {"status": "paused"}, {"status": "idle", "paused": 1}):
            with self.subTest(kv=kv):
                self.life(**kv)
                self.assertEqual(self.get()["life"], "stopped")

    def test_error_states(self) -> None:
        for kv in ({"status": "error"}, {"status": "backoff"}, {"status": "idle", "needs_full": 1, "last_error": "x"}):
            with self.subTest(kv=kv):
                self.life(**kv)
                self.assertEqual(self.get()["life"], "error")

    def test_unknown_when_stale_switched_or_unreadable(self) -> None:
        self.life(last_poll_at=int(time.time()) - 7200)
        self.assertEqual(self.get()["life"], "unknown")
        self.life(last_poll_at=int(time.time()), uid="900000002")
        self.assertEqual(self.get()["life"], "unknown")
        self.cfg.db_path.write_bytes(b"not a database" * 100)
        for extra in ("-wal", "-shm"):
            Path(str(self.cfg.db_path) + extra).unlink(missing_ok=True)
        self.assertEqual(self.get()["life"], "unknown")


class TestLifeDisabled(_Base):
    life_enabled = False

    def test_disabled(self) -> None:
        self.assertEqual(self.get()["life"], "disabled")


class TestMasterCookie(_Base):
    def state(self) -> str:
        return self.get()["master_cookie"]

    def test_ok_from_poll_or_task(self) -> None:
        self.assertEqual(self.state(), "ok")
        self.life(last_poll_at=0)
        self.tasks(_task("ok", api_calls=3))
        self.assertEqual(self.state(), "ok")

    def test_invalid_from_life_error(self) -> None:
        for text in ("Cookie life_behavior_detail 登录已失效: x", "Cookie fs_files 失败 (HTTP 401): x", "errno 99 请重新登录"):
            for status in ("error", "yield", "paused"):
                with self.subTest(text=text, status=status):
                    self.life(status=status, last_error=text)
                    self.assertEqual(self.state(), "invalid")

    def test_task_login_failure_is_not_hidden_by_later_unrelated_tasks(self) -> None:
        self.life(last_poll_at=int(time.time()) - 600)
        self.tasks(_task("lock_busy", age=10), _task("ok", age=20), _task("failed", fatal_error="Cookie x 登录已失效", age=60))
        self.assertEqual(self.state(), "invalid")
        self.life(last_poll_at=int(time.time()))  # 之后成功拉取过
        self.assertEqual(self.state(), "ok")

    def test_relogin_discards_old_failure(self) -> None:
        self.tasks(_task("failed", fatal_error="登录已失效", age=60))
        self.life(last_poll_at=0)
        os.utime(self.cookie)
        self.assertEqual(self.state(), "unknown")

    def test_ambiguous_verify_failure_is_not_ok(self) -> None:
        self.life(status="error", last_error="115 cookie 无效或已过期，请重新扫码登录：URLError: timed out")
        self.assertEqual(self.state(), "unknown")

    def test_missing(self) -> None:
        self.cookie.write_text("garbage", encoding="utf-8")
        self.assertEqual(self.state(), "missing")
        self.cookie.unlink()
        self.assertEqual(self.state(), "missing")

    def test_poll_in_same_second_before_cookie_rewrite_is_not_ok(self) -> None:
        now = int(time.time())
        self.life(last_poll_at=now)
        os.utime(self.cookie, (now + 0.9, now + 0.9))
        self.assertEqual(self.state(), "unknown")

    def test_task_record_with_wrong_field_types_is_unknown(self) -> None:
        self.life(last_poll_at=0)
        self.tasks({**_task("ok"), "api_calls": "0"})
        self.assertEqual(self.state(), "unknown")
        self.life(last_poll_at=int(time.time()) - 600)
        self.tasks({"status": "failed", "fatal_error": "登录已失效"})  # 失败时间缺失，不能让旧成功顶上
        self.assertEqual(self.state(), "unknown")

    def test_empty_cookie_field_is_missing(self) -> None:
        for field in ("SEID=", "SEID= ; x=1"):
            with self.subTest(field=field):
                self.cookie.write_text(f"UID={_UID}_A1_1; CID=c; {field}", encoding="utf-8")
                os.utime(self.cookie, (time.time() - 3600,) * 2)
                self.assertEqual(self.state(), "missing")
                self.assertEqual(self.get()["life"], "unknown")

    def test_unknown_without_recent_or_readable_evidence(self) -> None:
        self.life(last_poll_at=int(time.time()) - 2 * 86400)
        self.assertEqual(self.state(), "unknown")
        self.life(last_poll_at=int(time.time()))
        self.history.write_text("{broken", encoding="utf-8")
        self.assertEqual(self.state(), "unknown")


class TestLastTask(_Base):
    def test_every_value(self) -> None:
        self.assertEqual(self.get()["last_task"], "none")
        self.tasks()
        self.assertEqual(self.get()["last_task"], "none")
        cases = {
            "ok": "ok", "partial": "partial", "tripped": "tripped", "stopped": "stopped",
            "failed": "failed", "lock_busy": "failed", "config_error": "failed", "weird": "unknown",
        }
        for status, want in cases.items():
            with self.subTest(status=status):
                self.tasks(_task(status), _task("ok"))
                self.assertEqual(self.get()["last_task"], want)
        for broken in ("{broken", '{"a": 1}', "[1]"):
            self.history.write_text(broken, encoding="utf-8")
            self.assertEqual(self.get()["last_task"], "unknown")


class TestRiskPause(_Base):
    def state(self) -> str:
        return self.get()["risk_pause"]

    def test_other_process_pause_is_visible_then_expires(self) -> None:
        self.assertEqual(self.state(), "none")
        # 子进程进入停顿后直接被强杀，记录仍按到期时间失效
        code = "import os; from api115.ratelimit import Pause; Pause().hit(2); os._exit(1)"
        subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[1], check=False, timeout=30)
        self.assertEqual(self.state(), "active")
        time.sleep(2.2)
        self.assertEqual(self.state(), "none")

    def test_concurrent_processes_keep_longest_pause(self) -> None:
        code = "import sys; from api115.ratelimit import Pause; Pause().hit(float(sys.argv[1]))"
        procs = [
            subprocess.Popen([sys.executable, "-c", code, str(s)], cwd=Path(__file__).resolve().parents[1])
            for s in (900, 5, 60, 5, 300, 5)
        ]
        self.assertEqual([p.wait(timeout=60) for p in procs], [0] * len(procs))
        self.assertGreater(float(risk_pause_path().read_text()), time.time() + 800)

    def test_corrupt_record_is_unknown_and_gets_overwritten(self) -> None:
        risk_pause_path().parent.mkdir(parents=True)
        for text in ("", "junk", "nan", "inf", str(time.time() + 10 ** 7)):
            with self.subTest(text=text):
                risk_pause_path().write_text(text, encoding="utf-8")
                self.assertEqual(self.state(), "unknown")
                Pause().hit(30)
                self.assertEqual(self.state(), "active")

    def test_unwritable_record_does_not_break_pause(self) -> None:
        (self.tmp / "locks").write_text("a file, not a directory", encoding="utf-8")
        pause = Pause()
        pause.hit(30)
        self.assertGreater(pause.until, time.monotonic())
        self.assertEqual(self.state(), "unknown")


class TestHealthRoute(_Base):
    def test_response_is_200_fast_and_sanitized_even_when_db_is_locked(self) -> None:
        log = logging.getLogger("test_health")
        log.addHandler(logging.NullHandler())
        app = WebApp(self.cfg, log)
        srv = _Server(("127.0.0.1", 0), _make_handler(app, verbose=False))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        def call() -> tuple[int, str]:
            conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
            try:
                conn.request("GET", "/health")
                resp = conn.getresponse()
                return resp.status, resp.read().decode("utf-8")
            finally:
                conn.close()

        status, body = call()
        data = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual((data["status"], data["task_running"]), ("ok", False))
        self.assertEqual(set(data), {"status", "version", "task_running", "components"})
        self.assertEqual(data["components"], {"life": "ok", "master_cookie": "ok", "last_task": "none", "risk_pause": "none"})
        for secret in (_UID, *_MAPS, str(self.tmp), "SEID"):
            self.assertNotIn(secret, body)

        locker = sqlite3.connect(str(self.cfg.db_path), isolation_level=None)
        self.addCleanup(locker.close)
        locker.execute("PRAGMA locking_mode=EXCLUSIVE")
        locker.execute("BEGIN EXCLUSIVE")
        locker.execute("UPDATE life_state SET fail_streak = 1")
        app.tasks._lock.acquire()  # 任务结束写历史时持有的锁
        self.addCleanup(app.tasks._lock.release)
        started = time.monotonic()
        status, body = call()
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(status, 200)
        got = json.loads(body)["components"]
        self.assertEqual((got["life"], got["master_cookie"]), ("unknown", "unknown"))


if __name__ == "__main__":
    unittest.main()
