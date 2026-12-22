# -*- coding: utf-8 -*-
"""安全回归测试：备份到本机与挂载目标的路径穿越防护（防 '..'、绝对路径、盘符、符号链接逃逸）。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

import hub115.backup.transfer_engine as te
from hub115.backup.transfer_engine import (
    _assert_within_local_root,
    _validate_safe_filename,
    _validate_safe_rel_dir,
)
from hub115.core.config import AccountCfg, EmbyCfg, FilterCfg, HubConfig, SafetyCfg, SubtitleCfg
from hub115.core.db import connect
from hub115.rapid.dao import rapid_job_create
from hub115.storages.base import StorageError, normalize_rel_path, validate_entry_name


def _make_cfg(tmp: Path) -> HubConfig:
    return HubConfig(
        config_path=tmp / "config.json",
        base_url="http://127.0.0.1:8098",
        db_path=tmp / "hub.db",
        log_dir=tmp / "logs",
        account=AccountCfg(cookie_path=str(tmp / "cookie")),
        filters=FilterCfg(video_exts=frozenset({".mkv"})),
        subtitles=SubtitleCfg(),
        safety=SafetyCfg(),
        mappings=(),
        emby=EmbyCfg(enabled=False),
    )


class _FakeGdClient:
    """模拟含恶意 '..' 目录名与非法文件名的 Google Drive 源端。"""

    def __init__(self, tree: dict[str, list[dict]], contents: dict[str, bytes]):
        self._tree = tree
        self._contents = contents

    def list_folder(self, fid: str, **_):
        return {"items": list(self._tree.get(fid, [])), "next_page_token": ""}

    def close(self) -> None:
        return None


class TestBackupPathTraversalSecurity(unittest.TestCase):
    def test_segment_and_filename_validators_block_all_traversal_forms(self):
        for bad_dir in ("..", "a/..", "../evil", "a/../b", ".", "a/.", "a/ .. /b", "a\\b", "a\x00b", "C:evil", "sub/D:x"):
            with self.assertRaises(ValueError, msg=f"rel_dir={bad_dir!r} should be blocked"):
                _validate_safe_rel_dir(bad_dir)

        for bad_name in ("", ".", "..", " .. ", "../pwn.txt", "a/b.mkv", "a\\b.mkv", "/etc/passwd", "x\x00y", "C:evil.txt"):
            with self.assertRaises(ValueError, msg=f"name={bad_name!r} should be blocked"):
                _validate_safe_filename(bad_name)
            with self.assertRaises(StorageError, msg=f"storage name={bad_name!r} should be blocked"):
                validate_entry_name(bad_name)

        for bad_rel in ("..", "a/../b", "a\\..\\b", "a\x00b", "C:evil"):
            with self.assertRaises(StorageError):
                normalize_rel_path(bad_rel)

        self.assertEqual(_validate_safe_rel_dir("Movies/2026/Sub"), "Movies/2026/Sub")
        self.assertEqual(_validate_safe_filename("Movie (2026).mkv"), "Movie (2026).mkv")

    def test_gdrive_dotdot_folder_cannot_write_outside_local_dst(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            dst = base / "dst_box"
            dst.mkdir()
            sentinel = base / "pwned.txt"

            # Google Drive 根下既有正常文件 ok.mkv，也有名为 ".." 的恶意目录及嵌套 "../escape"
            gd_tree = {
                "root_gd": [
                    {"id": "f_ok", "name": "ok.mkv", "is_dir": False, "size": 5, "sha1": "", "mtime": 0},
                    {"id": "d_dotdot", "name": "..", "is_dir": True},
                    {"id": "f_slash", "name": "../pwned.txt", "is_dir": False, "size": 4, "sha1": "", "mtime": 0},
                ],
                "d_dotdot": [
                    {"id": "f_esc", "name": "pwned.txt", "is_dir": False, "size": 4, "sha1": "", "mtime": 0},
                    {"id": "d_sub", "name": "outside_dir", "is_dir": True},
                ],
                "d_sub": [
                    {"id": "f_esc2", "name": "leak.mkv", "is_dir": False, "size": 4, "sha1": "", "mtime": 0},
                ],
            }
            contents = {
                "f_ok": b"hello",
                "f_esc": b"EVIL",
                "f_esc2": b"EVIL",
                "f_slash": b"EVIL",
            }
            fake_gd = _FakeGdClient(gd_tree, contents)
            cfg = _make_cfg(base)
            conn = connect(cfg.db_path)
            try:
                job_id = rapid_job_create(
                    conn,
                    drive_id=None,
                    drive_name="GD",
                    src_items=[],
                    dst_cid="0",
                    dst_path=str(dst),
                    options={
                        "src_endpoint": {"kind": "gdrive", "drive_id": 1, "id": "root_gd", "path": "/GD"},
                        "dst_endpoint": {"kind": "local", "path": str(dst)},
                        "sync_mode": "copy",
                        "dir_mode": "contents",
                        "conflict": "replace",
                    },
                )
            finally:
                conn.close()

            def _fake_open_src(self_eng, src_id, size):
                blob = contents[src_id]
                def _read(off, want, buf):
                    chunk = blob[off : off + want]
                    buf[: len(chunk)] = chunk
                    return len(chunk)
                return _read, (lambda: None)

            fake_reg = NS(
                get_drive_runtime=lambda did: NS(
                    client_id="cid", client_secret="sec", refresh_token="rt", proxy=None, rate=5.0
                ),
                update_refresh_token=lambda *a, **k: None,
                update_status=lambda *a, **k: None,
            )
            with mock.patch.object(te, "CloudRegistry", lambda *a, **k: fake_reg), \
                 mock.patch.object(te, "GDriveClient", lambda *a, **k: fake_gd), \
                 mock.patch.object(te.UniversalTransferEngine, "_open_src_reader", _fake_open_src):
                te.UniversalTransferEngine(cfg, job_id).run()

            # 1) 目标根目录外部绝无任何文件或目录被创建
            self.assertFalse(sentinel.exists())
            self.assertFalse((base / "outside_dir").exists())
            # 2) 正常文件成功落盘目标目录内
            self.assertEqual((dst / "ok.mkv").read_bytes(), b"hello")
            # 3) 所有恶意穿越条目全部被拦截并记为 failed
            conn2 = connect(cfg.db_path, readonly=True)
            try:
                rows = {r["gd_id"]: (r["state"], r["reason"]) for r in conn2.execute("SELECT gd_id, state, reason FROM rapid_job_items WHERE job_id=?", (job_id,))}
            finally:
                conn2.close()
            self.assertEqual(rows["f_ok"][0], "ok")
            for bad_id in ("f_esc", "f_esc2", "f_slash"):
                self.assertEqual(rows[bad_id][0], "failed")
                self.assertIn("安全拦截", rows[bad_id][1])

    def test_keep_root_with_dotdot_root_folder_blocked(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            dst = base / "dst_box"
            dst.mkdir()
            cfg = _make_cfg(base)
            eng = te.UniversalTransferEngine(cfg, 1)
            eng._dst_ep = {"kind": "local", "path": str(dst)}
            eng._dst_local_root_abs = str(dst)
            eng._dst_local_root_real = os.path.realpath(str(dst))
            eng._dst_dir_cache = {"": str(dst)}

            with self.assertRaises(ValueError):
                eng._ensure_dest_dir("..")
            with self.assertRaises(ValueError):
                eng._ensure_dest_dir("../outside")
            with self.assertRaises(ValueError):
                eng._transfer_to_local(1, "s", "", "../escape.txt", str(dst), 4, "", 0, None)
            self.assertFalse((base / "escape.txt").exists())

    def test_local_root_symlink_escape_blocked(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            dst = base / "dst_box"
            outside = base / "outside"
            dst.mkdir()
            outside.mkdir()
            link_dir = dst / "sym_out"
            try:
                os.symlink(outside, link_dir)
            except OSError:
                self.skipTest("当前平台无创建符号链接权限")

            cfg = _make_cfg(base)
            eng = te.UniversalTransferEngine(cfg, 1)
            eng._dst_ep = {"kind": "local", "path": str(dst)}
            eng._dst_local_root_abs = str(dst)
            eng._dst_local_root_real = os.path.realpath(str(dst))
            eng._dst_dir_cache = {"": str(dst)}

            with self.assertRaises(ValueError):
                eng._ensure_dest_dir("sym_out")
            with self.assertRaises(ValueError):
                _assert_within_local_root(str(dst), str(link_dir / "pwn.txt"), allow_root=False)


if __name__ == "__main__":
    unittest.main()
