# -*- coding: utf-8 -*-
"""PR 6 tests: cookie_only risk pause/retry, multi-version MediaSource isolation, and WS tunnel stability."""

from __future__ import annotations

import json
import logging
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from api115.client import P115ApiClient
from api115.errors import BatchError, BatchFatalError
from api115.ratelimit import P115Gate
from api115.transport import NativeOpenClient, _POOL, _http_json
from api115.utils import RISK_PAT
from hub115.core.config import DEFAULT_VIDEO_EXTS, AccountCfg, EmbyCfg, FilterCfg, HubConfig, ProxyCfg, SafetyCfg, SubtitleCfg
from hub115.proxy import server as proxy_server
from hub115.proxy.emby import NON_HUB_SOURCE, EmbyBridge
from hub115.proxy.server import ProxyRuntime, _ProxyServer, _make_handler
from hub115.vault import Vault


def _make_cfg(tmp: Path, emby_url: str = "http://127.0.0.1:8096") -> HubConfig:
    return HubConfig(
        config_path=tmp / "config.json", base_url="http://127.0.0.1:8098", db_path=tmp / "hub115.db",
        log_dir=tmp / "logs", account=AccountCfg(), filters=FilterCfg(video_exts=frozenset(DEFAULT_VIDEO_EXTS)),
        subtitles=SubtitleCfg(), safety=SafetyCfg(), mappings=(),
        emby=EmbyCfg(url=emby_url, api_key="k"),
        proxy=ProxyCfg(emby_url=emby_url, emby_api_key="k", vault_key_path=tmp / "vault.key"),
    )


