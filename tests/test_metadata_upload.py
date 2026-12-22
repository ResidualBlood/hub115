# -*- coding: utf-8 -*-
"""Upload of locally generated .nfo / images to 115. Only the 115 and OSS clients are stubbed; sync, state and scan are real."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import sqlite3
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from api115.client import P115ApiClient

from hub115 import cli
from hub115.core.config import ConfigError
from hub115.core.db import connect
from hub115.sync import meta_upload
from hub115.sync.meta_upload import run_meta_upload, state_path
from hub115.web.config_store import ConfigStore
from tests.test_metadata_sync import FakeCloud, _Base

S1 = "Show/Season 1"


class UploadCloud(FakeCloud):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple] = []  # 每个 115 请求
        self.puts: list[str] = []  # OSS 实际发送的分片
        self.pending: dict[str, tuple[str, str]] = {}
        self.data: dict[str, bytes] = {}
        self.next_fid = 9000
        self.rapid_hit = False
        self.count_delta = 0
        self.on_list = self.on_init = self.on_part = self.on_complete = None

    def register(self, pid: str, name: str, data: bytes) -> str:
        self.next_fid += 1
        self.put(str(self.next_fid), pid, name, data)
        return str(self.next_fid)

    def named(self, pid: str, name: str) -> list[bytes]:
        return [d for p, n, d in self.files.values() if p == pid and n == name]

    def list_dir_page(self, cid: str, *, offset: int = 0, limit: int = 100, strict_count: bool = False, **_k):
        self.calls.append(("list", cid, offset))
        if self.on_list:
            self.on_list(cid)
        roots = {p for p, _ in self.dirs.values()} - set(self.dirs)
        if cid not in self.dirs and cid not in roots:
            raise FileNotFoundError(cid)
        path = [{"cid": c, "name": n} for c, n in self.get_dir_ancestors(cid) if c != "0"]
        items = self.list_dir_children(cid)
        return {"path": path, "items": items[offset : offset + limit], "count": len(items) + self.count_delta}

    def upload_init_full(self, *, filename, sha1, filesize, pid, preid, read_range_fn, before_send):
        before_send()
        self.calls.append(("init", pid, filename))
        if self.on_init:  # 第二轮发出前的限速等待期间
            self.on_init(filename)
        before_send()
        data = read_range_fn(f"0-{filesize - 1}")
        if self.rapid_hit:
            self.register(pid, filename, data)
            return {"reuse": True, "status": 2}
        key = f"obj{len(self.pending)}"
        self.pending[key] = (pid, filename)
        return {"reuse": False, "status": 1, "bucket": "b", "object": key, "callback": {}}

    def get_upload_token(self, **_k):
        raise AssertionError("the OSS client is stubbed")


class FakeOss:
    cloud: UploadCloud

    def __init__(self, _token) -> None:
        self.parts: dict[str, bytes] = {}

    def initiate(self, bucket, key, **_k):
        return "u1"

    def upload_part(self, bucket, key, upload_id, number, chunk, *, md5_b64, before_send):
        if self.cloud.on_part:
            self.cloud.on_part(key)
        before_send(len(chunk))
        self.cloud.puts.append(key)
        self.parts[key] = self.parts.get(key, b"") + chunk
        return f'"{number}"'

    def complete(self, bucket, key, upload_id, parts, *, callback, callback_var, max_retries):
        assert max_retries == 1
        pid, name = self.cloud.pending[key]
        if self.cloud.on_complete:
            reply = self.cloud.on_complete(pid, name, self.parts[key])
            if reply is not None:
                return reply
        return {"file_id": self.cloud.register(pid, name, self.parts[key]), "pickcode": "p"}

    def abort(self, *_a):
        self.cloud.calls.append(("abort",))
        return True

    def close(self):
        pass


class _Up(_Base):
    def setUp(self) -> None:
        super().setUp()
        env = patch.dict(os.environ, {"P115_LOCK_DIR": str(self.tmp / "locks")})
        env.start()
        self.addCleanup(env.stop)
        self.cloud.__class__ = UploadCloud
        UploadCloud.__init__(extra := UploadCloud())  # 新增字段的初值
        for k, v in vars(extra).items():
            self.cloud.__dict__.setdefault(k, v)
        FakeOss.cloud = self.cloud
        p = patch.object(meta_upload, "OssMultipartClient", FakeOss)
        p.start()
        self.addCleanup(p.stop)
        self.raw["metadata"] = {"upload_enabled": True, "upload_stable_seconds": 0}
        self.raw["mappings"][0]["metadata_upload"] = True
        del self.raw["life"]

    @property
    def cfg(self):
        path = self.tmp / "config.json"
        text = json.dumps(self.raw)
        if not path.exists() or path.read_text(encoding="utf-8") != text:
            path.write_text(text, encoding="utf-8")
        from hub115.core.config import load_config

        return load_config(path)

    def ready(self) -> None:
        """全量同步一次（建库、缓存、本地目录），并跑一轮记下启用时刻。"""
        self.sync()
        self.up()
        self.cloud.calls.clear()

    def new(self, rel: str, data: bytes = b"new", *, age: float = -5.0) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        stamp = time.time() - age
        os.utime(path, (stamp, stamp))
        return path

    def up(self) -> dict:
        return run_meta_upload(self.cfg, logger=self.logs.append)

    def state(self, sql: str, *args) -> list:
        conn = sqlite3.connect(state_path(self.cfg))
        try:
            rows = conn.execute(sql, args).fetchall()
            conn.commit()
            return rows
        finally:
            conn.close()

    def states(self) -> dict[str, str]:
        return dict(self.state("SELECT rel, state FROM files"))

    def expire(self) -> None:
        self.state("UPDATE holds SET until = 0")
        self.state("UPDATE files SET next_try = 0")

    def count(self, kind: str) -> int:
        return sum(1 for c in self.cloud.calls if c[0] == kind)


class TestUpload(_Up):
    def test_uploads_only_whitelisted_regular_files_into_existing_dirs(self) -> None:
        self.ready()
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "secret.nfo").write_bytes(b"secret")
        self.new(f"{S1}/E01-new.nfo", b"episode")
        self.new("Show/fanart.jpg", b"art")
        self.new("top.nfo", b"top")
        for bad in ("a.strm", "a.srt", "a.mkv", "a.part", "a.nfo.tmp", "a-mediainfo.json", ".hidden.nfo",
                    ".cache/x.nfo", "@eaDir/y.jpg", "sample.jpg"):
            self.new(f"{S1}/{bad}")
        self.new(f"{S1}/empty.nfo", b"")
        self.new(f"{S1}/big.jpg", b"x" * 2000)
        self.new("Show/extrafanart/f1.jpg", b"not-on-115")
        (self.root / S1 / "link.nfo").symlink_to(outside / "secret.nfo")
        (self.root / "Show" / "linkdir").symlink_to(outside, target_is_directory=True)
        self.raw["metadata"]["upload_max_size_mb"] = 0.001
        stats = self.up()
        self.assertEqual(stats["上传"], 3, self.logs)
        self.assertEqual(self.cloud.named("2001", "E01-new.nfo"), [b"episode"])
        self.assertEqual(self.cloud.named("2000", "fanart.jpg"), [b"art"])
        self.assertEqual(self.cloud.named("1000", "top.nfo"), [b"top"])
        self.assertEqual(self.count("init"), 3)
        self.assertNotIn(b"secret", [d for _, _, d in self.cloud.files.values()])
        self.cloud.calls.clear()
        self.up()
        self.up()
        self.assertEqual(self.cloud.calls, [])  # 没有变化：零 115 请求

    def test_rapid_upload_needs_no_oss(self) -> None:
        self.ready()
        self.cloud.rapid_hit = True
        self.new("Show/a.nfo")
        self.assertEqual(self.up()["秒传"], 1)
        self.assertEqual((self.cloud.puts, self.cloud.named("2000", "a.nfo")), ([], [b"new"]))

    def test_same_name_with_other_content_is_kept_and_reported_once(self) -> None:
        self.cloud.put("50", "2000", "a.nfo", b"cloud")
        self.ready()
        self.new("Show/a.nfo", b"local")
        self.up()
        self.new("Show/a.nfo", b"local-again")
        self.up()
        self.assertEqual(self.cloud.named("2000", "a.nfo"), [b"cloud"])
        self.assertEqual(self.count("init"), 0)
        self.assertEqual(sum("内容不同" in line for line in self.logs), 1)
        os.unlink(self.root / "Show/a.nfo")
        self.up()
        self.assertEqual(self.cloud.named("2000", "a.nfo"), [b"cloud"])  # 本地删除不影响 115

    def test_half_written_file_waits_until_stable(self) -> None:
        self.ready()
        self.raw["metadata"]["upload_stable_seconds"] = 3600
        path = self.new("Show/a.nfo", b"half")
        self.up()
        self.assertEqual(self.cloud.calls, [])
        path.write_bytes(b"half and more")
        self.state("UPDATE files SET since = 0")
        self.up()  # 发现大小变了：重新计时
        self.assertEqual(self.cloud.calls, [])
        self.state("UPDATE files SET since = 0")
        self.up()
        self.assertEqual(self.cloud.named("2000", "a.nfo"), [b"half and more"])

    def test_change_during_upload_is_aborted_and_retried(self) -> None:
        self.ready()
        path = self.new("Show/a.nfo", b"old")
        self.cloud.on_part = lambda _k: path.write_bytes(b"rewritten")
        self.up()
        self.assertEqual(self.cloud.named("2000", "a.nfo"), [])
        self.cloud.on_part = None
        self.up()
        self.assertEqual(self.cloud.named("2000", "a.nfo"), [b"rewritten"])

    def test_change_before_second_rapid_round_is_not_committed(self) -> None:
        self.ready()
        self.cloud.rapid_hit = True
        path = self.new("Show/a.nfo", b"old")
        self.cloud.on_init = lambda _n: path.write_bytes(b"rewritten")
        self.up()
        self.assertEqual(self.cloud.named("2000", "a.nfo"), [])

    def test_unknown_result_is_verified_before_retrying(self) -> None:
        self.ready()
        self.new("Show/a.nfo", b"data")

        def _timeout(pid, name, data):
            self.cloud.register(pid, name, data)
            raise TimeoutError("reply lost")

        self.cloud.on_complete = _timeout
        self.assertEqual(self.up()["失败"], 1)
        self.cloud.on_complete = None
        self.cloud.calls.clear()
        self.up()
        self.assertEqual(self.cloud.calls, [])  # 等待期内不动
        self.expire()
        self.up()
        self.assertEqual((self.count("init"), self.cloud.named("2000", "a.nfo")), (0, [b"data"]))
        self.assertEqual(self.states()["Show/a.nfo"], "done")

    def test_hold_survives_a_local_rewrite(self) -> None:
        self.ready()
        path = self.new("Show/a.nfo", b"one")
        self.cloud.on_complete = lambda *_a: {}  # 200 空回包：未确认登记
        self.assertEqual(self.up()["失败"], 1)
        self.assertEqual(self.states()["Show/a.nfo"], "pending")
        path.write_bytes(b"two!")
        self.cloud.calls.clear()
        self.up()
        self.up()
        self.assertEqual(self.cloud.calls, [])

    def test_killed_while_uploading_does_not_duplicate_after_restart(self) -> None:
        self.ready()
        self.new("Show/a.nfo", b"data")

        def _die(pid, name, data):
            self.cloud.register(pid, name, data)
            raise KeyboardInterrupt

        self.cloud.on_complete = _die
        with self.assertRaises(KeyboardInterrupt):
            self.up()
        self.assertEqual(self.states()["Show/a.nfo"], "uploading")
        self.cloud.on_complete = None
        self.up()
        self.expire()
        self.up()
        self.assertEqual((self.cloud.named("2000", "a.nfo"), self.states()["Show/a.nfo"]), ([b"data"], "done"))

    def test_killed_before_cloud_shows_the_file_waits_out_the_hold(self) -> None:
        self.ready()
        self.new("Show/a.nfo")

        def _die(*_a):
            raise KeyboardInterrupt

        self.cloud.on_complete = _die
        with self.assertRaises(KeyboardInterrupt):
            self.up()
        self.cloud.on_complete = None
        self.cloud.calls.clear()
        self.up()
        self.assertEqual(self.cloud.calls, [])
        self.expire()
        self.assertEqual(self.up()["上传"], 1)

    def test_gives_up_after_five_failures(self) -> None:
        self.ready()
        path = self.new("Show/a.nfo")
        self.cloud.on_complete = lambda *_a: {}
        for _ in range(5):
            self.up()
            self.expire()
        self.assertEqual(self.states()["Show/a.nfo"], "failed")
        self.cloud.calls.clear()
        self.up()
        self.assertEqual(self.cloud.calls, [])
        self.cloud.on_complete = None
        path.write_bytes(b"changed")
        self.state("DELETE FROM dirs")  # 原地改写由每日完整扫描发现
        self.up()
        self.assertEqual(self.cloud.named("2000", "a.nfo"), [b"changed"])

    def test_renamed_moved_or_deleted_cloud_dir_is_not_touched(self) -> None:
        self.ready()
        self.new(f"{S1}/a.nfo")
        original = self.cloud.dirs["2001"]
        for changed in (("2000", "Season 01"), ("1000", "Season 1"), None):
            if changed:
                self.cloud.dirs["2001"] = changed
            else:
                del self.cloud.dirs["2001"]
            self.expire()
            self.assertEqual(self.up()["目录顺延"], 1, changed)
        self.assertEqual(self.count("init"), 0)
        self.cloud.dirs["2001"] = original
        self.expire()
        self.assertEqual(self.up()["上传"], 1)

    def test_incomplete_listing_is_not_trusted(self) -> None:
        self.ready()
        self.new("Show/a.nfo")
        self.cloud.count_delta = 1
        self.assertEqual(self.up()["目录顺延"], 1)
        self.assertEqual(self.count("init"), 0)

    def test_directory_larger_than_one_page(self) -> None:
        for i in range(450):
            self.cloud.put(str(3000 + i), "2000", f"art{i:03}.jpg", b"c")
        self.ready()
        self.new("Show/art449.jpg", b"c")
        stats = self.up()
        self.assertEqual((stats["云端已有"], self.count("list"), self.count("init")), (1, 3, 0))

    def test_account_lock_is_yielded_between_slices(self) -> None:
        self.ready()
        for name in ("a.nfo", "b.nfo", "c.nfo"):
            self.new(f"Show/{name}", name.encode())
        yields: list[float] = []
        real = meta_upload.SyncSession.yield_lock

        def _spy(session, seconds: float) -> None:
            yields.append(seconds)
            real(session, 0)

        with patch.object(meta_upload, "LOCK_SLICE_SECONDS", 0), patch.object(meta_upload.SyncSession, "yield_lock", _spy):
            self.assertEqual(self.up()["上传"], 3, self.logs)
        self.assertTrue(yields)

    def test_identity_must_match_the_synced_account_and_mapping(self) -> None:
        connect(self.cfg.db_path).close()
        self.up()  # 从未同步
        self.assertIn("尚未成功同步过", "\n".join(self.logs))
        self.ready()
        self.new("Show/a.nfo")
        conn = connect(self.cfg.db_path)
        conn.execute("UPDATE mappings SET life_flag = 'held'")
        conn.close()
        self.up()
        conn = connect(self.cfg.db_path)
        conn.execute("UPDATE mappings SET life_flag = ''")
        conn.close()
        (self.tmp / "cookie.txt").write_text("UID=22222_A1_1700000000; CID=abc; SEID=def\n", encoding="utf-8")
        self.up()
        self.assertEqual(self.cloud.calls, [])

    def test_mapping_at_account_root(self) -> None:
        self.cloud.dirs = {"2000": ("0", "Show"), "2001": ("2000", "Season 1")}
        self.raw["mappings"][0]["cloud"] = "0"
        self.ready()
        self.new("top.nfo")
        self.new(f"{S1}/a.nfo")
        self.assertEqual(self.up()["上传"], 2, self.logs)

    def test_names_that_differ_only_by_case_upload_once(self) -> None:
        self.ready()
        self.new("Show/banner.jpg", b"1")
        self.new("Show/Banner.jpg", b"2")
        self.assertEqual(self.up()["上传"], 1)
        self.assertEqual(self.count("init"), 1)

    def test_downloaded_file_with_sanitized_name_is_not_uploaded_again(self) -> None:
        self.cloud.put("50", "2000", "a:b.nfo", b"cloud")
        self.ready()
        self.new("Show/a：b.nfo", b"edited by emby")
        self.new("Show/c:d.nfo", b"not round trippable")
        self.up()
        self.assertEqual(self.count("init"), 0)

    def test_parent_swapped_for_symlink_after_listing(self) -> None:
        self.ready()
        self.new("Show/a.nfo", b"mine")
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "a.nfo").write_bytes(b"private")

        def _swap(_cid):
            os.rename(self.root / "Show", self.tmp / "moved")
            (self.root / "Show").symlink_to(outside, target_is_directory=True)

        self.cloud.on_list = _swap
        self.up()
        self.assertEqual(self.count("init"), 0)

    def test_quota_exhausted_sends_nothing(self) -> None:
        self.ready()
        self.new("Show/a.nfo")
        self.new("Show/b.nfo", b"bb")
        with patch("hub115.rapid.quota.QuotaLedger.reserve_file", return_value=(None, int(time.time()) + 3600)):
            self.up()
        self.assertEqual((self.cloud.puts, self.count("init")), ([], 1))
        self.cloud.calls.clear()
        self.up()
        self.assertEqual(self.cloud.calls, [])  # 到点前不再请求

    def test_quota_is_accounted_per_put_and_released(self) -> None:
        self.ready()
        self.new("Show/a.nfo", b"12345")
        self.up()
        conn = connect(self.cfg.db_path)
        used = conn.execute("SELECT SUM(bytes) FROM upload_quota_buckets").fetchone()[0]
        left = conn.execute("SELECT COUNT(*) FROM upload_quota_reservations").fetchone()[0]
        conn.close()
        self.assertEqual((used, left), (5, 0))

    def test_risk_pause_sends_nothing(self) -> None:
        self.ready()
        self.new("Show/a.nfo")
        pause = self.tmp / "locks" / "p115_risk_pause.ts"
        pause.parent.mkdir(exist_ok=True)
        pause.write_text(str(time.time() + 60), encoding="ascii")
        self.up()
        self.assertEqual(self.cloud.calls, [])
        pause.unlink()
        self.assertEqual(self.up()["上传"], 1)

    def test_switching_the_mapping_off_stops_before_the_next_commit(self) -> None:
        self.ready()
        self.new("Show/a.nfo", b"1")
        self.new("Show/b.nfo", b"22")

        def _off(_key):
            self.raw["mappings"][0]["metadata_upload"] = False
            _ = self.cfg

        self.cloud.on_part = _off
        cfg = self.cfg
        run_meta_upload(cfg, logger=self.logs.append)
        self.assertEqual((self.cloud.puts, self.count("init")), ([], 1))

    def test_only_files_newer_than_enabling_unless_upload_existing(self) -> None:
        self.sync()
        self.new("Show/old.nfo", b"old", age=3600)
        self.up()
        self.up()
        self.assertEqual(self.count("init"), 0)
        self.raw["metadata"]["upload_existing"] = True
        self.raw["metadata"]["upload_stable_seconds"] = 3600
        self.up()
        self.assertEqual(self.states(), {"Show/old.nfo": "pending"})
        self.raw["metadata"]["upload_existing"] = False
        self.up()
        self.assertEqual(self.states(), {})
        self.raw["metadata"]["upload_existing"] = True
        self.raw["metadata"]["upload_stable_seconds"] = 0
        self.up()
        self.assertEqual(self.cloud.named("2000", "old.nfo"), [b"old"])

    def test_download_and_upload_together_do_not_loop(self) -> None:
        self.raw["metadata"]["enabled"] = True
        self.raw["life"] = {"enabled": True, "budget_per_tick": 100}
        self.sync()
        self.assertIn("Show/tvshow.nfo", self.local())
        self.up()
        self.assertEqual(self.count("init"), 0)
        # 下载过的文件在 115 上删掉、本地仍在：不传回去
        del self.cloud.files["13"]
        self.state("DELETE FROM files")
        self.state("DELETE FROM dirs")
        self.state("DELETE FROM kv WHERE k LIKE 'sig:%'")
        self.state("UPDATE kv SET v = '0' WHERE k LIKE 'since:%'")
        self.up()
        self.assertEqual(self.cloud.named("2000", "tvshow.nfo"), [])
        self.new("Show/fanart.jpg", b"emby")
        self.assertEqual(self.up()["上传"], 1)
        files, downloads = len(self.cloud.files), list(self.cloud.downloads)
        fid = next(f for f, v in self.cloud.files.items() if v[1] == "fanart.jpg")
        self.cloud.event(2, fid)
        self.tick()
        self.sync(fresh=True)
        self.up()
        self.assertEqual((len(self.cloud.files), self.cloud.downloads), (files, downloads))
        self.assertEqual((self.root / "Show/fanart.jpg").read_bytes(), b"emby")

    def test_downloads_stay_recorded_while_upload_is_switched_off(self) -> None:
        self.raw["metadata"]["enabled"] = True
        self.ready()
        self.raw["metadata"]["upload_enabled"] = False
        self.cloud.put("60", "2000", "late.nfo", b"late")
        self.sync(fresh=True)
        del self.cloud.files["60"]
        self.raw["metadata"]["upload_enabled"] = True
        self.cloud.calls.clear()
        self.up()
        self.assertEqual(self.cloud.named("2000", "late.nfo"), [])

    def test_off_by_default_leaves_no_trace(self) -> None:
        self.raw["metadata"] = {"enabled": True}
        self.sync()
        self.new("Show/a.nfo")
        self.assertEqual(self.up(), {})
        self.raw["metadata"] = {"upload_enabled": True}
        del self.raw["mappings"][0]["metadata_upload"]
        self.assertEqual(self.up(), {})
        self.assertEqual(list(self.cfg.db_path.parent.glob("*metadata_upload*")), [])
        self.assertEqual(self.cloud.calls, [])

    def test_unchanged_directories_are_not_listed_again(self) -> None:
        self.ready()
        past = time.time() - 600
        for d in [self.root, *(p for p in self.root.rglob("*") if p.is_dir())]:
            os.utime(d, (past, past))
        self.up()
        with patch.object(meta_upload.os, "scandir", side_effect=AssertionError("listed again")):
            self.up()
        self.new("Show/a.nfo")
        self.assertEqual(self.up()["上传"], 1)

    def test_local_directory_removed(self) -> None:
        self.ready()
        self.raw["metadata"]["upload_stable_seconds"] = 3600
        self.new(f"{S1}/a.nfo")
        self.up()
        shutil.rmtree(self.root / S1)
        self.state("UPDATE files SET since = 0")
        self.up()
        self.assertEqual((self.states(), self.cloud.calls), ({}, []))

    def test_config_validation_and_settings_roundtrip(self) -> None:
        for bad in ({"upload_enabled": "false"}, {"upload_exts": ["strm"]}, {"upload_max_size_mb": 0}):
            self.raw["metadata"] = bad
            with self.assertRaises(ConfigError, msg=bad):
                _ = self.cfg
        self.raw["metadata"] = {"enabled": True}
        del self.raw["mappings"][0]["metadata_upload"]
        cfg = self.cfg
        self.assertFalse(cfg.metadata.upload_enabled)
        self.assertEqual(cfg.metadata_upload_exts(cfg.mappings[0]), frozenset())
        store = ConfigStore(cfg.config_path)
        store.save_settings({"metadata": {"upload_enabled": True, "upload_max_files_per_run": 7}})
        cfg = store.upsert_mapping("tv", {"metadata_upload": True})
        self.assertEqual((cfg.metadata.enabled, cfg.metadata.upload_max_files_per_run), (True, 7))
        self.assertIn(".nfo", cfg.metadata_upload_exts(cfg.mappings[0]))

    def test_root_replaced_by_symlink_uploads_nothing(self) -> None:
        self.ready()
        private = self.tmp / "private"
        shutil.copytree(self.root, private)
        (private / "Show" / "secret.jpg").write_bytes(b"secret")
        shutil.rmtree(self.root)
        self.root.symlink_to(private, target_is_directory=True)
        self.up()
        self.assertEqual(self.count("init"), 0, self.logs)

    def test_file_rewritten_while_queued_waits_again(self) -> None:
        self.ready()
        path = self.new("Show/a.nfo", b"complete")
        self.cloud.on_list = lambda cid: path.write_bytes(b"half")
        self.up()
        self.assertEqual(self.count("init"), 0, self.logs)
        self.cloud.on_list = None
        self.up()
        self.assertEqual(self.cloud.named("2000", "a.nfo"), [b"half"])  # 稳定时间到（测试里为 0）后再传

    def test_newly_excluded_directory_blocks_queued_files(self) -> None:
        self.ready()
        self.new(f"{S1}/a.nfo")
        self.raw["metadata"]["upload_stable_seconds"] = 3600
        self.up()
        self.assertEqual(self.states(), {f"{S1}/a.nfo": "pending"})
        self.state("UPDATE files SET since = 0")
        self.raw["filters"] = {"exclude_dir_names": ["Season 1"]}
        self.up()
        self.assertEqual(self.count("init"), 0, self.logs)

    def test_any_config_change_ends_the_run(self) -> None:
        self.ready()
        self.new("Show/a.nfo")
        self.new("Show/b.jpg")

        def _narrow(_cid: str) -> None:
            self.raw["metadata"]["upload_exts"] = [".nfo"]
            _ = self.cfg  # 落盘

        self.cloud.on_list = _narrow
        self.up()
        self.assertEqual(self.count("init"), 0, self.logs)
        self.cloud.on_list = None
        self.up()
        self.assertEqual([c[2] for c in self.cloud.calls if c[0] == "init"], ["a.nfo"])

    def test_account_switched_before_the_session_uploads_nothing(self) -> None:
        self.ready()
        self.new("Show/a.nfo")

        def _switch() -> None:
            (self.tmp / "cookie.txt").write_text("UID=22222_A1_1700000000; CID=abc; SEID=def\n", encoding="utf-8")
            self.cloud.user_id = "22222"

        self.cloud.on_session = _switch
        self.up()
        self.assertEqual(self.cloud.calls, [], self.logs)

    def test_broken_state_db_does_not_block_downloads_while_upload_is_off(self) -> None:
        self.ready()
        self.raw["metadata"].update(enabled=True, upload_enabled=False)
        self.cloud.put("77", "2000", "late.nfo", b"from-cloud")
        with patch.object(meta_upload, "_open_state", side_effect=sqlite3.OperationalError("database is locked")):
            self.sync(fresh=True)
        self.assertEqual((self.root / "Show" / "late.nfo").read_bytes(), b"from-cloud")
        del self.cloud.files["77"]  # 云端之后删掉了：也不能传回去
        self.raw["metadata"]["upload_enabled"] = True
        self.up()
        self.assertEqual(self.count("init"), 0, self.logs)

    def test_cloud_target_changed_to_root_path_needs_a_new_sync(self) -> None:
        self.ready()
        self.new("Show/a.nfo")
        self.raw["mappings"][0]["cloud"] = "/"
        self.up()
        self.assertEqual(self.cloud.calls, [], self.logs)

    def test_rapid_guard_runs_after_the_rate_limit_wait(self) -> None:
        events: list[str] = []
        cookie = SimpleNamespace(rapid_upload_round=lambda **_k: events.append("send") or {"status": 2})

        def _call_cookie(_name, fn_getter, **kwargs):
            fn = fn_getter(cookie)
            events.append("wait")  # gate.call 在这里等限速和风控
            return fn(**kwargs)

        def _stop() -> None:
            events.append("guard")
            raise meta_upload._Abort()

        client = SimpleNamespace(_call_cookie=_call_cookie)
        with self.assertRaises(meta_upload._Abort):
            P115ApiClient.rapid_upload(client, filename="a.nfo", sha1="A" * 40, filesize=1, before_send=_stop)
        self.assertEqual(events, ["wait", "guard"])

    def test_file_found_late_in_a_scan_still_waits(self) -> None:
        self.ready()
        self.raw["metadata"]["upload_stable_seconds"] = 120
        self.new("Show/a.nfo")
        clock = [time.time()]

        def _slow_lstat(path, *a, **k):
            if str(path).endswith("Show"):
                clock[0] += 125  # 扫描走到这里时已经过了很久
            return real_lstat(path, *a, **k)

        real_lstat = os.lstat
        with patch.object(meta_upload.time, "time", lambda: clock[0]), patch.object(meta_upload.os, "lstat", _slow_lstat):
            self.up()
        self.assertEqual(self.count("init"), 0, self.logs)

    def test_locked_state_db_fails_fast_while_upload_is_off(self) -> None:
        self.ready()
        self.raw["metadata"].update(enabled=True, upload_enabled=False)
        lock = sqlite3.connect(state_path(self.cfg), isolation_level=None)
        self.addCleanup(lock.close)
        lock.execute("BEGIN EXCLUSIVE")
        started = time.monotonic()
        meta_upload.note_downloaded(self.cfg, self.cfg.mappings[0], "x.nfo", b"x")
        self.assertLess(time.monotonic() - started, 5)

    def test_missed_download_record_resets_only_that_mapping(self) -> None:
        self.ready()
        self.raw["metadata"]["upload_stable_seconds"] = 3600
        _ = self.cfg
        time.sleep(0.05)
        self.new("Show/a.nfo", age=0)
        self.up()
        time.sleep(0.05)
        self.raw["metadata"]["upload_max_files_per_run"] = 199  # 之后又保存过配置
        meta_upload._stale_path(self.cfg, "other").touch()
        self.up()
        self.assertEqual(self.states(), {"Show/a.nfo": "pending"})

    def test_cli(self) -> None:
        self.ready()
        self.new("Show/a.nfo")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = cli.main(["-c", str(self.cfg.config_path), "meta-upload"])
        self.assertEqual(code, 0, out.getvalue())
        self.assertEqual(self.cloud.named("2000", "a.nfo"), [b"new"])


if __name__ == "__main__":
    unittest.main()
