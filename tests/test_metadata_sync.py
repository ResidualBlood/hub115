# -*- coding: utf-8 -*-
"""issue #12: one-way metadata (.nfo / image) sync. Only the 115 client is stubbed; sync, cache and life paths are real."""

from __future__ import annotations

import contextlib
import errno
import gzip
import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from api115 import BatchFatalError, BudgetExceededError
from api115.life import LifeEvent, LifeFetchResult
from api115.pickcode import id_to_pickcode
from hub115 import cli
from hub115.core.config import ConfigError, load_config
from hub115.core.db import connect, life_set_state
from hub115.core.locks import WriteLockBusyError
from hub115.sync import run_sync
from hub115.sync.life import LifeEngine
from hub115.sync.remote import tree_cache_path


def _pc(fid: str) -> str:
    return id_to_pickcode(int(fid), prefix="a")


class FakeCloud:
    """内存版 115：dirs cid -> (pid, name)，files fid -> (pid, name, bytes)。"""

    user_id = "11111"

    def __init__(self) -> None:
        self.dirs: dict[str, tuple[str, str]] = {}
        self.files: dict[str, tuple[str, str, bytes]] = {}
        self.events: list[LifeEvent] = []
        self.eid = 100
        self.listed = 0
        self.downloads: list[str] = []
        self.on_download = None  # (fid, data) -> data
        self.on_session = None

    # ---- 云端操作
    def mkdir(self, cid: str, pid: str, name: str) -> None:
        self.dirs[cid] = (pid, name)

    def put(self, fid: str, pid: str, name: str, data: bytes | None = None) -> None:
        self.files[fid] = (pid, name, f"content-{fid}".encode() if data is None else data)

    def event(self, etype: int, fid: str, *, size: int | None = None) -> None:
        if fid in self.files:
            pid, name, data = self.files[fid]
            sha1, sz, pc, is_dir = hashlib.sha1(data).hexdigest().upper(), len(data), _pc(fid), False
        else:
            pid, name = self.dirs[fid]
            sha1, sz, pc, is_dir = "", 0, "fabc", True
        self.eid += 1
        self.events.append(
            LifeEvent(
                id=self.eid, type=etype, file_id=fid, parent_id=pid, name=name, sha1=sha1,
                size=sz if size is None else size, pickcode=pc, update_time=1_700_000_000 + self.eid, is_dir_hint=is_dir,
            )
        )

    # ---- api115 客户端接口
    def _item(self, fid: str) -> dict:
        pid, name, data = self.files[fid]
        return {
            "id": fid, "parent_id": pid, "name": name, "size": len(data),
            "sha1": hashlib.sha1(data).hexdigest().upper(), "pickcode": _pc(fid), "mtime": 1_700_000_000, "is_dir": False,
        }

    def _under(self, pid: str, root: str) -> bool:
        while pid != root and pid in self.dirs:
            pid = self.dirs[pid][0]
        return pid == root

    def list_files_flat(self, cid: str, type_filter: int = 0):
        self.listed += 1
        out = [self._item(f) for f, v in self.files.items() if self._under(v[0], cid)]
        return out, [(cid, f"root{cid}")], len(out)

    def list_dirs_flat(self, cid: str):
        return [{"id": c, "parent_id": p, "name": n} for c, (p, n) in self.dirs.items() if self._under(p, cid)]

    def list_dir_children(self, cid: str, dirs_only: bool = False):
        subs = [{"id": c, "name": n, "is_dir": True} for c, (p, n) in self.dirs.items() if p == cid]
        return subs + [self._item(f) for f, v in self.files.items() if v[0] == cid]

    def get_dir_ancestors(self, cid: str):
        chain = []
        while cid in self.dirs:
            chain.append((cid, self.dirs[cid][1]))
            cid = self.dirs[cid][0]
        return [(cid, f"root{cid}")] + chain[::-1]

    def read_small_file(self, pickcode: str, max_bytes: int = 65536) -> bytes:
        fid = next(f for f in self.files if _pc(f) == pickcode)
        self.downloads.append(fid)
        data = self.files[fid][2]
        if self.on_download:
            data = self.on_download(fid, data)
        return data[:max_bytes]

    def latest_life_event(self, **_k):
        return self.eid, 1_700_000_000 + self.eid

    def iter_life_events(self, **_k):
        events, self.events = self.events, []
        return LifeFetchResult(
            events=events, max_id=self.eid, max_time=1_700_000_000 + self.eid,
            channel="app", raw_count=len(events), truncated=False,
        )

    def ensure_life_recording(self) -> None:
        pass