class TestCookieRiskControl(unittest.TestCase):
    def test_risk_pat_and_call_cookie_pause_retry(self) -> None:
        for txt in ("code=911 msg=当前账号存在异常操作，请通过验证", "errno=911", "请完成安全验证", "请完成滑块验证", "账号存在异常操作"):
            self.assertRegex(txt, RISK_PAT)
        for non_risk in ("code=99 msg=请重新登录", "HTTP 401 unauthorized", "fid=123911456 not found", "errno=20018, message='fid=911 not found'", "请重新登录后再进行验证", "请先验证身份"):
            self.assertNotRegex(non_risk, RISK_PAT)

        gate = P115Gate(rate=3.0, risk_pause_seconds=5.0)
        gate.risk_pause_seconds = 0.01
        try:
            cli = P115ApiClient(cookie_str="UID=1_A1_1; CID=2; SEID=3", cookie_only=True, gate=gate, retries=2)
            calls = {"n": 0}
            def flaky(*_a: object, **_kw: object) -> dict[str, object]:
                calls["n"] += 1
                if calls["n"] == 1:
                    raise BatchError("download_url_app 失败: code=911 msg=当前账号存在异常操作，请通过验证")
                return {"state": True, "url": "https://cdn.example/ok"}
            with patch.object(gate.pause, "hit", wraps=gate.pause.hit) as spy_hit:
                self.assertTrue(cli._call_cookie("download_url", lambda _c: flaky)["state"])
            self.assertEqual(calls["n"], 2)
            spy_hit.assert_called_once_with(gate.risk_pause_seconds)
            always_risk = lambda *_a, **_kw: (_ for _ in ()).throw(BatchError("download_url_app 失败: code=911 msg=请完成人机验证"))
            with patch.object(gate.pause, "hit", wraps=gate.pause.hit) as spy_hit2:
                with self.assertRaises(BatchError) as ctx:
                    cli._call_cookie("download_url", lambda _c: always_risk)
            self.assertIn("风控", str(ctx.exception))
            self.assertEqual(spy_hit2.call_count, 2)
            # HTTP 403 carrying {"state":false,"errno":911} must not be masked by code=403; triggers risk pause & retry
            b911 = b'{"state":false,"errno":911}'
            with patch.object(gate.pause, "hit", wraps=gate.pause.hit) as spy_911:
                with patch.object(_POOL, "send", return_value=(403, "Forbidden", {}, b911)) as s1, self.assertRaises(BatchError):
                    cli.get_download_url("aoy2a4xkji8rhhhg")
                self.assertEqual(s1.call_count, 2)
                with patch.object(_POOL, "send", return_value=(403, "Forbidden", {}, b911)) as s2, self.assertRaises(BatchError):
                    cli.ensure_dir("r911/sub")
                self.assertEqual(s2.call_count, 2)
            self.assertEqual(spy_911.call_count, 4)
            login_exp = lambda *_a, **_kw: (_ for _ in ()).throw(BatchError("download_url_app 失败: code=99 msg=请重新登录"))
            with patch.object(gate.pause, "hit", wraps=gate.pause.hit) as spy_hit3:
                with patch.object(_POOL, "send", return_value=(200, "OK", {}, b'{"state":false,"errno":20018,"message":"fid=911 not found"}')) as spy_fid, self.assertRaises(BatchError):
                    cli.ensure_dir("fid911/sub")
                self.assertEqual(spy_fid.call_count, 1)
                with self.assertRaises(BatchFatalError):
                    cli._call_cookie("download_url", lambda _c: login_exp)
                for body, exc_cls in (
                    ("请重新登录后再进行验证".encode("utf-8"), BatchFatalError),
                    ('{"message":"请先验证身份"}'.encode("utf-8"), BatchError),
                    ('{"code":1001,"message":"请先验证身份"}'.encode("utf-8"), BatchError),
                ):
                    with patch.object(_POOL, "send", return_value=(401, "Unauthorized", {}, body)) as spy_s, self.assertRaises(exc_cls):
                        cli._call_cookie("check", lambda _c: _http_json, "https://example.invalid/check")
                    self.assertEqual(spy_s.call_count, 1)
                bodies_401 = (
                    '{"code":1001,"message":"请先验证身份"}'.encode("utf-8"),
                    '{"code":1001,"message":"请完成安全验证"}'.encode("utf-8"),
                    '{"state":null,"code":0,"message":"请先验证身份"}'.encode("utf-8"),
                    '{"state":true,"code":0,"message":"请先验证身份"}'.encode("utf-8"),
                )
                for b401 in bodies_401:
                    with patch.object(_POOL, "send", return_value=(401, "Unauthorized", {}, b401)) as spy_dl, self.assertRaises(BatchError):
                        cli.get_download_url("aoy2a4xkji8rhhhg")
                    self.assertEqual(spy_dl.call_count, 1)
                    with patch.object(_POOL, "send", return_value=(401, "Unauthorized", {}, b401)) as spy_mk, self.assertRaises(BatchError):
                        cli.ensure_dir("a/b")
                    self.assertEqual(spy_mk.call_count, 1)
                cli.open_client = NativeOpenClient(access_token="tok")
                with patch.object(cli, "_refresh_open_client_locked", return_value=False):
                    for b401 in bodies_401:
                        with patch.object(_POOL, "send", return_value=(401, "Unauthorized", {}, b401)) as spy_o1, self.assertRaises(BatchError):
                            cli._call_open("user_info_open", lambda c: c.user_info_open)
                        self.assertEqual(spy_o1.call_count, 1)
                        with patch.object(_POOL, "send", return_value=(401, "Unauthorized", {}, b401)) as spy_o2, self.assertRaises(BatchError):
                            cli._call_open("download_url_open", lambda c: c.download_url_open, "aoy2a4xkji8rhhhg")
                        self.assertEqual(spy_o2.call_count, 1)
            spy_hit3.assert_not_called()
        finally:
            gate.close()


