# -*- coding: utf-8 -*-
"""本地 HTTP 假 OSS（sequential 分片语义）：只把连接改到 127.0.0.1，签名、重试与解析走真实代码。"""

from __future__ import annotations

import hashlib
import http.client
import re
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from api115 import OssMultipartClient, OssToken


def token(_force: bool = False) -> OssToken:
    return OssToken(access_key_id="ak", access_key_secret="sk", security_token="st")


class FakeOss:
    """faults[part_no] 只生效一次：drop/hang=收下后断开/不回响应；corrupt/vanish=断开前存错内容/不存。"""

    def __init__(self) -> None:
        self.parts: dict[str, dict[int, bytes]] = {}
        self.objects: list[bytes] = []
        self.aborted: list[str] = []
        self.puts: list[tuple[str, int, int]] = []
        self.lists = 0
        self.faults: dict[int, str] = {}
        self.list_error = 0
        self.commit = ""  # lost=合并后断开（只一次）；203/503=完成请求一律回该状态
        self.release = threading.Event()

    def start(self, case) -> "FakeOss":
        server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(self))
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        port = server.server_address[1]

        def get_conn(client, host, timeout):
            cur = getattr(client._local, "conn_pair", None)
            if cur is not None and cur[1].sock is not None:
                cur[1].sock.settimeout(timeout)
                return cur[1], True
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
            client._local.conn_pair = (host, conn)
            with client._conns_lock:
                client._all_conns.add(conn)
            return conn, False

        patch = mock.patch.object(OssMultipartClient, "_get_conn", get_conn)
        patch.start()
        for cleanup in (patch.stop, server.server_close, server.shutdown, self.release.set):
            case.addCleanup(cleanup)
        return self


def _handler(oss: FakeOss):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_a) -> None:
            pass

        def _query(self) -> dict[str, str]:
            return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query, keep_blank_values=True))

        def _reply(self, status: int, body: str = "", **headers: str) -> None:
            raw = body.encode()
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _error(self, status: int, code: str) -> None:
            self._reply(status, f"<Error><Code>{code}</Code><Message>{code}</Message></Error>")

        def _body(self) -> bytes:
            return self.rfile.read(int(self.headers.get("Content-Length") or 0))

        def do_PUT(self) -> None:
            q, data = self._query(), self._body()
            uid, pno = q["uploadId"], int(q["partNumber"])
            oss.puts.append((uid, pno, len(data)))
            stored = oss.parts.get(uid)
            if stored is None:
                return self._error(404, "NoSuchUpload")
            if pno in stored:
                return self._error(409, "PartAlreadyExist")
            if pno != len(stored) + 1:
                return self._error(400, "PartNotSequential")
            fault = oss.faults.pop(pno, "")
            if fault == "reject":
                time.sleep(0.5)  # 让读取线程先把队列填满
                return self._error(400, "InvalidArgument")
            if fault == "vanish":
                return self._error(409, "PartAlreadyExist")
            stored[pno] = bytes([data[0] ^ 1]) + data[1:] if fault == "corrupt" else data
            if fault:
                if fault == "hang":
                    oss.release.wait(30)
                self.close_connection = True
                return None
            self._reply(200, ETag=f'"{hashlib.md5(data).hexdigest().upper()}"')

        def do_GET(self) -> None:
            oss.lists += 1
            stored = oss.parts.get(self._query()["uploadId"])
            if oss.list_error:
                return self._error(oss.list_error, "InternalError" if oss.list_error >= 500 else "InvalidArgument")
            if stored is None:
                return self._error(404, "NoSuchUpload")
            rows = "".join(
                f"<Part><PartNumber>{n}</PartNumber><ETag>\"{hashlib.md5(d).hexdigest().upper()}\"</ETag>"
                f"<Size>{len(d)}</Size></Part>"
                for n, d in sorted(stored.items())
            )
            self._reply(200, f"<ListPartsResult>{rows}<IsTruncated>false</IsTruncated></ListPartsResult>")

        def do_POST(self) -> None:
            q, body = self._query(), self._body()
            if "uploads" in q:
                uid = f"u{len(oss.parts) + 1}"
                oss.parts[uid] = {}
                return self._reply(200, f"<R><UploadId>{uid}</UploadId></R>")
            if oss.commit == "503":
                return self._error(503, "ServiceUnavailable")
            if oss.commit == "203":
                return self._reply(203, "<Error><Code>CallbackFailed</Code></Error>")
            stored = oss.parts.pop(q["uploadId"], None)
            if stored is None:
                return self._error(404, "NoSuchUpload")
            numbers = [int(n) for n in re.findall(rb"<PartNumber>(\d+)</PartNumber>", body)]
            oss.objects.append(b"".join(stored[n] for n in numbers))
            if oss.commit == "lost":
                oss.commit, self.close_connection = "", True
                return None
            self._reply(200, '{"state": true, "data": {"file_id": "f1", "pick_code": "p1"}}')

        def do_DELETE(self) -> None:
            uid = self._query()["uploadId"]
            oss.aborted.append(uid)
            oss.parts.pop(uid, None)
            self._reply(204)

    return Handler