class _Gate:
    call_count = 0

    def summary_line(self) -> str:
        return "api_calls=stub"

    def close(self) -> None:
        pass


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "strm"
        self.root.mkdir()
        (self.tmp / "cookie.txt").write_text("UID=11111_A1_1700000000; CID=abc; SEID=def\n", encoding="utf-8")
        self.cloud = FakeCloud()
        c = self.cloud
        c.mkdir("2000", "1000", "Show")
        c.mkdir("2001", "2000", "Season 1")
        c.put("10", "2001", "E01.mkv")
        c.put("11", "2001", "E01.srt")
        c.put("12", "2001", "E01.nfo")
        c.put("13", "2000", "tvshow.nfo")  # 剧集根目录没有视频
        c.put("14", "2000", "poster.JPG")
        self.raw: dict = {
            "base_url": "http://127.0.0.1:8098",
            "db_path": "data/hub115.db",
            "log_dir": "logs",
            "account": {"cookie_path": str(self.tmp / "cookie.txt"), "cookie_only": True},
            "metadata": {"enabled": True},
            "safety": {"max_delete_ratio": 1.0},
            "life": {"enabled": True, "budget_per_tick": 100},
            "mappings": [{"name": "tv", "cloud": "1000", "local_root": str(self.root)}],
        }

        def _client(**_k):
            if c.on_session:
                c.on_session()
            return c, _Gate()

        p = patch("hub115.sync.remote.create_client", _client)
        p.start()
        self.addCleanup(p.stop)
        self.logs: list[str] = []

    @property
    def cfg(self):
        path = self.tmp / "config.json"
        path.write_text(json.dumps(self.raw), encoding="utf-8")
        return load_config(path)

    def sync(self, *, fresh: bool = False, apply: bool = True):
        rep = run_sync(self.cfg, apply=apply, force_refresh=fresh, logger=self.logs.append)
        self.assertEqual(rep.exit_code, 0, [m.result.errors for m in rep.mappings if m.result])
        return rep

    def tick(self):
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            life_set_state(conn, uid="11111", status="idle", next_poll_at=0)
        finally:
            conn.close()
        return LifeEngine(self.cfg, self.logs.append).tick(force=True)

    def local(self) -> dict[str, bytes]:
        return {
            p.relative_to(self.root).as_posix(): p.read_bytes()
            for p in sorted(self.root.rglob("*"))
            if p.is_file() and not p.name.endswith(".strm")
        }

    def stats(self, rep):
        return rep.mappings[0].result.stats

    def warnings(self, rep) -> str:
        return "\n".join(rep.mappings[0].result.warnings)

    def cache(self) -> dict:
        with gzip.open(tree_cache_path(self.cfg, "tv"), "rt", encoding="utf-8") as fp:
            return json.load(fp)


ALL = {
    "Show/Season 1/E01.nfo": b"content-12",
    "Show/Season 1/E01.srt": b"content-11",
    "Show/poster.JPG": b"content-14",
    "Show/tvshow.nfo": b"content-13",
}


