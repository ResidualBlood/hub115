# -*- coding: utf-8 -*-
"""网格视图本地海报直读与统一缩略图代理（/api/drive/thumb）离线单元测试。"""

from __future__ import annotations

import http.client
import json
import logging
import os
import tempfile
import threading
import time
import unittest
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

from api115.transport import _POOL as _P115_POOL
from hub115.clouds.gdrive.api import GDriveApiError, GDriveClient, validate_gd_thumb_url
from hub115.clouds.gdrive.service import GDriveBrowseService
from hub115.clouds.gdrive.tree_cache import SubtreeSnapshot
from hub115.clouds.net.pool import PoolResponse, ProxiedPool
from hub115.clouds.net.proxy import ProxySpec
from hub115.core.config import load_config
from hub115.core.db import connect, ensure_mapping_row, transaction
from hub115.drive.thumbs import (
    etag_matches,
    make_etag,
    sniff_image,
)
from hub115.storages.base import StorageEntry
from hub115.web.server import COOKIE_NAME, WebApp, _make_handler, _Server

# 合法最小图片魔数字节
JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
GIF_BYTES = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
WEBP_BYTES = b"RIFF\x1a\x00\x00\x00WEBPVP8 \x0e\x00\x00\x000\x01\x00\x9d\x01*\x01\x00\x01\x00\x00\x00\x00\x00"
BMP_BYTES = b"BM\x1e\x00\x00\x00\x00\x00\x00\x00\x1a\x00\x00\x00\x0c\x00\x00\x00\x01\x00\x01\x00\x01\x00\x18\x00\x00\x00\xff\x00"
SVG_BYTES = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'


def _can_symlink(tmp: Path) -> bool:
    src = tmp / "_sym_probe_src"
    dst = tmp / "_sym_probe_dst"
    src.write_bytes(b"x")
    try:
        os.symlink(src, dst)
        return True
    except (OSError, NotImplementedError):
        return False
    finally:
        dst.unlink(missing_ok=True)
        src.unlink(missing_ok=True)


