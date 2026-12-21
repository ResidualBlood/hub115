# -*- coding: utf-8 -*-
"""PR 5 tests: Emby stream auth hardening, Vault DEK hijack prevention, and /_internal/* auth."""

from __future__ import annotations

import http.client
import io
import json
import logging
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest.mock import patch

from hub115.core.config import DEFAULT_VIDEO_EXTS, AccountCfg, EmbyCfg, FilterCfg, HubConfig, ProxyCfg, SafetyCfg, SubtitleCfg
from hub115.core.contracts import MasterFileRef
from hub115.core.db import connect
from hub115.playback.router import RouteDecision
from hub115.proxy.emby import EmbyBridge, extract_auth_user_hint, extract_emby_token
from hub115.proxy.server import ProxyRuntime, _ProxyServer, _make_handler
from hub115.vault import Vault

_VICTIM_UID = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
_BOB_UID = "11111111222222223333333344444444"
_REF = MasterFileRef(fid="1", pickcode="aoy2a4xkji8rhhhg", sha1="A" * 40, size=987654321, name="demo.mkv")


def _http_err(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("http://emby.local", code, "Unauthorized", hdrs=None, fp=io.BytesIO(b""))


def _make_cfg(tmp: Path) -> HubConfig:
    return HubConfig(
        config_path=tmp / "config.json", base_url="http://127.0.0.1:8098", db_path=tmp / "hub115.db",
        log_dir=tmp / "logs", account=AccountCfg(), filters=FilterCfg(video_exts=frozenset(DEFAULT_VIDEO_EXTS)),
        subtitles=SubtitleCfg(), safety=SafetyCfg(), mappings=(),
        emby=EmbyCfg(url="http://127.0.0.1:8096", api_key="admin-server-key"),
        proxy=ProxyCfg(emby_url="http://127.0.0.1:8096", emby_api_key="admin-server-key", vault_key_path=tmp / "vault.key"),
    )


class TestEmbyTokenResolution(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(); self.cfg = _make_cfg(Path(self._td.name))
        self.bridge = EmbyBridge(self.cfg, Vault(self.cfg.proxy.vault_key_path))
    def tearDown(self) -> None:
        self._td.cleanup()

    def test_forged_token_rejected_and_not_cached(self) -> None:
        with patch.object(self.bridge, "_emby_json", side_effect=_http_err(401)) as mock_emby:
            self.assertIsNone(self.bridge.resolve_token_user("forged-tok", user_hint=_VICTIM_UID))
            self.assertIsNone(self.bridge.resolve_token_user("forged-tok", user_hint=_VICTIM_UID))
            self.assertIsNone(self.bridge.resolve_token_user("forged-tok"))
        self.assertEqual(mock_emby.call_count, 3)
        self.assertEqual(self.bridge._token_cache, {})

    def test_service_key_isolation_and_direct_stream_url_preserves_user(self) -> None:
        def fake_json(path: str, *, method: str = "GET", token: str = "", **kw: object) -> object:
            if path == "/emby/System/Info" and token in ("regular-tok", "service-key"):
                return {"Id": "srv-1", "ServerName": "Emby"}
            if token == "regular-tok" and path == f"/emby/Users/{_VICTIM_UID}":
                return {"Id": _VICTIM_UID, "Name": "alice"}
            if token == "service-key" and path in (f"/emby/Users/{_VICTIM_UID}", f"/emby/Users/{_BOB_UID}"):
                return {"Id": _VICTIM_UID, "Name": "alice"} if path.endswith(_VICTIM_UID) else {"Id": _BOB_UID, "Name": "bob"}
            raise _http_err(403 if token == "regular-tok" else 401)

        strm_url = f"http://127.0.0.1:{self.cfg.gateway.port}/d/{_REF.pickcode}/{_REF.sha1}/demo.mkv"
        pb_raw = json.dumps({"MediaSources": [{"Id": "ms1", "Path": strm_url, "Size": 100}]}).encode("utf-8")
        with patch.object(self.bridge, "_emby_json", side_effect=fake_json):
            self.assertEqual(self.bridge.resolve_token_user("service-key")[1], "emby-token")
            self.bridge.observe_request("/Videos/100/stream.mkv", {}, {"api_key": ["service-key"], "UserId": [_VICTIM_UID]})
            self.assertEqual(self.bridge.resolve_token_user("service-key", user_hint=_VICTIM_UID), (_VICTIM_UID, "alice"))
            self.assertEqual(self.bridge.resolve_token_user("service-key")[1], "emby-token")
            self.assertIsNone(self.bridge.resolve_token_user("regular-tok", user_hint=_BOB_UID))
            for uid, name in ((_VICTIM_UID, "alice"), (_BOB_UID, "bob")):
                self.bridge.observe_request("/Items/100/PlaybackInfo", {}, {"UserId": [uid], "api_key": ["service-key"]})
                rewritten, cnt = self.bridge.rewrite_playback_info(pb_raw, item_id="100", path_prefix="", token="service-key", allow_transcode=False)
                self.assertEqual(cnt, 1)
                qs = urllib.parse.parse_qs(urllib.parse.urlsplit(json.loads(rewritten)["MediaSources"][0]["DirectStreamUrl"]).query)
                self.assertEqual(self.bridge.resolve_token_user(extract_emby_token({}, qs), user_hint=extract_auth_user_hint({}, qs)), (uid, name))


class TestProxyStreamAndInternalAuth(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(); self.cfg = _make_cfg(Path(self._td.name))
        self.rt = ProxyRuntime(self.cfg, logging.getLogger("test_pr5"))
        self.rt.emby._put_source("100", "ms1", _REF)
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            aad = f"user:{_VICTIM_UID}:h1"
            self.secret_id = self.rt.vault.seal_user(conn, "UID=1_A1_1; CID=2; SEID=3", password="pw", token="legit-tok", aad=aad)
            self.rt.vault.unseal_user(conn, self.secret_id, token="legit-tok", expected_aad=aad)
            conn.execute("INSERT INTO emby_users(emby_user_id, name, mode, enabled, created_at, updated_at) VALUES (?, 'alice', 'own', 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')", (_VICTIM_UID,))
            conn.execute("INSERT INTO accounts(kind, name, owner_emby_user_id, uid_hash, uid_masked, secret_id, state, enabled, created_at, updated_at) VALUES ('user', 'alice115', ?, 'h1', '1***', ?, 'active', 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')", (_VICTIM_UID, self.secret_id))
            conn.commit()
        finally:
            conn.close()
        self.server = _ProxyServer(("127.0.0.1", 0), _make_handler(self.rt)); self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    def tearDown(self) -> None:
        self.server.shutdown(); self.server.server_close(); self.rt.close(); self._td.cleanup()

    def _req(self, method: str, path: str, headers: dict[str, str] | None = None, body: bytes | None = None) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5.0)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
        finally:
            conn.close()

    def test_unauth_and_forged_vault_hijack_blocked_while_legit_clients_work(self) -> None:
        def fake_emby(path: str, *, method: str = "GET", token: str = "", **kw: object) -> object:
            if path == "/emby/System/Info" and token in ("legit-tok", "cold-tok"):
                return {"Id": "srv-1", "ServerName": "Emby"}
            if token == "legit-tok" and path == f"/emby/Users/{_VICTIM_UID}":
                return {"Id": _VICTIM_UID, "Name": "alice"}
            raise _http_err(401)

        with patch.object(self.rt.emby, "_emby_json", side_effect=fake_emby), \
             patch.object(self.rt.emby, "resolve_stream_target", wraps=self.rt.emby.resolve_stream_target) as spy_res:
            self.assertEqual(self._req("GET", f"/Videos/100/stream.mkv?Static=true&UserId={_VICTIM_UID}")[0], 401)
            st_h, hdr_h, _ = self._req("HEAD", f"/Videos/100/stream.mkv?Static=true&UserId={_VICTIM_UID}")
            self.assertEqual(st_h, 401)
            self.assertNotEqual(hdr_h.get("content-length"), str(_REF.size))
            self.assertEqual(self._req("GET", f"/Videos/100/stream.mkv?Static=true&UserId={_VICTIM_UID}&api_key=forged-tok")[0], 401)
            self.assertEqual(spy_res.call_count, 0)
            conn = connect(self.cfg.db_path, readonly=True)
            try:
                self.assertIsNone(conn.execute("SELECT 1 FROM vault_wraps WHERE secret_id=? AND lookup_hash=?", (self.secret_id, self.rt.vault.hash_lookup("forged-tok"))).fetchone())
            finally:
                conn.close()

            st_cold, hdr_cold, _ = self._req("HEAD", "/Videos/100/stream.mkv?Static=true", {"X-MediaBrowser-Token": "cold-tok"})
            self.assertEqual(st_cold, 200)
            self.assertEqual(hdr_cold.get("content-length"), str(_REF.size))
            with patch.object(self.rt.router, "route_stream", return_value=RouteDecision("redirect", 302, "https://cdn.example/v.mkv", "MASTER")):
                auth = f'MediaBrowser Client="Infuse", UserId="{_VICTIM_UID}", Token="legit-tok"'
                self.assertEqual(self._req("HEAD", "/Videos/100/stream.mkv?Static=true", {"X-Emby-Authorization": auth})[0], 200)
                st_g, hdr_g, _ = self._req("GET", f"/Videos/100/stream.mkv?Static=true&api_key=legit-tok&UserId={_VICTIM_UID}")
                self.assertEqual(st_g, 302)
                self.assertEqual(hdr_g.get("location"), "https://cdn.example/v.mkv")

            # Body-only UserId in Progress/Stopped renews & releases legit session, ignores forged token
            skey = self.rt.sessions.record_activity(emby_user_id=_VICTIM_UID, emby_user_name="alice", account_id=1, account_name="a", item_id="100", sha1="A" * 40, file_name="demo.mkv", tier="MASTER", client_type="Infuse", ua="Infuse", ip="127.0.0.1")
            h_cls = _make_handler(self.rt)
            h = h_cls.__new__(h_cls); h._passthrough = lambda pre_read_body=None: None
            body = json.dumps({"ItemId": "100", "UserId": _VICTIM_UID}).encode("utf-8")
            h._read_body = lambda _m=0: body
            h.headers = {"X-Emby-Token": "forged-tok"}; h._handle_play_stopped({})
            self.assertEqual(self.rt.sessions.active_count_for_user(_VICTIM_UID), 1)
            before = self.rt.sessions._sessions[skey].last_active_at
            h.headers = {"X-Emby-Token": "legit-tok"}; h._handle_play_progress({})
            self.assertGreater(self.rt.sessions._sessions[skey].last_active_at, before)
            h._handle_play_stopped({})
            self.assertEqual(self.rt.sessions.active_count_for_user(_VICTIM_UID), 0)

    def test_internal_endpoints_require_token_and_reject_proxy_headers(self) -> None:
        tok = self.rt.vault.internal_token
        self.assertEqual(self._req("GET", "/_internal/status")[0], 403)
        self.assertEqual(self._req("GET", "/_internal/status", {"X-Hub115-Internal": "wrong"})[0], 403)
        for hdr in ("X-Forwarded-For", "Forwarded", "X-Real-IP", "CF-Connecting-IP"):
            self.assertEqual(self._req("GET", "/_internal/status", {"X-Hub115-Internal": tok, hdr: "1.2.3.4"})[0], 403)
        st_ok, _, body = self._req("GET", "/_internal/status", {"X-Hub115-Internal": tok})
        self.assertEqual(st_ok, 200)
        self.assertEqual(json.loads(body.decode("utf-8")).get("status"), "ok")


if __name__ == "__main__":
    unittest.main()