class TestMultiVersionMediaSourceCache(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(); self.cfg = _make_cfg(Path(self._td.name))
        self.bridge = EmbyBridge(self.cfg, Vault(self.cfg.proxy.vault_key_path))
        self.url_4k = f"http://127.0.0.1:{self.cfg.gateway.port}/d/aoy2a4xkji8rhhhg/{'A' * 40}/movie.4k.mkv"
        self.url_hd = f"http://127.0.0.1:{self.cfg.gateway.port}/d/amrj1d8w3qnadhhhq/{'B' * 40}/movie.1080p.mkv"
    def tearDown(self) -> None:
        self._td.cleanup()

    def test_multi_version_isolation_and_single_version_fallback(self) -> None:
        self.bridge._put_source("item1", "old_ms", NON_HUB_SOURCE)
        payload = json.dumps({"MediaSources": [
            {"Id": "ms_4k", "Path": self.url_4k, "Size": 4000, "Container": "mkv"},
            {"Id": "ms_local", "Path": "/data/local/movie.mkv", "Size": 2000, "Container": "mkv"},
        ]}).encode("utf-8")
        self.bridge.rewrite_playback_info(payload, item_id="item1", path_prefix="", token="t", allow_transcode=False)
        self.assertNotIn(("item1", ""), self.bridge._source_cache)
        self.assertFalse(self.bridge.is_known_non_hub("item1", "ms_4k"))
        self.assertTrue(self.bridge.is_known_non_hub("item1", "ms_local"))
        self.bridge._source_cache.pop(("item1", "ms_4k"))
        self.assertEqual(self.bridge._get_source("item1", "ms_4k"), (False, None))

        emby_item = {"MediaSources": [{"Id": "ms_4k", "Path": self.url_4k}, {"Id": "ms_hd", "Path": self.url_hd}]}
        uid_g = "11111111111111111111111111111111"
        with patch.object(self.bridge, "_emby_json", return_value=emby_item):
            ref = self.bridge.resolve_stream_target("item2", "ms_4k", token="t", user_id=uid_g)
        self.assertTrue(ref is not None and ref.pickcode == "aoy2a4xkji8rhhhg")
        self.assertNotIn(("item2", ""), self.bridge._source_cache)
        mixed = {"Id": "item3", "Path": "/data/local/main.mkv", "MediaSources": [{"Id": "1", "Path": "/data/local/main.mkv"}, {"Id": "", "Path": self.url_4k}]}
        with patch.object(self.bridge, "_emby_json", return_value=mixed):
            self.assertIsNone(self.bridge.resolve_stream_target("item3", "", token="t", user_id=uid_g))
        # Missing Id in multi-version PlaybackInfo must not fall back to item_id and clobber Id==item_id local source
        pb_col = json.dumps({"MediaSources": [{"Id": "1", "Path": "/data/local/main.mkv"}, {"Id": "", "Path": self.url_4k}]}).encode("utf-8")
        self.bridge.rewrite_playback_info(pb_col, item_id="1", path_prefix="", token="t", allow_transcode=False)
        self.assertIsNone(self.bridge.resolve_stream_target("1", "1", token="t", user_id=uid_g))
        self.assertTrue(self.bridge.is_known_non_hub("1", "1"))
        one_alt = json.dumps({"MediaSources": [{"Id": "ms_4k", "Path": self.url_4k}]}).encode("utf-8")
        self.bridge.rewrite_playback_info(one_alt, item_id="item1", path_prefix="", token="t", allow_transcode=False)
        with patch.object(self.bridge, "_emby_json", return_value={"Id": "item1", "Path": "/data/local/movie.mkv"}) as mock_q:
            self.assertIsNone(self.bridge.resolve_stream_target("item1", "", token="t", user_id=uid_g))
            self.assertEqual(mock_q.call_count, 0)
            self.assertIsNone(self.bridge.resolve_stream_target("item1", "ms_missing", token="t", user_id=uid_g))
        self.assertNotIn(("item1", ""), self.bridge._source_cache)
        # Concurrent Path-only lookup reaching _put_source after multi-version mark must not overwrite explicit ("item_r", "hd")
        pb_race = json.dumps({"MediaSources": [{"Id": "4k", "Path": self.url_4k}, {"Id": "hd", "Path": "/data/local/hd.mkv"}]}).encode("utf-8")
        orig_resolve, fired = self.bridge._resolve_parsed_to_master, {"v": False}
        def racing_resolve(*a: object, **kw: object) -> object:
            if not fired["v"]:
                fired["v"] = True; self.bridge.rewrite_playback_info(pb_race, item_id="item_r", path_prefix="", token="t", allow_transcode=False)
            return orig_resolve(*a, **kw)
        with patch.object(self.bridge, "_emby_json", return_value={"Id": "item_r", "Path": self.url_4k}), \
             patch.object(self.bridge, "_resolve_parsed_to_master", side_effect=racing_resolve):
            self.assertIsNone(self.bridge.resolve_stream_target("item_r", "hd", token="t", user_id=uid_g))
        self.assertTrue(self.bridge.is_known_non_hub("item_r", "hd"))
        self.assertNotIn(("item_r", ""), self.bridge._source_cache)

        single = json.dumps({"MediaSources": [{"Id": "ms_only", "Path": self.url_4k}]}).encode("utf-8")
        self.bridge.rewrite_playback_info(single, item_id="item_s", path_prefix="", token="t", allow_transcode=False)
        self.assertEqual(self.bridge._get_source("item_s", "")[1].pickcode, "aoy2a4xkji8rhhhg")
        self.assertEqual(self.bridge._get_source("item_s", "other_ms"), (False, None))


class TestWebSocketTunnelStability(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(); self.up_srv = socket.create_server(("127.0.0.1", 0))
        self.cfg = _make_cfg(Path(self._td.name), emby_url=f"http://127.0.0.1:{self.up_srv.getsockname()[1]}")
        self.rt = ProxyRuntime(self.cfg, logging.getLogger("test_pr6"))
        self.server = _ProxyServer(("127.0.0.1", 0), _make_handler(self.rt)); self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    def tearDown(self) -> None:
        self.server.shutdown(); self.server.server_close(); self.up_srv.close(); self.rt.close(); self._td.cleanup()

    def test_idle_timeout_keepalive_and_sem_release(self) -> None:
        up_box: list[socket.socket] = []; created_up: list[socket.socket] = []; orig_create = socket.create_connection
        def accept_silent() -> None:
            c, _ = self.up_srv.accept(); c.recv(4096)
            c.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n"); up_box.append(c)
        t_up = threading.Thread(target=accept_silent, daemon=True); t_up.start()
        with patch.object(proxy_server, "_WS_IDLE_TIMEOUT", 0.25, create=True), patch.object(proxy_server, "_WS_SELECT_POLL", 0.05, create=True), \
             patch.object(proxy_server.socket, "create_connection", side_effect=lambda *a, **kw: (created_up.append(orig_create(*a, **kw)) or created_up[-1])):
            cli = orig_create(("127.0.0.1", self.port), timeout=3.0)
            try:
                cli.sendall(b"GET /embywebsocket HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
                self.assertIn(b"101 Switching Protocols", cli.recv(1024))
                self.assertNotEqual(created_up[0].getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE), 0)
                cli.settimeout(1.5); self.assertEqual(cli.recv(1024), b"")
            finally:
                cli.close(); t_up.join(timeout=1.0)
                for c in up_box: c.close()
        deadline = time.monotonic() + 1.0
        while self.server._conn_sem._value < 256 and time.monotonic() < deadline: time.sleep(0.02)
        self.assertEqual(self.server._conn_sem._value, 256)

    def test_ssl_pending_drained_and_write_timeout_set(self) -> None:
        up_r, up_w = socket.socketpair(); cli_a, cli_b = socket.socketpair()
        try:
            class _FakeSSL:
                def __init__(self, s: socket.socket) -> None:
                    self._s, self._buf, self._first, self.timeouts = s, bytearray(b"PART2"), True, []
                fileno, setsockopt, sendall, close = (lambda self: self._s.fileno()), (lambda self, *a: self._s.setsockopt(*a)), (lambda self, d: self._s.sendall(d)), (lambda self: self._s.close())
                def settimeout(self, t: float | None) -> None: self.timeouts.append(t); self._s.settimeout(t)
                def pending(self) -> int: return 0 if self._first else len(self._buf)
                def recv(self, n: int) -> bytes:
                    if self._first: self._first = False; return self._s.recv(n)
                    out = bytes(self._buf[:n]); del self._buf[:n]; return out
            fake_ssl = _FakeSSL(up_r); h_cls = _make_handler(self.rt); h = h_cls.__new__(h_cls)
            h.client_address = ("127.0.0.1", 12345)
            h.command, h.path, h.headers, h.connection, h.close_connection = "GET", "/embywebsocket", {"Host": "localhost"}, cli_a, False
            threading.Thread(target=lambda: (up_w.recv(4096), up_w.sendall(b"PART1")), daemon=True).start()
            with patch.object(proxy_server, "_WS_IDLE_TIMEOUT", 1.0, create=True), patch.object(proxy_server.socket, "create_connection", return_value=fake_ssl):
                t = threading.Thread(target=h._tunnel_websocket, daemon=True); t.start()
                cli_b.settimeout(0.5); got = b""
                while b"PART2" not in got: got += cli_b.recv(1024)
                up_w.close(); t.join(timeout=2.0)
            self.assertEqual(got, b"PART1PART2")
            self.assertTrue(any(t is not None and t > 0 for t in fake_ssl.timeouts))
        finally:
            for s in (up_r, up_w, cli_a, cli_b): s.close()


if __name__ == "__main__":
    unittest.main()