class TestMetadataSync(_Base):
    def test_cli_full_sync_downloads_metadata_including_videoless_dirs(self) -> None:
        cfg_path = self.cfg.config_path
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = cli.main(["-c", str(cfg_path), "sync", "--apply"])
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn("[元数据] 本地缺少=3 成功=3", out.getvalue())
        self.assertEqual(self.local(), ALL)
        self.cloud.downloads.clear()
        listed = self.cloud.listed
        rep = self.sync()
        self.assertEqual((self.cloud.downloads, self.cloud.listed, self.stats(rep)["meta_fetch"]), ([], listed, 0))
        self.assertNotIn("尚未覆盖", self.warnings(rep))

    def test_disabled_is_baseline(self) -> None:
        del self.raw["metadata"]
        rep = self.sync()
        self.assertEqual(self.local(), {"Show/Season 1/E01.srt": b"content-11"})
        self.assertEqual(self.cloud.downloads, ["11"])
        self.assertFalse({"meta_files", "meta_exts"} & set(self.cache()))
        self.assertFalse(any(k.startswith("meta_") for k in self.stats(rep)))
        self.assertFalse((self.cfg.db_path.parent / "hub115.db.metadata_retry.json").exists())
        for fid in ("12", "13"):
            self.cloud.event(2, fid)
        self.assertEqual(self.tick().applied_events, 0)

    def test_dry_run_downloads_and_writes_nothing(self) -> None:
        rep = self.sync(apply=False)
        self.assertEqual(self.stats(rep)["meta_fetch"], 3)
        self.assertEqual((self.cloud.downloads, list(self.root.rglob("*"))), ([], []))

    def test_existing_local_files_and_symlinks_are_never_replaced(self) -> None:
        show = self.root / "Show"
        (show / "Season 1").mkdir(parents=True)
        (show / "tvshow.nfo").write_bytes(b"edited by user")
        (show / "poster.JPG").symlink_to(self.tmp / "missing.jpg")  # 断链
        target = self.tmp / "elsewhere.nfo"
        target.write_bytes(b"link target")
        (show / "Season 1" / "E01.nfo").symlink_to(target)
        rep = self.sync()
        self.assertEqual((self.cloud.downloads, self.stats(rep)["meta_fetch"]), (["11"], 0))
        self.assertEqual((show / "tvshow.nfo").read_bytes(), b"edited by user")
        self.assertEqual(os.readlink(show / "poster.JPG"), str(self.tmp / "missing.jpg"))
        self.assertEqual(target.read_bytes(), b"link target")

    def test_file_created_while_downloading_wins(self) -> None:
        def _emby_writes(fid: str, data: bytes) -> bytes:
            if fid == "13":
                (self.root / "Show" / "tvshow.nfo").write_bytes(b"written by emby")
            return data

        self.cloud.on_download = _emby_writes
        self.sync()
        self.assertEqual((self.root / "Show" / "tvshow.nfo").read_bytes(), b"written by emby")
        self.assertEqual(list(self.root.rglob("*.tmp")), [])

    def test_cloud_changes_and_strm_cleanup_keep_local_metadata(self) -> None:
        self.sync()
        c = self.cloud
        del c.files["13"]
        c.files["14"] = ("2000", "fanart.jpg", c.files["14"][2])
        c.files["12"] = ("2000", "E01.nfo", c.files["12"][2])
        rep = self.sync(fresh=True)
        self.assertEqual(self.stats(rep)["delete"], 0)
        self.assertTrue(set(ALL) | {"Show/fanart.jpg", "Show/E01.nfo"} <= set(self.local()))
        del c.files["10"], c.files["11"]
        rep = self.sync(fresh=True)
        self.assertEqual(self.stats(rep)["delete"], 2)  # STRM + 受管字幕
        self.assertEqual(list(self.root.rglob("*.strm")), [])
        self.assertEqual(self.local()["Show/Season 1/E01.nfo"], b"content-12")

    def test_metadata_is_not_in_delete_ratio(self) -> None:
        for i in range(100, 130):
            self.cloud.put(str(i), "2000", f"art{i}.jpg")
        for i in range(30, 50):
            self.cloud.put(str(i), "2001", f"X{i}.mkv")
        self.sync()
        self.raw["safety"] = {"max_delete_ratio": 0.3}
        for i in range(100, 130):
            del self.cloud.files[str(i)]
        rep = self.sync(fresh=True)
        self.assertEqual((rep.exit_code, self.stats(rep)["delete"], self.stats(rep)["delete_held"]), (0, 0, 0))

    def test_failed_download_leaves_nothing_and_is_retried(self) -> None:
        def _fail(fid: str, data: bytes) -> bytes:
            if fid == "12":
                raise TimeoutError("boom")
            return data[:-1] if fid == "13" else data

        self.cloud.on_download = _fail
        rep = self.sync()
        self.assertEqual((self.stats(rep)["meta_ok"], self.stats(rep)["meta_error"]), (1, 2))
        self.assertEqual(set(self.local()), {"Show/Season 1/E01.srt", "Show/poster.JPG"})
        self.assertEqual(list(self.root.rglob("*.tmp")), [])
        self.assertEqual(len(list(self.root.rglob("*.strm"))), 1)
        self.cloud.on_download = None
        self.sync()
        self.assertEqual(self.local(), ALL)

    def test_limit_is_filled_over_runs_despite_a_permanent_failure(self) -> None:
        self.raw["metadata"]["max_downloads_per_run"] = 1
        self.cloud.on_download = lambda fid, data: b"" if fid == "12" else data  # 排序最靠前的一个永远失败
        for _ in range(3):
            self.cloud.downloads.clear()
            self.sync()
            self.assertEqual(len([f for f in self.cloud.downloads if f != "11"]), 1)
        self.assertEqual(set(self.local()), set(ALL) - {"Show/Season 1/E01.nfo"})

    def test_shared_limit_does_not_starve_other_mapping(self) -> None:
        other = self.tmp / "other"
        self.raw["mappings"].append({"name": "z", "cloud": "3000", "local_root": str(other)})
        self.cloud.put("30", "3000", "z.nfo")
        del self.cloud.files["14"], self.cloud.files["13"]
        self.raw["metadata"]["max_downloads_per_run"] = 1
        self.cloud.on_download = lambda fid, data: b"x" * len(data) if fid == "12" else data  # 长度对、sha1 错
        self.sync()
        self.assertFalse((other / "z.nfo").exists())
        self.sync()
        self.assertEqual((other / "z.nfo").read_bytes(), b"content-30")

    def test_api_budget_still_reaches_later_files(self) -> None:
        def _one_call(fid: str, data: bytes) -> bytes:
            if fid != "11" and len([f for f in self.cloud.downloads if f != "11"]) > 1:
                raise BudgetExceededError("stub budget")
            return b"" if fid == "12" else data

        self.cloud.on_download = _one_call
        for _ in range(3):
            self.cloud.downloads.clear()
            self.sync()
        self.assertEqual(set(self.local()), set(ALL) - {"Show/Season 1/E01.nfo"})

    def test_size_limit_and_reserved_names(self) -> None:
        self.cloud.put("15", "2000", "big.jpg", b"x" * 2048)
        self.cloud.put("16", "2000", "empty.nfo", b"")
        self.cloud.put("17", "2000", "a-mediainfo.json")
        self.raw["metadata"] = {"enabled": True, "max_size_mb": 0.001, "exts": ["nfo", "jpg", "json", "srt"]}
        rep = self.sync()
        self.assertEqual(self.stats(rep)["meta_skip"], 2)
        self.assertEqual(set(self.local()), set(ALL))  # big/empty 跳过，-mediainfo.json 不算元数据，srt 归字幕

    def test_nothing_is_written_outside_the_mapping_root(self) -> None:
        outside = self.tmp / "outside"
        outside.mkdir()
        (self.root / "Show").symlink_to(outside, target_is_directory=True)
        self.cloud.mkdir("2002", "1000", "..")
        self.cloud.put("18", "2002", "../escape.nfo")
        self.sync()
        self.assertEqual([p.name for p in outside.rglob("*") if p.suffix.lower() in (".nfo", ".jpg")], [])
        self.assertFalse((self.tmp / "escape.nfo").exists())

    def test_cached_mode_never_lists_and_asks_for_force_refresh(self) -> None:
        self.raw["metadata"]["enabled"] = False
        self.sync()
        self.raw["metadata"]["enabled"] = True
        listed = self.cloud.listed
        rep = self.sync()
        self.assertEqual((self.cloud.listed, self.stats(rep)["meta_fetch"]), (listed, 0))
        self.assertIn("尚未覆盖元数据", self.warnings(rep))
        self.sync(fresh=True)
        self.assertEqual(self.local(), ALL)
        # 关闭期间缓存里的覆盖声明被丢弃，重新开启后要求再拉一次
        self.raw["metadata"]["enabled"] = False
        self.sync()
        self.assertFalse({"meta_files", "meta_exts"} & set(self.cache()))
        self.raw["metadata"]["enabled"] = True
        self.assertIn("尚未覆盖元数据", self.warnings(self.sync()))

    def test_dir_renamed_after_planning_is_not_recreated(self) -> None:
        def _rename() -> None:
            db = self.cfg.db_path
            if db.is_file():
                conn = connect(db, readonly=False)
                try:
                    conn.execute("UPDATE master_dirs SET local_rel='Renamed', local_key='renamed' WHERE cid='2000'")
                    conn.commit()
                finally:
                    conn.close()

        self.sync()
        os.unlink(self.root / "Show" / "tvshow.nfo")
        self.cloud.downloads.clear()
        self.cloud.on_session = _rename
        rep = self.sync()
        self.assertEqual((self.cloud.downloads, self.stats(rep)["meta_defer"]), ([], 1))

    def test_life_increment(self) -> None:
        self.sync()
        c = self.cloud
        c.put("20", "2001", "E01-thumb.jpg")
        c.event(2, "20")
        c.mkdir("2003", "1000", "Other")
        c.event(17, "2003")
        c.put("21", "2003", "poster.jpg")
        c.event(2, "21")
        rep = self.tick()
        self.assertEqual(rep.exit_code, 0, rep.error)
        self.assertEqual(self.local()["Show/Season 1/E01-thumb.jpg"], b"content-20")
        self.assertEqual(self.local()["Other/poster.jpg"], b"content-21")
        self.assertIn("20", [f[0] for f in self.cache()["meta_files"]])
        self.assertIn(".jpg", self.cache()["meta_exts"])
        # 云端删除：本地保留，清单移除
        c.event(22, "20")
        del c.files["20"]
        rep = self.tick()
        self.assertEqual((rep.strm_delete, self.local()["Show/Season 1/E01-thumb.jpg"]), (0, b"content-20"))
        self.assertNotIn("20", [f[0] for f in self.cache()["meta_files"]])

    def test_life_move_out_drops_list_entry(self) -> None:
        self.sync()
        self.cloud.files["13"] = ("999", "tvshow.nfo", b"content-13")  # 移到监控范围外
        self.cloud.event(6, "13")
        self.tick()
        self.assertNotIn("13", [f[0] for f in self.cache()["meta_files"]])
        self.assertIn("Show/tvshow.nfo", self.local())

    def test_disabled_mapping_ignores_other_mapping_switch(self) -> None:
        self.raw["mappings"][0]["metadata"] = False
        self.raw["mappings"].append({"name": "z", "cloud": "3000", "local_root": str(self.tmp / "other")})
        self.cloud.put("30", "3000", "z.nfo")
        self.sync()
        self.cloud.eid += 1
        self.cloud.events.append(LifeEvent(self.cloud.eid, 2, "55", "2000", "poster.jpg", "", 0, "", 1_800_000_000, None))
        self.cloud.put("31", "3000", "w.nfo")
        self.cloud.event(2, "31")
        self.tick()
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            reasons = [r[0] for r in conn.execute("SELECT reason FROM life_pending_pull")]
        finally:
            conn.close()
        self.assertIn("ambiguous_kind", reasons)  # 与未开启元数据时一致

    def test_partial_list_is_dropped_when_disabled(self) -> None:
        self.raw["metadata"]["enabled"] = False
        self.sync()
        self.raw["metadata"]["enabled"] = True
        self.cloud.put("22", "2000", "banner.jpg")
        self.cloud.event(2, "22")
        self.tick()
        self.assertEqual((self.cache()["meta_exts"], [f[0] for f in self.cache()["meta_files"]]), ([], ["22"]))
        self.raw["metadata"]["enabled"] = False
        self.sync()
        self.assertNotIn("meta_files", self.cache())

    def test_metadata_stage_errors_do_not_change_sync_result(self) -> None:
        import hub115.sync as sync_mod

        real, calls = sync_mod.hub_write_lock, []

        def _busy_second(*a, **k):
            calls.append(1)
            if len(calls) == 2:
                raise WriteLockBusyError("busy")
            return real(*a, **k)

        self.raw["subtitles"] = {"enabled": False}
        with patch.object(sync_mod, "hub_write_lock", _busy_second):
            self.sync()
        self.assertEqual((len(calls), self.cloud.downloads), (2, []))
        (self.cfg.db_path.parent / "hub115.db.metadata_retry.json").mkdir()
        self.cloud.on_download = lambda fid, data: b""
        self.sync()

    def test_life_fatal_error_is_not_recorded_as_ok(self) -> None:
        def _fatal(fid: str, data: bytes) -> bytes:
            raise BatchFatalError("risk")

        self.sync()
        self.cloud.put("22", "2000", "banner.jpg")
        self.cloud.event(2, "22")
        self.cloud.on_download = _fatal
        self.tick()
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            status = conn.execute("SELECT status FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(status, "partial")

    def test_life_event_without_size_is_relisted(self) -> None:
        self.sync()
        self.cloud.put("22", "2000", "banner.jpg")
        self.cloud.event(2, "22", size=0)
        self.tick()
        self.assertNotIn("Show/banner.jpg", self.local())
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            conn.execute("UPDATE life_pending_pull SET next_try_at = 0")
            conn.commit()
        finally:
            conn.close()
        self.tick()
        self.tick()
        self.assertEqual(self.local()["Show/banner.jpg"], b"content-22")

    def test_move_from_uncovered_mapping_narrows_coverage(self) -> None:
        other = self.tmp / "other"
        self.raw["mappings"].append({"name": "off", "cloud": "3000", "local_root": str(other), "metadata": False})
        self.cloud.mkdir("3001", "3000", "Moved")
        self.cloud.put("30", "3001", "M.mkv")
        self.cloud.put("31", "3001", "movie.nfo")
        self.sync()
        self.cloud.dirs["3001"] = ("1000", "Moved")
        self.cloud.event(6, "3001")
        self.tick()
        self.assertNotIn("Moved/movie.nfo", self.local())
        rep = self.sync()
        self.assertIn("尚未覆盖元数据", self.warnings(rep))
        self.sync(fresh=True)
        self.assertEqual(self.local()["Moved/movie.nfo"], b"content-31")

    def test_mapping_without_hard_links_does_not_keep_the_shared_limit(self) -> None:
        other = self.tmp / "other"
        self.raw["mappings"].append({"name": "z", "cloud": "3000", "local_root": str(other)})
        self.cloud.put("30", "3000", "z.nfo")
        self.raw["metadata"]["max_downloads_per_run"] = 1
        real_link = os.link

        def _link(src, dst):
            if str(dst).startswith(str(self.root)):
                raise OSError(errno.ENOTSUP, "no hard links")
            real_link(src, dst)

        with patch("os.link", _link):
            self.sync()
            self.sync()
        self.assertEqual((other / "z.nfo").read_bytes(), b"content-30")

    def test_life_move_out_without_name_drops_list_entry(self) -> None:
        self.sync()
        self.cloud.eid += 1
        self.cloud.events.append(LifeEvent(self.cloud.eid, 6, "13", "999", "", "", 0, "", 1_800_000_000, False))
        self.tick()
        self.assertNotIn("13", [f[0] for f in self.cache()["meta_files"]])

    def test_unrelated_metadata_move_does_not_need_the_tree_cache(self) -> None:
        self.raw["mappings"].append({"name": "z", "cloud": "3000", "local_root": str(self.tmp / "other")})
        self.cloud.put("30", "3000", "z.nfo")
        self.sync()
        tree_cache_path(self.cfg, "z").write_bytes(b"broken")
        self.cloud.files["77"] = ("999", "elsewhere.nfo", b"x")
        self.cloud.event(6, "77")
        rep = self.tick()
        self.assertEqual((rep.error, rep.outside_purged), ("", 1))

    def test_files_written_before_a_fatal_error_still_reach_emby(self) -> None:
        self.raw["emby"] = {"enabled": True, "url": "http://127.0.0.1:1", "api_key": "stub"}
        queued: list[str] = []

        def _enqueue(_q, _conn, items, **_k):
            queued.extend(str(i[0]) for i in items)

        def _second_is_fatal(fid: str, data: bytes) -> bytes:
            if fid == "14":
                raise BatchFatalError("risk")
            return data

        self.sync()
        self.cloud.put("22", "2001", "E01-thumb.jpg")
        (self.root / "Show" / "poster.JPG").unlink()
        self.cloud.on_download = _second_is_fatal
        self.cloud.downloads.clear()
        with patch("hub115.sync.emby.EmbyQueue.enqueue_rel_items", _enqueue):
            rep = run_sync(self.cfg, apply=True, force_refresh=True, logger=self.logs.append)
        self.assertNotEqual(rep.exit_code, 0)
        self.assertEqual(self.cloud.downloads, ["22", "14"])
        self.assertIn("Show/Season 1", queued)

    def test_no_subs_run_still_drops_disabled_entries_from_cache(self) -> None:
        self.sync()
        self.raw["metadata"]["enabled"] = False
        run_sync(self.cfg, apply=True, no_subs=True, logger=self.logs.append)
        self.assertFalse(self.cache().get("meta_files"))

    def test_life_move_out_with_new_extension_drops_list_entry(self) -> None:
        self.sync()
        self.cloud.files["13"] = ("999", "tvshow.txt", b"content-13")
        self.cloud.event(6, "13")
        self.tick()
        (self.root / "Show" / "tvshow.nfo").unlink()
        self.sync()
        self.assertNotIn("Show/tvshow.nfo", self.local())

    def test_life_delete_without_parent_drops_list_entry(self) -> None:
        self.sync()
        self.tick()
        for fid, parent in (("13", ""), ("14", "0")):
            self.cloud.eid += 1
            self.cloud.events.append(LifeEvent(self.cloud.eid, 22, fid, parent, "", "", 0, "", 1_800_000_000, False))
            del self.cloud.files[fid]
        self.tick()
        self.assertEqual([f[0] for f in self.cache()["meta_files"]], ["12"])

    def test_unloadable_metadata_cache_does_not_stall_life(self) -> None:
        self.raw["subtitles"] = {"enabled": False}
        self.raw["mappings"].append({"name": "z", "cloud": "3000", "local_root": str(self.tmp / "other")})
        self.cloud.put("30", "3000", "z.jpg")
        self.sync()
        self.tick()
        for exts in ([".nfo"], [".nfo", ".jpg"]):  # 收窄后的旧扩展名；以及仅缺字幕清单
            self.raw["metadata"]["exts"] = exts
            self.raw["subtitles"] = {"enabled": True}
            self.cloud.eid += 1
            self.cloud.events.append(LifeEvent(self.cloud.eid, 6, "30", "999", "", "", 0, "", 1_800_000_000, False))
            rep = self.tick()
            self.assertEqual((rep.error, rep.outside_purged), ("", 1))

    def test_retry_record_never_overwrites_the_database(self) -> None:
        self.raw["db_path"] = "data/metadata_retry.json"
        self.cloud.on_download = lambda fid, data: b"" if fid == "12" else data
        self.sync()
        self.assertTrue(self.cfg.db_path.read_bytes().startswith(b"SQLite format 3"))

    def test_config(self) -> None:
        self.raw["metadata"] = {"enabled": True, "exts": ["strm"]}
        with self.assertRaises(ConfigError):
            _ = self.cfg
        self.raw["metadata"] = {"exts": ["nfo", "srt", "mkv"]}
        cfg = self.cfg
        self.assertEqual(cfg.metadata_exts(cfg.mappings[0]), frozenset())  # 默认关闭
        self.raw["mappings"][0]["metadata"] = True
        cfg = self.cfg
        self.assertEqual(cfg.metadata_exts(cfg.mappings[0]), frozenset({".nfo"}))
        self.assertTrue(any("重叠" in w for w in cfg.warnings))


if __name__ == "__main__":
    unittest.main()