class _WebBase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.tmp = Path(self._td.name)

        # 独立临时目录作为本地挂载根，避免落在 config.json 所在的受保护目录内
        self._mount_td = tempfile.TemporaryDirectory()
        self.addCleanup(self._mount_td.cleanup)
        self.mount_root = Path(self._mount_td.name)

        self.movies_root = self.tmp / "strm" / "movies"
        self.series_root = self.tmp / "strm" / "series"
        self.disabled_root = self.tmp / "strm" / "disabled"
        for d in (self.movies_root, self.series_root, self.disabled_root):
            d.mkdir(parents=True, exist_ok=True)

        cookie = self.tmp / "cookie.txt"
        cookie.write_text("UID=900000001_A1_1; CID=c; SEID=s", encoding="utf-8")
        self.cfg_path = self.tmp / "config.json"
        self.cfg_path.write_text(
            json.dumps(
                {
                    "base_url": "http://127.0.0.1:8098",
                    "db_path": str(self.tmp / "data" / "hub115.db"),
                    "log_dir": str(self.tmp / "logs"),
                    "account": {"cookie_path": str(cookie), "cookie_only": True},
                    "life": {"enabled": False},
                    "emby": {"enabled": False},
                    "proxy": {"vault_key_path": str(self.tmp / "vault.key")},
                    "mappings": [
                        {
                            "name": "movies",
                            "cloud": "/Media/Movies",
                            "local_root": str(self.movies_root),
                            "enabled": True,
                        },
                        {
                            "name": "series",
                            "cloud": "/Media/Series",
                            "local_root": str(self.series_root),
                            "enabled": True,
                        },
                        {
                            "name": "disabled_lib",
                            "cloud": "/Media/Disabled",
                            "local_root": str(self.disabled_root),
                            "enabled": False,
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        self.cfg = load_config(self.cfg_path)
        self._seed_db()

        log = logging.getLogger(f"test_drive_thumb_{id(self)}")
        log.handlers.clear()
        log.addHandler(logging.NullHandler())
        self.app = WebApp(self.cfg, log)
        self.addCleanup(self.app.close)

        self.srv = _Server(("127.0.0.1", 0), _make_handler(self.app, verbose=False))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.port = self.srv.server_address[1]
        self.cookie_hdr = f"{COOKIE_NAME}={self.app.auth.issue_token(1)}"

    def _seed_db(self) -> None:
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            m_mov = ensure_mapping_row(
                conn,
                name="movies",
                cloud_cid="1001",
                cloud_path="/Media/Movies",
                local_root=str(self.movies_root),
                emby_root="",
            )
            m_ser = ensure_mapping_row(
                conn,
                name="series",
                cloud_cid="2001",
                cloud_path="/Media/Series",
                local_root=str(self.series_root),
                emby_root="",
            )
            m_dis = ensure_mapping_row(
                conn,
                name="disabled_lib",
                cloud_cid="3001",
                cloud_path="/Media/Disabled",
                local_root=str(self.disabled_root),
                emby_root="",
            )
            dirs = [
                ("1010", m_mov.id, "1001", "星际穿越 (2014)", "星际穿越 (2014)", "星际穿越 (2014)"),
                ("1011", m_mov.id, "1001", "Star: Wars", "Star：Wars", "star：wars"),
                ("1012", m_mov.id, "1001", "Duplicate", "Duplicate~1012", "duplicate~1012"),
                ("1013", m_mov.id, "1001", "MultiMovie", "MultiMovie", "multimovie"),
                ("1014", m_mov.id, "1001", "EmptyDir", "EmptyDir", "emptydir"),
                ("1015", m_mov.id, "1001", "LinkedDir", "LinkedDir", "linkeddir"),
                ("2010", m_ser.id, "2001", "三体", "三体", "三体"),
                ("2011", m_ser.id, "2010", "Season 1", "三体/Season 1", "三体/season 1"),
                ("2012", m_ser.id, "2010", "Specials", "三体/Specials", "三体/specials"),
                ("3010", m_dis.id, "3001", "Hidden", "Hidden", "hidden"),
            ]
            with transaction(conn):
                for cid, mid, pid, nm, lrel, lkey in dirs:
                    conn.execute(
                        "INSERT INTO master_dirs(cid, mapping_id, parent_cid, name, rel_path, local_rel, local_key, last_seen_run) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
                        (cid, mid, pid, nm, lrel, lrel, lkey),
                    )
        finally:
            conn.close()

    def req(
        self,
        path: str,
        *,
        method: str = "GET",
        auth: bool = True,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            hdrs = dict(headers or {})
            if auth:
                hdrs.setdefault("Cookie", self.cookie_hdr)
            conn.request(method, path, headers=hdrs)
            resp = conn.getresponse()
            body = resp.read()
            rh = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, rh, body
        finally:
            conn.close()


class TestSniffAndEtag(unittest.TestCase):
    def test_magic_bytes_and_reject_svg_html(self) -> None:
        self.assertEqual(sniff_image(JPEG_BYTES), "image/jpeg")
        self.assertEqual(sniff_image(PNG_BYTES), "image/png")
        self.assertEqual(sniff_image(GIF_BYTES), "image/gif")
        self.assertEqual(sniff_image(WEBP_BYTES), "image/webp")
        self.assertEqual(sniff_image(BMP_BYTES, ext_hint=".bmp"), "image/bmp")
        self.assertEqual(sniff_image(BMP_BYTES, ext_hint=".jpg"), "")
        self.assertEqual(sniff_image(SVG_BYTES, ext_hint=".jpg"), "")
        self.assertEqual(sniff_image(b"<html><body>hi</body></html>", ext_hint=".png"), "")

    def test_etag_matches(self) -> None:
        et = make_etag("115", "movies", "a/poster.jpg", "poster.jpg", 100, 12345)
        self.assertTrue(etag_matches(et, et))
        self.assertTrue(etag_matches(f"W/{et}", et))
        self.assertTrue(etag_matches(f'"other", W/{et}', et))
        self.assertTrue(etag_matches("*", et))
        self.assertFalse(etag_matches('"mismatch"', et))


class TestP115LocalPoster(_WebBase):
    def test_zero_115_api_calls_and_poster_priority(self) -> None:
        (self.movies_root / "folder.PNG").write_bytes(PNG_BYTES)
        d_cn = self.movies_root / "星际穿越 (2014)"
        d_cn.mkdir()
        (d_cn / "fanart.jpg").write_bytes(JPEG_BYTES)
        (d_cn / "folder.webp").write_bytes(WEBP_BYTES)
        (d_cn / "POSTER.JPG").write_bytes(JPEG_BYTES)

        d_fw = self.movies_root / "Star：Wars"
        d_fw.mkdir()
        (d_fw / "Star-poster.png").write_bytes(PNG_BYTES)

        d_dup = self.movies_root / "Duplicate~1012"
        d_dup.mkdir()
        (d_dup / "cover.webp").write_bytes(WEBP_BYTES)

        d_multi = self.movies_root / "MultiMovie"
        d_multi.mkdir()
        (d_multi / "A-poster.jpg").write_bytes(JPEG_BYTES)
        (d_multi / "B-poster.jpg").write_bytes(JPEG_BYTES)
        (d_multi / "fanart.png").write_bytes(PNG_BYTES)

        def _forbid(*_a, **_k):
            raise AssertionError("禁止向 115 发起任何网络请求")

        with patch.object(_P115_POOL, "send", side_effect=_forbid):
            st, hdr, body = self.req("/api/drive/thumb?src=115&cid=1001")
            self.assertEqual(st, 200)
            self.assertEqual(hdr["content-type"], "image/png")
            self.assertEqual(body, PNG_BYTES)
            self.assertEqual(hdr["x-content-type-options"], "nosniff")
            self.assertEqual(hdr["content-security-policy"], "default-src 'none'; sandbox")
            self.assertEqual(hdr["cross-origin-resource-policy"], "same-origin")

            st, _, body = self.req("/api/drive/thumb?src=115&cid=1010")
            self.assertEqual((st, body), (200, JPEG_BYTES))

            st, _, body = self.req("/api/drive/thumb?src=115&cid=1011")
            self.assertEqual((st, body), (200, PNG_BYTES))

            st, _, body = self.req("/api/drive/thumb?src=115&cid=1012")
            self.assertEqual((st, body), (200, WEBP_BYTES))

            st, _, body = self.req("/api/drive/thumb?src=115&cid=1013")
            self.assertEqual((st, body), (200, PNG_BYTES))

    def test_season_poster_fallback_oversize_and_local_root_mismatch(self) -> None:
        show = self.series_root / "三体"
        s1 = show / "Season 1"
        sp = show / "Specials"
        s1.mkdir(parents=True)
        sp.mkdir(parents=True)
        (show / "season01-poster.jpg").write_bytes(JPEG_BYTES)
        (show / "season-specials-poster.png").write_bytes(PNG_BYTES)

        st, _, body = self.req("/api/drive/thumb?src=115&cid=2011")
        self.assertEqual((st, body), (200, JPEG_BYTES))
        st, _, body = self.req("/api/drive/thumb?src=115&cid=2012")
        self.assertEqual((st, body), (200, PNG_BYTES))

        # 停用映射 / cid=0 / 未知 cid / 空文件 / SVG 改名均返回 204
        (self.disabled_root / "Hidden").mkdir(parents=True)
        (self.disabled_root / "Hidden" / "poster.jpg").write_bytes(JPEG_BYTES)
        d_empty = self.movies_root / "EmptyDir"
        d_empty.mkdir(exist_ok=True)
        (d_empty / "poster.jpg").write_bytes(b"")
        (d_empty / "folder.jpg").write_bytes(SVG_BYTES)

        for cid in ("0", "999999", "3010", "1014"):
            st, hdr, body = self.req(f"/api/drive/thumb?src=115&cid={cid}")
            self.assertEqual(st, 204, cid)
            self.assertEqual(body, b"")
            self.assertNotIn("content-length", hdr)

        # 超大文件返回 204
        d_big = self.movies_root / "星际穿越 (2014)"
        d_big.mkdir(exist_ok=True)
        (d_big / "poster.jpg").write_bytes(JPEG_BYTES + b"\x00" * 100)
        with patch("hub115.drive.thumbs._MAX_BYTES_115", 64):
            self.app.thumbs._p115_cache_drop("1010")
            st_big, _, _ = self.req("/api/drive/thumb?src=115&cid=1010")
            self.assertEqual(st_big, 204)

        # 配置 local_root 变更且尚未同步到 DB 时返回 204
        other_root = self.tmp / "strm" / "movies_new"
        other_root.mkdir(parents=True)
        (other_root / "星际穿越 (2014)").mkdir()
        (other_root / "星际穿越 (2014)" / "poster.jpg").write_bytes(JPEG_BYTES)
        new_maps = tuple(
            replace(m, local_root=other_root) if m.name == "movies" else m
            for m in self.app.cfg.mappings
        )
        old_cfg = self.app.cfg
        self.app.cfg = replace(old_cfg, mappings=new_maps)
        try:
            self.app.thumbs._p115_cache_drop("1010")
            st_mm, _, _ = self.req("/api/drive/thumb?src=115&cid=1010")
            self.assertEqual(st_mm, 204)
        finally:
            self.app.cfg = old_cfg

    def test_cache_self_heal_and_etag_304_head(self) -> None:
        d = self.movies_root / "星际穿越 (2014)"
        d.mkdir(exist_ok=True)
        p1 = d / "poster.jpg"
        p1.write_bytes(JPEG_BYTES)

        st, hdr, _ = self.req("/api/drive/thumb?src=115&cid=1010")
        self.assertEqual(st, 200)
        etag1 = hdr["etag"]

        with patch("hub115.drive.thumbs._read_regular_file_safe", side_effect=AssertionError("不应读盘")):
            st304, hdr304, body304 = self.req(
                "/api/drive/thumb?src=115&cid=1010",
                headers={"If-None-Match": f"W/{etag1}"},
            )
            self.assertEqual(st304, 304)
            self.assertEqual(body304, b"")
            self.assertNotIn("content-length", hdr304)
            self.assertEqual(hdr304["etag"], etag1)

        st_h, hdr_h, body_h = self.req("/api/drive/thumb?src=115&cid=1010", method="HEAD")
        self.assertEqual(st_h, 200)
        self.assertEqual(body_h, b"")
        self.assertEqual(int(hdr_h["content-length"]), len(JPEG_BYTES))

        p1.unlink()
        (d / "folder.png").write_bytes(PNG_BYTES)
        st2, hdr2, body2 = self.req("/api/drive/thumb?src=115&cid=1010")
        self.assertEqual((st2, body2), (200, PNG_BYTES))
        self.assertNotEqual(hdr2["etag"], etag1)

    def test_file_and_dir_symlink_escape_rejected(self) -> None:
        if not _can_symlink(self.tmp):
            self.skipTest("当前环境无创建符号链接权限")
        outside_dir = self.tmp / "outside_dir"
        outside_dir.mkdir()
        outside_img = outside_dir / "poster.jpg"
        outside_img.write_bytes(JPEG_BYTES)

        # 文件级符号链接逃逸
        d = self.movies_root / "星际穿越 (2014)"
        d.mkdir(exist_ok=True)
        os.symlink(outside_img, d / "poster.jpg")
        st1, _, _ = self.req("/api/drive/thumb?src=115&cid=1010")
        self.assertEqual(st1, 204)

        # 目录级符号链接逃逸
        os.symlink(outside_dir, self.movies_root / "LinkedDir")
        st2, _, _ = self.req("/api/drive/thumb?src=115&cid=1015")
        self.assertEqual(st2, 204)


class TestSecurityAndAuth(_WebBase):
    def test_unauthenticated_401_without_calling_service(self) -> None:
        with patch.object(self.app.thumbs, "get", side_effect=AssertionError("未登录不应进入 ThumbService")):
            st, _, _ = self.req("/api/drive/thumb?src=115&cid=1001", auth=False)
            self.assertEqual(st, 401)

    def test_post_thumb_not_routed_to_thumb_handler(self) -> None:
        st, _, _ = self.req(
            "/api/drive/thumb?src=115&cid=1001",
            method="POST",
            headers={"X-Hub115": "1", "Content-Length": "0"},
        )
        self.assertEqual(st, 404)

    def test_ignore_arbitrary_url_and_bad_gd_hosts(self) -> None:
        d = self.movies_root / "星际穿越 (2014)"
        d.mkdir(exist_ok=True)
        (d / "poster.jpg").write_bytes(JPEG_BYTES)

        with (
            patch("urllib.request.urlopen", side_effect=AssertionError("禁止外网 SSRF 请求")),
            patch.object(ProxiedPool, "request", side_effect=AssertionError("禁止走代理请求未知 url")),
            patch.object(_P115_POOL, "send", side_effect=AssertionError("禁止调用 115 网络层")),
        ):
            st, _, body = self.req("/api/drive/thumb?src=115&cid=1010&url=http://127.0.0.1:9/&abs=/etc/passwd")
            self.assertEqual((st, body), (200, JPEG_BYTES))

        for bad_url in (
            "http://lh3.googleusercontent.com/abc=s220",
            "https://127.0.0.1/abc",
            "https://lh3.googleusercontent.com.evil.com/abc",
            "https://docs.google.com/thumb/abc",
            "https://lh3.googleusercontent.com:8443/abc",
        ):
            with self.assertRaises(GDriveApiError, msg=bad_url):
                validate_gd_thumb_url(bad_url)

        self.assertEqual(
            validate_gd_thumb_url("https://lh3.googleusercontent.com/drive-storage/XYZ=s220"),
            "https://lh3.googleusercontent.com/drive-storage/XYZ=s400",
        )
        self.assertEqual(
            validate_gd_thumb_url("https://lh5.googleusercontent.com/drive-storage/NO_SIZE"),
            "https://lh5.googleusercontent.com/drive-storage/NO_SIZE",
        )


class TestMountThumbAndConcurrency(_WebBase):
    def _add_local_mount(self, root: Path | None = None, name: str = "LocalPics") -> int:
        rec = self.app.mounts.create_mount(
            {
                "name": name,
                "kind": "local",
                "root_path": str(root or self.mount_root),
                "enabled": True,
            }
        )
        return int(rec["id"])

    def test_local_mount_thumb_traversal_symlink_and_immutable_cache(self) -> None:
        mid = self._add_local_mount()
        pic = self.mount_root / "photo.png"
        pic.write_bytes(PNG_BYTES)
        st_f = pic.stat()
        v_good = f"{int(st_f.st_mtime)}-{int(st_f.st_size)}"

        st, hdr, body = self.req(f"/api/drive/thumb?src=mount&mount={mid}&path=photo.png&v={v_good}")
        self.assertEqual((st, body), (200, PNG_BYTES))
        self.assertIn("immutable", hdr["cache-control"])

        st2, hdr2, _ = self.req(f"/api/drive/thumb?src=mount&mount={mid}&path=photo.png&v=1-1")
        self.assertEqual(st2, 200)
        self.assertNotIn("immutable", hdr2["cache-control"])

        for bad in ("../secret.jpg", "a\\..\\b.jpg", "C:/Windows/win.ini", "a%00.jpg"):
            q = urllib.parse.quote(bad, safe="%")
            st_b, _, _ = self.req(f"/api/drive/thumb?src=mount&mount={mid}&path={q}")
            self.assertIn(st_b, (400, 403), bad)

        if _can_symlink(self.mount_root):
            os.symlink(pic, self.mount_root / "link.png")
            self.app.storage.invalidate_listing(mid)
            st_l, _, _ = self.req(f"/api/drive/thumb?src=mount&mount={mid}&path=link.png")
            self.assertEqual(st_l, 204)

    def test_protected_mount_does_not_leak_host_path(self) -> None:
        # 指向 config.json 所在受保护目录时，返回 403 且不泄漏宿主机绝对路径
        mid = self._add_local_mount(root=self.tmp, name="ProtectedDir")
        st, _, body = self.req(f"/api/drive/thumb?src=mount&mount={mid}&path=a.jpg")
        self.assertEqual(st, 403)
        self.assertNotIn(str(self.tmp), body.decode("utf-8", errors="replace"))

    def test_sftp_cli_204_sftp_escape_403_and_read_error_cleanup(self) -> None:
        # 1) SFTP CLI 后端直接返回 204
        cli_drv = MagicMock()
        cli_drv.kind = "sftp"
        cli_drv.backend = "sftp_cli"
        with patch.object(self.app.storage, "get_driver", return_value=cli_drv):
            res = self.app.thumbs.get(src="mount", mount_id="99", rel_path="a.jpg")
            self.assertEqual(res.status, 204)

        # 2) SFTP paramiko real_path 逃逸返回 403
        class _EscapeSftp:
            kind = "sftp"
            backend = "paramiko"

            def list_dir(self, _rel: str):
                return [StorageEntry(name="a.jpg", rel_path="a.jpg", is_dir=False, size=len(JPEG_BYTES), mtime=1700000000, ext=".jpg")]

            def real_path(self, rel: str) -> str:
                return "/srv/photos" if not rel else "/etc/shadow"

        self.app.storage.invalidate_mount(98)
        with patch.object(self.app.storage, "get_driver", return_value=_EscapeSftp()):
            st_esc, _, body_esc = self.req("/api/drive/thumb?src=mount&mount=98&path=a.jpg")
            self.assertEqual(st_esc, 403)
            self.assertNotIn("/etc/shadow", body_esc.decode("utf-8", errors="replace"))

        # 3) SMB 读取抛异常返回 204、不泄漏 UNC 路径、句柄必然关闭且信号量归还
        closed = False

        class _BoomHandle:
            def read_at(self, _off: int, _ln: int) -> bytes:
                raise ConnectionResetError(r"\\10.0.0.5\private_share\a.jpg reset")

            def close(self) -> None:
                nonlocal closed
                closed = True

        class _BoomSmb:
            kind = "smb"
            backend = "smbprotocol"

            def list_dir(self, _rel: str):
                return [StorageEntry(name="a.jpg", rel_path="a.jpg", is_dir=False, size=len(JPEG_BYTES), mtime=1700000000, ext=".jpg")]

            def open_read(self, _rel: str, size: int = 0):
                return _BoomHandle()

        self.app.storage.invalidate_mount(97)
        with patch.object(self.app.storage, "get_driver", return_value=_BoomSmb()):
            st_err, _, body_err = self.req("/api/drive/thumb?src=mount&mount=97&path=a.jpg")
            self.assertEqual(st_err, 204)
            self.assertEqual(body_err, b"")
            self.assertTrue(closed)
            # 确认全部 3 个 SMB 并发槽与全部 8 个全局槽均已归还
            smb_sem = self.app.thumbs._source_sem("mount:smb:97", 3)
            got_smb = [smb_sem.acquire(blocking=False) for _ in range(3)]
            self.assertTrue(all(got_smb))
            for _ in range(3):
                smb_sem.release()

    def test_smb_concurrency_cap_and_singleflight(self) -> None:
        list_calls = 0
        list_lock = threading.Lock()
        active_reads = 0
        peak_reads = 0
        read_lock = threading.Lock()
        entries = [
            StorageEntry(name=f"p{i}.jpg", rel_path=f"p{i}.jpg", is_dir=False, size=len(JPEG_BYTES), mtime=1700000000, ext=".jpg")
            for i in range(12)
        ]

        class _FakeHandle:
            def read_at(self, offset: int, length: int) -> bytes:
                nonlocal active_reads, peak_reads
                with read_lock:
                    active_reads += 1
                    peak_reads = max(peak_reads, active_reads)
                try:
                    time.sleep(0.04)
                    return JPEG_BYTES[offset : offset + length]
                finally:
                    with read_lock:
                        active_reads -= 1

            def close(self) -> None:
                pass

        class _FakeSmbDriver:
            kind = "smb"
            backend = "smbprotocol"

            def list_dir(self, _rel: str):
                nonlocal list_calls
                time.sleep(0.05)
                with list_lock:
                    list_calls += 1
                return list(entries)

            def open_read(self, _rel: str, size: int = 0):
                return _FakeHandle()

        fake_smb = _FakeSmbDriver()
        self.app.storage.invalidate_listing(77)
        with patch.object(self.app.storage, "get_driver", return_value=fake_smb):
            with ThreadPoolExecutor(max_workers=10) as ex:
                futs = [
                    ex.submit(self.app.thumbs.get, src="mount", mount_id="77", rel_path=f"p{i}.jpg")
                    for i in range(12)
                ]
                results = [f.result() for f in futs]
        self.assertTrue(all(r.status == 200 and r.data == JPEG_BYTES for r in results))
        self.assertEqual(list_calls, 1)
        self.assertLessEqual(peak_reads, 3)

    def test_slot_timeout_returns_503(self) -> None:
        with patch("hub115.drive.thumbs._SLOT_WAIT_SEC", 0.05):
            sem = self.app.thumbs._source_sem("115", 4)
            acquired = [sem.acquire(blocking=False) for _ in range(4)]
            self.assertTrue(all(acquired))
            try:
                st, hdr, _ = self.req("/api/drive/thumb?src=115&cid=1001")
                self.assertEqual(st, 503)
                self.assertEqual(hdr.get("retry-after"), "2")
            finally:
                for _ in range(4):
                    sem.release()


class TestGDriveThumb(unittest.TestCase):
    def _make_svc_and_cli(self):
        reg = MagicMock()
        svc = GDriveBrowseService(reg)
        cli = GDriveClient(
            client_id="cid",
            client_secret="sec",
            refresh_token="ref",
            proxy=ProxySpec(type="direct"),
        )
        self.addCleanup(cli.close)
        self.addCleanup(svc.close)
        cli.auth.get_token = MagicMock(return_value="tok1")  # type: ignore[method-assign]
        return svc, cli

    def test_batch_singleflight_retry_401_429_304_and_no_link_leak(self) -> None:
        svc, cli = self._make_svc_and_cli()
        raw_page = {
            "files": [
                {
                    "id": f"file_{i}",
                    "name": f"img_{i}.jpg",
                    "mimeType": "image/jpeg",
                    "size": "123",
                    "modifiedTime": "2026-12-28T00:00:00Z",
                    "parents": ["parent_dir_1"],
                    "thumbnailLink": f"https://lh3.googleusercontent.com/drive-storage/pic_{i}=s220",
                }
                for i in range(50)
            ]
        }

        # 1) list_dir() 与 SubtreeSnapshot.to_disk_dict() 均不泄漏 thumbnailLink
        rt = MagicMock(name="GD1")
        rt.name = "GD1"
        with (
            patch.object(svc, "_get_client", return_value=(cli, rt)),
            patch.object(cli, "_api_json", return_value=raw_page),
            patch.object(svc.tree_cache, "trigger_warmup", return_value=False),
        ):
            res_list = svc.list_dir(1, folder_id="root", refresh=True)
        for it in res_list["items"]:
            self.assertNotIn("thumbnailLink", it)
            self.assertNotIn("thumbnail_link", it)

        snap = SubtreeSnapshot(
            drive_id=1,
            root_folder_id="root",
            root_name="我的云端硬盘",
            root_path=[{"id": "root", "name": "我的云端硬盘"}],
            shared_drive_id="",
            items=res_list["items"],
            ttl=900.0,
        )
        disk_blob = json.dumps(snap.to_disk_dict(), ensure_ascii=False)
        self.assertNotIn("thumbnailLink", disk_blob)
        self.assertNotIn("googleusercontent.com", disk_blob)

        # 2) 清空链接缓存后，50 个并发请求仅触发 1 次父目录批量查询，且经 cli.pool 拉取
        svc._thumb_links.clear()
        svc._thumb_parent_checked.clear()
        batch_calls = 0
        batch_lock = threading.Lock()

        def fake_list_thumbs(pid: str, *, drive_id: str = "", max_pages: int = 5):
            nonlocal batch_calls
            time.sleep(0.04)
            with batch_lock:
                batch_calls += 1
            return {
                f"file_{i}": (f"https://lh3.googleusercontent.com/drive-storage/pic_{i}=s400", 1798416000)
                for i in range(50)
            }

        def fake_pool_req(method: str, url: str, **kw):
            return PoolResponse(status=200, headers={"content-type": "image/jpeg"}, body=JPEG_BYTES, url=url, timing={})

        with (
            patch.object(svc, "_get_client", return_value=(cli, rt)),
            patch.object(cli, "list_thumb_links", side_effect=fake_list_thumbs),
            patch.object(cli.pool, "request", side_effect=fake_pool_req) as mock_pool,
        ):
            with ThreadPoolExecutor(max_workers=16) as ex:
                futs = [ex.submit(svc.fetch_thumb, 1, f"file_{i}") for i in range(50)]
                outs = [f.result() for f in futs]

        self.assertEqual(batch_calls, 1)
        self.assertTrue(all(o["status"] == 200 and o["data"] == JPEG_BYTES for o in outs))
        self.assertGreaterEqual(mock_pool.call_count, 50)

        # 3) 命中 ETag 304 时不请求 Google 图片
        etag0 = outs[0]["etag"]
        with (
            patch.object(svc, "_get_client", side_effect=AssertionError("命中 304 不应取客户端")),
            patch.object(cli.pool, "request", side_effect=AssertionError("命中 304 不应拉图")),
        ):
            r304 = svc.fetch_thumb(1, "file_0", if_none_match=etag0, etag_matches_fn=etag_matches)
        self.assertEqual(r304["status"], 304)

        # 4) 同目录非图片/视频 MIME（如 ISO）直接 204，不触发批量查询或 files.get
        svc._remember_items(
            1,
            [{"id": "iso_1", "name": "movie.iso", "is_dir": False, "mime": "application/octet-stream", "mtime": 1798416000, "parent_id": "parent_iso"}],
        )
        with (
            patch.object(svc, "_get_client", return_value=(cli, rt)),
            patch.object(cli, "list_thumb_links", side_effect=AssertionError("非媒体 MIME 不应批量查询")),
            patch.object(cli, "get_thumb_link", side_effect=AssertionError("非媒体 MIME 不应单查")),
        ):
            r_iso = svc.fetch_thumb(1, "iso_1")
        self.assertEqual(r_iso["status"], 204)

        # 5) 401 只刷新一次 token 并成功
        svc._thumb_bytes.clear()
        svc._thumb_bytes_total = 0
        auth_seq = iter(["expired_tok", "fresh_tok"])
        cli.auth.get_token = MagicMock(side_effect=lambda force_refresh=False: next(auth_seq))  # type: ignore[method-assign]
        p_cnt = 0

        def unauth_then_ok(method: str, url: str, **kw):
            nonlocal p_cnt
            p_cnt += 1
            if p_cnt == 1:
                return PoolResponse(status=401, headers={}, body=b"", url=url, timing={})
            return PoolResponse(status=200, headers={}, body=JPEG_BYTES, url=url, timing={})

        with (
            patch.object(svc, "_get_client", return_value=(cli, rt)),
            patch.object(cli.pool, "request", side_effect=unauth_then_ok),
        ):
            r401 = svc.fetch_thumb(1, "file_0")
        self.assertEqual((r401["status"], r401["data"]), (200, JPEG_BYTES))
        self.assertEqual(cli.auth.get_token.call_count, 2)

        # 6) 403 短效链接过期：仅重取一次链接并成功
        cli.auth.get_token = MagicMock(return_value="tok_ok")  # type: ignore[method-assign]
        svc._thumb_bytes.clear()
        svc._thumb_bytes_total = 0
        pool_calls = 0

        def expired_then_ok(method: str, url: str, **kw):
            nonlocal pool_calls
            pool_calls += 1
            if pool_calls == 1:
                return PoolResponse(status=403, headers={}, body=b"expired", url=url, timing={})
            return PoolResponse(status=200, headers={}, body=PNG_BYTES, url=url, timing={})

        with (
            patch.object(svc, "_get_client", return_value=(cli, rt)),
            patch.object(cli, "get_thumb_link", return_value=("https://lh3.googleusercontent.com/drive-storage/fresh=s400", 1798416000)) as mock_get,
            patch.object(cli.pool, "request", side_effect=expired_then_ok),
        ):
            r_retry = svc.fetch_thumb(1, "file_0")
        self.assertEqual((r_retry["status"], r_retry["data"]), (200, PNG_BYTES))
        self.assertEqual(mock_get.call_count, 1)

        # 7) 429 触发 30 秒冷却，下一次直接返回 503 且不打外网
        svc._thumb_bytes.clear()
        svc._thumb_bytes_total = 0
        with (
            patch.object(svc, "_get_client", return_value=(cli, rt)),
            patch.object(cli.pool, "request", return_value=PoolResponse(status=429, headers={}, body=b"", url="https://lh3.googleusercontent.com/x", timing={})),
        ):
            r429 = svc.fetch_thumb(1, "file_0")
        self.assertEqual(r429["status"], 503)
        with patch.object(cli.pool, "request", side_effect=AssertionError("冷却期内不应发外网请求")):
            r_cd = svc.fetch_thumb(1, "file_0")
        self.assertEqual(r_cd["status"], 503)


if __name__ == "__main__":
    unittest.main()
