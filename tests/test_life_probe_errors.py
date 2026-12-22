# -*- coding: utf-8 -*-
"""未知父目录探测：只有 115 业务响应里的 20018 算目录已删；其他失败保留事件下一轮重试。

走真实 P115ApiClient -> transport -> Life tick，只替换最底层的 HTTP 发送。
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from api115.client import P115ApiClient
from api115.pickcode import id_to_pickcode
from api115.ratelimit import P115Gate
from api115.transport import _POOL, NativeOpenClient
from hub115.core.db import dir_probe_get
from test_life_per_mapping_trip import CIDS, _Env

PID = "5555"  # 本地还不认识的父目录


def _reply(status: int, body: str):
    return lambda *_a, **_k: (status, "Not Found" if status == 404 else "x", {}, body.encode("utf-8"))


def _broken(exc: Exception):
    def send(*_a, **_k):
        raise exc

    return send


FAULTS = {
    "HTTP 404 页面": _reply(404, "<html><title>404 Not Found</title></html>"),
    "HTTP 404 空体": _reply(404, ""),
    "代理隧道 404": _broken(OSError("Tunnel connection failed: 404 Not Found")),
    "HTTP 403 正文含 not found": _reply(403, "<html>upstream not found</html>"),
    "HTTP 429 正文含 not found": _reply(429, "rate limit record not found"),
    "HTTP 503 正文含 not found": _reply(503, "<html>host not found</html>"),
    "HTTP 502 正文含 20018": _reply(502, "<html>bad gateway, request id: 20018</html>"),
    "HTTP 404 即使带 20018": _reply(404, '{"state":false,"errno":20018,"error":"x"}'),
    "风控提示含不存在": _reply(200, '{"state":false,"errno":911,"error":"安全验证记录不存在"}'),
    "其他业务错误码": _reply(200, '{"state":false,"errno":50038,"error":"目录不存在"}'),
}


class _Ancestors:
    """让夹具的 get_dir_ancestors 走真实客户端。"""

    def __init__(self, client: P115ApiClient):
        self.client = client

    def __getitem__(self, pid: str):
        return self.client.get_dir_ancestors(pid)


class TestLifeProbeErrors(unittest.TestCase):
    def setUp(self) -> None:
        lock_dir = tempfile.TemporaryDirectory()  # 风控停顿记录写到临时目录
        self.addCleanup(lock_dir.cleanup)
        p = patch.dict(os.environ, {"P115_LOCK_DIR": lock_dir.name})
        p.start()
        self.addCleanup(p.stop)

    def _env(self, channel: str = "cookie") -> _Env:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        env = _Env(Path(td.name))
        env.safety(max_delete_count=10, max_delete_ratio=1.0)
        env.ev(2, "f1", "V.mkv")
        env.tick()
        gate = P115Gate(rate=3.0, risk_pause_seconds=5.0)
        gate.risk_pause_seconds = 0.01
        client = P115ApiClient(cookie_str="UID=1_A1_1; CID=2; SEID=3", cookie_only=True, gate=gate, retries=1)
        if channel == "open":
            client.open_client = NativeOpenClient(access_token="t")
        env.ancestors = _Ancestors(client)
        return env

    def _tick(self, env: _Env, send) -> None:
        with patch.object(_POOL, "send", send):
            env.tick()

    def _verdict(self, env: _Env):
        row = env.query(lambda c: dir_probe_get(c, PID))
        return row["verdict"] if row else None

    def _pending(self, env: _Env) -> int:
        return env.query(lambda c: c.execute("SELECT COUNT(*) FROM life_events WHERE state = 'new'").fetchone()[0])

    def test_failures_keep_the_events_for_retry(self) -> None:
        for name, send in FAULTS.items():
            with self.subTest(name):
                env = self._env()
                env.ev(2, "fx", "X.mkv", pid=PID)
                env.ev(2, "fy", "Y.mkv")
                self._tick(env, send)
                self.assertEqual((self._verdict(env), self._pending(env), env.strm("a")), (None, 2, ["V.strm"]))

    def test_deleted_parent_is_outside_and_does_not_block_later_events(self) -> None:
        for channel in ("cookie", "open"):
            for body in ('{"state":false,"errno":20018,"error":"x"}', '{"state":false,"code":20018,"message":"x"}'):
                with self.subTest(channel=channel, body=body):
                    env = self._env(channel)
                    env.ev(2, "fx", "X.mkv", pid=PID)
                    env.ev(2, "fy", "Y.mkv")
                    self._tick(env, _reply(200, body))
                    self.assertEqual((self._verdict(env), self._pending(env), env.strm("a")), ("outside", 0, ["V.strm", "Y.strm"]))

    def test_move_into_unknown_dir_survives_one_404(self) -> None:
        env = self._env()
        env.ev(6, "f1", "V.mkv", pid=PID)
        self._tick(env, FAULTS["HTTP 404 空体"])
        self.assertEqual((env.strm("a"), self._pending(env)), (["V.strm"], 1))

        path = [{"cid": 0, "name": "root"}, {"cid": CIDS["a"], "name": "a"}, {"cid": PID, "name": "Sub"}]
        subtree = {
            "kind": "subtree", "root_cid": PID, "pulled_at": int(time.time()), "dirs": [],
            "files": [{"fid": "f1", "pid": PID, "name": "V.mkv", "size": 1024, "sha1": "A" * 40,
                       "pickcode": id_to_pickcode(12345, prefix="a"), "mtime": 1_700_000_000}],
        }
        with patch("hub115.sync.life.load_subtree_payload", return_value=subtree):
            self._tick(env, _reply(200, json.dumps({"state": True, "path": path, "data": []})))
        self.assertEqual((env.strm("a"), self._pending(env)), (["Sub/V.strm"], 0))


if __name__ == "__main__":
    unittest.main()
