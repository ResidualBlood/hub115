# -*- coding: utf-8 -*-
"""PR 8 tests: _is_life_busy, dashboard UA stats, local/list POST & tidy PATCH/PUT routes, public_settings mask, entrypoint reap."""

from __future__ import annotations

import http.client
import importlib.util
import json
import logging
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import hub115
from hub115.core.config import load_config
from hub115.core.db import connect, fs_ops_add
from hub115.web.config_store import SECRET_PLACEHOLDER, ConfigStore
from hub115.web.server import COOKIE_NAME, WebApp, _make_handler, _Server


def _write_cfg(tmp: Path, *, proxy_api_key: str = "") -> Path:
    p = tmp / "config.json"
    p.write_text(json.dumps({
        "base_url": "http://127.0.0.1:8098",
        "db_path": str(tmp / "data" / "hub115.db"),
        "log_dir": str(tmp / "logs"),
        "account": {"cookie_path": str(tmp / "cookie.txt"), "cookie_only": True},
        "emby": {"enabled": False, "url": "http://127.0.0.1:8096", "api_key": "emby-secret"},
        "proxy": {"emby_url": "http://127.0.0.1:8096", "emby_api_key": proxy_api_key, "vault_key_path": str(tmp / "vault.key")},
        "mappings": [],
    }), encoding="utf-8")
    return p


def _make_app(tmp: Path) -> WebApp:
    cfg = load_config(_write_cfg(tmp, proxy_api_key="proxy-secret-key"))
    lg = logging.getLogger(f"test_pr8_{tmp.name}")
    lg.handlers.clear()
    lg.addHandler(logging.NullHandler())
    return WebApp(cfg, lg)


class TestPR8WebDockerFixes(unittest.TestCase):
    def test_is_life_busy_checks_fs_ops_and_logs_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app = _make_app(Path(td))
            busy_fn = app.life_runner._extra_busy_fn
            assert busy_fn is not None
            self.assertFalse(busy_fn())
            conn = connect(app.cfg.db_path, readonly=False)
            try:
                fs_ops_add(conn, op="mkdir", uid="11111", payload={"items": []})
            finally:
                conn.close()
            self.assertTrue(busy_fn())
            with patch("hub115.web.server.connect", side_effect=RuntimeError("db boom")), patch.object(app.log, "warning") as warn:
                self.assertFalse(busy_fn())
                self.assertTrue(warn.called)
            conn2 = connect(app.cfg.db_path, readonly=False)
            try:
                conn2.execute("DROP TABLE fs_ops")
            finally:
                conn2.close()
            with patch.object(app.log, "warning") as warn2:
                self.assertFalse(busy_fn())
                self.assertTrue(warn2.called)

    def test_dashboard_stats_reads_gateway_user_agents(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app = _make_app(Path(td))
            fake_proxy = {"stats": {"totals": {"req": 12, "ok": 12, "fail": 0}, "hours": [], "user_agents": [{"label": "Infuse", "req": 12}]}}
            with patch.object(app, "proxy_req", return_value=(fake_proxy, "")):
                res = app.dashboard_stats("24h")
            self.assertEqual(len(res["ua_direct"]), 1)
            self.assertEqual((res["ua_direct"][0]["client"], res["ua_direct"][0]["count"]), ("Infuse", 12))

    def test_post_local_list_and_patch_put_tidy_jobs_routes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            app = _make_app(tmp)
            app.auth.load_or_init()
            tok = app.auth.issue_token(1)
            srv = _Server(("127.0.0.1", 0), _make_handler(app, verbose=False))
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                port = srv.server_address[1]
                hdr = {"Cookie": f"{COOKIE_NAME}={tok}", "X-Hub115": "1", "Content-Type": "application/json"}
                with patch.object(app.local_fs, "list_dir", return_value={"path": str(tmp), "entries": []}) as lm:
                    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    c.request("POST", "/api/local/list", body=json.dumps({"path": str(tmp), "dirs_only": False}), headers=hdr)
                    r = c.getresponse()
                    body = json.loads(r.read().decode("utf-8"))
                    c.close()
                self.assertEqual((r.status, body["ok"]), (200, True))
                lm.assert_called_once_with(str(tmp), dirs_only=False)

                with patch("hub115.tidy.endpoints.handle_job_delete") as dm:
                    for method in ("PATCH", "PUT"):
                        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                        c.request(method, "/api/tidy/jobs/123?purge=1", body="{}", headers=hdr)
                        r = c.getresponse()
                        r.read()
                        c.close()
                        self.assertEqual(r.status, 404)
                    dm.assert_not_called()
            finally:
                srv.shutdown()
                srv.server_close()

    def test_public_settings_masks_proxy_emby_api_key(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            pub = ConfigStore(_write_cfg(tmp, proxy_api_key="proxy-secret-xyz")).public_settings()
            self.assertEqual((pub["proxy"]["emby_api_key_set"], pub["proxy"]["emby_api_key"]), (True, SECRET_PLACEHOLDER))
            self.assertNotIn("proxy-secret-xyz", json.dumps(pub))
            pub2 = ConfigStore(_write_cfg(tmp, proxy_api_key="")).public_settings()
            self.assertEqual((pub2["proxy"]["emby_api_key_set"], pub2["proxy"]["emby_api_key"]), (False, ""))

    def test_entrypoint_reap_preserves_managed_exit_code(self) -> None:
        ep = Path(hub115.__file__).resolve().parents[1] / "docker" / "entrypoint.py"
        spec = importlib.util.spec_from_file_location("hub115_docker_entrypoint", ep)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        proc = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(42)"])
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                sp = Path(f"/proc/{proc.pid}/stat")
                if sp.is_file() and " Z " in sp.read_text(encoding="utf-8", errors="ignore"):
                    break
                time.sleep(0.02)
            mod._reap_children({"svc": proc})
            self.assertEqual((proc.returncode, proc.poll()), (42, 42))
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


if __name__ == "__main__":
    unittest.main()
