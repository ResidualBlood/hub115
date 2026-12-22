# -*- coding: utf-8 -*-
"""Emby 删片联动：只删用户明确删除且身份逐项一致的受管文件；其余一律不删、可见、不重发。"""

from __future__ import annotations

import http.client
import json
import logging
import os
import shutil
import tempfile
import threading
import time
import unittest
import urllib.parse
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from api115.pickcode import id_to_pickcode
from hub115.core.config import ConfigError, EmbyDeleteCfg, MappingCfg, load_config
from hub115.core.db import connect, fs_ops_has_pending, mapping_set_life_cursor
from hub115.drive import DriveService, apply_pending_fs_ops
from hub115.drive import embydelete
from hub115.drive.embydelete import EmbyDeleteService, parse_payload
from hub115.sync.remote import RemoteTree, save_tree_cache
from hub115.web.config_store import ConfigStore
from hub115.web.server import WebApp, _make_handler, _Server, effective_settings
from test_life_per_mapping_trip import _Env
from test_pr7_life_consistency_guards import _make_cfg, _rf, _seed

_TOKEN = "unit-test-token-0123456789"
# 目录 cid -> (父 cid, 名称)；1000 是映射 shows 的根
_DIRS = {
    "1000": ("0", "shows"), "2001": ("1000", "Show"), "3001": ("2001", "Season 1"), "3002": ("2001", "Season 2"),
    "2100": ("1000", "Film"), "5000": ("0", "elsewhere"),
}
# fid -> (父 cid, 名称)
_FILES = {
    "11": ("3001", "E1.mkv"), "12": ("3001", "E2.mkv"), "13": ("3001", "E1.zh.srt"), "21": ("3002", "E1.mkv"),
    "31": ("2100", "Film.1080p.mkv"), "32": ("2100", "Film.2160p.mkv"),
    "33": ("2100", "Film.1080p.zh.srt"), "34": ("2100", "Film.2160p.zh.srt"),
}


def _pc(fid: str) -> str:
    return id_to_pickcode(int(fid), prefix="a")


def _sha(fid: str) -> str:
    return fid.rjust(40, "A")


class _Cloud:
    """115 桩：同时充当客户端；hook 用来模拟超时、部分成功等。"""

    has_open = False

    def __init__(self) -> None:
        self.dirs = dict(_DIRS)
        self.files = {
            fid: {"id": fid, "parent_id": pid, "name": nm, "is_dir": False, "size": 1024, "sha1": _sha(fid), "pickcode": _pc(fid), "mtime": 1}
            for fid, (pid, nm) in _FILES.items()
        }
        self.trash: list[dict] = []
        self.deleted: list[str] = []
        self.before = self.after = lambda: None

    def list_dir_children(self, cid, **_k):
        if cid not in self.dirs and cid != "0":
            raise FileNotFoundError(cid)
        subs = [
            {"id": c, "parent_id": p, "name": n, "is_dir": True, "size": 0, "sha1": "", "pickcode": "fa", "mtime": 1}
            for c, (p, n) in self.dirs.items() if p == cid
        ]
        return subs + [dict(f) for f in self.files.values() if f["parent_id"] == cid]

    def get_dir_ancestors(self, cid):
        out = []
        while cid != "0":
            pid, name = self.dirs[cid]
            out.insert(0, (cid, name))
            cid = pid
        return out

    def batch_delete(self, fids, **_k):
        self.before()
        for fid in fids:
            f = self.files.pop(fid)
            self.deleted.append(fid)
            self.trash.insert(0, {**f, "cid": f["parent_id"], "dtime": int(time.time())})
        self.after()
        return {"deleted_fids": list(fids)}

    def recycle_list(self, offset=0, limit=200):
        return {"items": self.trash[offset:offset + limit], "total": len(self.trash)}


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.root = self.tmp / "strm" / "shows"
        self.mapping = MappingCfg(name="shows", cloud="1000", local_root=self.root, emby_root="/emby/shows", emby_delete=True)
        cfg = _make_cfg(self.tmp, mappings=(self.mapping,), max_del=1, subs=True)
        self.cfg = replace(cfg, emby_delete=EmbyDeleteCfg(enabled=True, token=_TOKEN))
        _seed(self.cfg, self.mapping, {}, cid="1000")
        self.cloud = _Cloud()
        for fid, (pid, name) in _FILES.items():
            self.add_row(fid, pid, name)
        inside = {c: d for c, d in _DIRS.items() if c not in ("1000", "5000")}
        parts = {c: tuple(self.rel_dir(c).split("/")) for c in inside}
        assert save_tree_cache(self.cfg, RemoteTree(
            mapping=self.mapping, scan_cid="1000", scan_path="/shows", dirs={c: (p, n, parts[c]) for c, (p, n) in inside.items()},
            all_descendant_cids=set(inside), unresolved_fids=set(), reported_count=len(_FILES), listed_count=len(_FILES),
            files={
                fid: replace(_rf(fid, pid, nm, "subtitle" if nm.endswith(".srt") else "video"), sha1=_sha(fid), pickcode=_pc(fid), dir_parts=parts[pid])
                for fid, (pid, nm) in _FILES.items()
            },
            complete=True, snapshot_at=1_700_000_000, life_cursor=100, subs_complete=True,
        ))
        p = patch("hub115.drive.service.create_client", lambda **_k: (self.cloud, SimpleNamespace(pause=None)))
        p.start()
        self.addCleanup(p.stop)
        self.drive = DriveService(lambda: self.cfg)
        self.addCleanup(self.drive.close)
        self.log = logging.getLogger("test-embydel")
        self.svc = self.restart()
        self.item_seq = 0

    def restart(self) -> EmbyDeleteService:
        svc = EmbyDeleteService(lambda: self.cfg, self.drive, self.busy, self.log)
        svc.sync = lambda: None  # 由用例驱动 tick，不起线程
        return svc

    def busy(self) -> bool:
        return self.query(fs_ops_has_pending)

    def query(self, fn):
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            return fn(conn)
        finally:
            conn.close()

    @staticmethod
    def rel_dir(pid: str) -> str:
        names = []
        while pid != "1000":
            pid, name = _DIRS[pid]
            names.insert(0, name)
        return "/".join(names)

    def local(self, fid: str) -> str:
        pid, name = _FILES[fid]
        base = f"{self.rel_dir(pid)}/{name}"
        return base if name.endswith(".srt") else base[:-4] + ".strm"

    def url(self, fid: str) -> str:
        return f"http://127.0.0.1:8098/d/{_pc(fid)}/{_sha(fid)}/{urllib.parse.quote(_FILES[fid][1])}"

    def add_row(self, fid: str, pid: str, name: str) -> None:
        local, video = self.local(fid), not name.endswith(".srt")
        path = self.root / local
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.url(fid) + "\n" if video else "sub", encoding="utf-8")
        self.query(lambda c: c.execute(
            "INSERT INTO master_files(fid, mapping_id, parent_cid, pickcode, sha1, size, name, ext, rel_path, file_type, "
            "local_rel, local_key, state, first_seen_run, last_seen_run, updated_at) "
            "VALUES (?, (SELECT id FROM mappings WHERE name='shows'), ?, ?, ?, 1024, ?, ?, ?, ?, ?, ?, 'synced', 1, 1, '')",
            (fid, pid, _pc(fid), _sha(fid), name, name[-4:], f"{self.rel_dir(pid)}/{name}", "video" if video else "subtitle",
             local, local.lower()),
        ))

    # ---- 事件
    def event(self, kind: str, rel: str, fids=(), *, event: str = "deep.delete", item_id: str = "", **item) -> dict:
        self.item_seq += 1
        lines = "\n".join(self.url(f) if f in _FILES else f for f in fids)
        return {
            "Event": event, "Title": "t", "Description": f"Item Name:\nX\n\nItem Path:\n/x\n\nMount Paths:\n{lines}" if fids else "",
            "Item": {"Type": kind, "Path": f"/emby/shows/{rel}", "Id": item_id or f"i{self.item_seq}", "Name": "X", **item},
        }

    def send(self, *a, **k) -> str:
        code, out = self.svc.receive(self.event(*a, **k))
        self.assertEqual(code, 200)
        return out["result"]

    def unlink(self, *fids: str) -> None:
        for fid in fids:
            (self.root / self.local(fid)).unlink()

    def advance(self, seconds: float, *keys: str) -> None:
        """把台账时间整体拨旧，等价于时间流逝；at 要与真实文件时间比较，默认不动。"""
        with self.svc._edit() as st:
            for r in st["records"]:
                for k in ("updated", "not_before", *keys):
                    r[k] -= seconds
                for f in r["files"]:
                    if "sent_at" in f:
                        f["sent_at"] -= seconds
            for q in st["quota"]:
                q[0] -= seconds
        for t in self.cloud.trash:
            t["dtime"] -= int(seconds)

    def run_batch(self) -> None:
        with patch.object(embydelete, "_QUIET", 0):
            self.svc.tick()

    def recs(self) -> list[dict]:
        return sorted(self.svc.status()["records"], key=lambda r: r["id"])

    def states(self) -> list[str]:
        return [r["state"] for r in self.recs()]

    def refused(self, state: str = "skipped", needle: str = "") -> None:
        """跑一批后什么都没删，且原因可见。"""
        self.run_batch()
        self.assertEqual(self.cloud.deleted, [])
        self.assertEqual(self.states(), [state])
        self.assertIn(needle, self.recs()[0]["reason"])


class TestDelete(_Base):
    def test_episode_with_its_subtitle_goes_to_trash_and_local_side_settles(self) -> None:
        self.unlink("11", "13")
        self.assertEqual(self.send("Episode", self.local("11"), ["11"]), "queued")
        self.svc.tick()
        self.assertEqual(self.cloud.deleted, [])  # 静默期内不动
        self.run_batch()
        self.assertEqual(sorted(self.cloud.deleted), ["11", "13"])
        self.assertEqual(self.states(), ["done"])
        with patch("hub115.sync.emby.EmbyClient", side_effect=AssertionError("不应再通知 Emby"), create=True):
            apply_pending_fs_ops(self.cfg)
        self.assertEqual(self.recs()[0]["local_state"], "applied")  # 按确认数放行，小库不熔断
        left = self.query(lambda c: sorted(r[0] for r in c.execute("SELECT fid FROM master_files WHERE fid GLOB '[0-9]*'")))
        self.assertEqual(left, ["12", "21", "31", "32", "33", "34"])
        self.assertEqual(self.query(lambda c: c.execute("SELECT life_flag FROM mappings").fetchone()[0]), "")

    def test_one_version_leaves_the_other_version_and_its_subtitle(self) -> None:
        # Emby 把整个电影目录清掉了，但事件只列出一个版本
        self.unlink("31", "32", "33", "34")
        self.send("Movie", self.local("31"), ["31"])
        self.run_batch()
        self.assertEqual(sorted(self.cloud.deleted), ["31", "33"])

    def test_event_listing_all_versions_deletes_only_the_item(self) -> None:
        self.unlink("31")
        self.send("Movie", self.local("31"), ["31", "32"])
        self.run_batch()
        self.assertEqual(self.cloud.deleted, ["31"])

    def test_series_deletes_listed_files_only(self) -> None:
        self.unlink("11", "12", "13", "21")
        self.send("Series", "Show", ["11", "21"])
        self.run_batch()
        self.assertEqual(sorted(self.cloud.deleted), ["11", "13", "21"])

    def test_same_season_episodes_deleted_one_after_another(self) -> None:
        self.unlink("11", "13")
        self.send("Episode", self.local("11"), ["11"])
        self.run_batch()
        self.unlink("12")
        self.send("Episode", self.local("12"), ["12"])
        apply_pending_fs_ops(self.cfg)  # 前一集的联动把后一集的 STRM 补了回来
        self.assertTrue((self.root / self.local("12")).exists())
        self.run_batch()
        self.assertEqual(sorted(self.cloud.deleted), ["11", "12", "13"])
        apply_pending_fs_ops(self.cfg)
        self.assertFalse((self.root / self.local("12")).exists())

    def test_cookie_only_account_can_delete(self) -> None:
        self.assertTrue(self.cfg.account.cookie_only)
        self.unlink("12")
        self.send("Episode", self.local("12"), ["12"])
        self.run_batch()
        self.assertEqual(self.cloud.deleted, ["12"])

    def test_overlapping_and_repeated_events_delete_once(self) -> None:
        self.unlink("11", "12", "13", "21")
        ev = self.event("Series", "Show", ["11", "12", "21"], item_id="s")
        self.assertEqual([self.svc.receive(ev)[1]["result"] for _ in range(3)], ["queued", "duplicate", "duplicate"])
        self.send("Season", "Show/Season 1", ["11", "12"])
        self.send("Episode", self.local("11"), ["11"])
        self.run_batch()
        self.assertEqual(sorted(self.cloud.deleted), ["11", "12", "13", "21"])
        self.assertEqual(self.states(), ["done", "skipped", "skipped"])
        self.assertEqual(self.svc.receive(ev)[1]["result"], "duplicate")
        apply_pending_fs_ops(self.cfg)
        self.advance(3600)
        self.svc.receive(ev)
        self.run_batch()
        self.assertEqual(len(self.cloud.deleted), 4)


class TestRefuse(_Base):
    def test_types_paths_and_switches_are_ignored(self) -> None:
        ep = self.local("11")
        for kind in ("Folder", "CollectionFolder", "Video", "BoxSet", "", "movie", None):
            self.assertEqual(self.send(kind, ep, ["11"]), "ignored", kind)
        for rel in ("", "../shows/" + ep, "Show/../" + ep, "Show//Season 1/E1.strm", "./" + ep, "Show\\E1.strm", "a\0b.strm", "Film/x.mkv"):
            self.assertEqual(self.send("Movie", rel, ["11"]), "ignored", rel)
        for path in ("/emby/shows2/" + ep, "/emby/shows", "/other/E1.strm", "E1.strm", None):
            self.assertEqual(self.send("Episode", "", ["11"], Path=path), "ignored", path)
        self.assertEqual(self.send("Series", "", ["11"]), "ignored")
        self.assertEqual(self.svc.receive({"Event": "playback.start"})[1]["result"], "ignored")
        for m in (replace(self.mapping, emby_delete=False), replace(self.mapping, enabled=False)):
            self.cfg = replace(self.cfg, mappings=(m,))
            self.assertEqual(self.send("Episode", ep, ["11"]), "ignored")
        self.assertFalse((self.tmp / "data" / "emby_delete.json").exists())

    def test_path_hitting_two_mappings_is_ignored(self) -> None:
        other = MappingCfg(name="b", cloud="5000", local_root=self.tmp / "b", emby_root="/emby", emby_delete=True)
        self.cfg = replace(self.cfg, mappings=(self.mapping, other))
        self.assertEqual(self.send("Episode", self.local("11"), ["11"]), "ignored")

    def test_strm_still_present(self) -> None:
        self.send("Episode", self.local("11"), ["11"])
        self.refused(needle="仍然存在")

    def test_strm_rewritten_to_another_file_after_event(self) -> None:
        self.send("Episode", self.local("11"), ["11"])
        (self.root / self.local("11")).write_text(self.url("12"), encoding="utf-8")
        self.refused(needle="仍然存在")

    def test_replaced_file_with_same_name_in_database(self) -> None:
        # 洗版：路径没变，索引库已经指向新文件，事件说的是旧文件
        self.unlink("11")
        self.send("Episode", self.local("11"), [self.url("11").replace(_sha("11"), "B" * 40)])
        self.refused(needle="不是同一个")

    def test_stale_database_and_cloud_changes(self) -> None:
        def cloud_file(**kw):
            return lambda: self.cloud.files["12"].update(kw)

        cases = {
            "替换内容": cloud_file(sha1="B" * 40), "换了 pickcode": cloud_file(pickcode=_pc("99")), "云端改名": cloud_file(name="E9.mkv"),
            "移到别处": cloud_file(parent_id="5000"), "同名新文件": cloud_file(id="77"), "云端已删": lambda: self.cloud.files.pop("12"),
            "变成目录": cloud_file(is_dir=True),
            "父目录移出映射": lambda: self.cloud.dirs.update({"2001": ("5000", "Show")}),
            "父目录改名": lambda: self.cloud.dirs.update({"3001": ("2001", "S01")}),
            "父目录已删": lambda: self.cloud.dirs.pop("3001"),
        }
        files, dirs = {k: dict(v) for k, v in self.cloud.files.items()}, dict(self.cloud.dirs)
        self.unlink("12")
        for name, change in cases.items():
            with self.subTest(name):
                self.cloud.files, self.cloud.dirs = {k: dict(v) for k, v in files.items()}, dict(dirs)
                (self.tmp / "data" / "emby_delete.json").unlink(missing_ok=True)
                self.svc = self.restart()
                self.drive.get_ancestors_pairs("3001")  # 预热路径缓存，核对必须回源
                change()
                self.send("Episode", self.local("12"), ["12"])
                self.refused(needle="云端")

    def test_rows_that_are_not_plain_synced(self) -> None:
        for sql in ("state = 'legacy'", "state = 'conflict'", "sha1 = ''", "pickcode = ''", "fid = '__relocated__:1:12'"):
            with self.subTest(sql):
                self.setUp()
                self.unlink("12")
                self.query(lambda c, s=sql: c.execute(f"UPDATE master_files SET {s} WHERE fid = '12'"))
                self.send("Episode", self.local("12"), ["12"])
                self.refused()

    def test_series_with_unmanaged_item_is_not_partially_deleted(self) -> None:
        self.unlink("11", "12", "13")
        for extra in ("http://127.0.0.1:8098/d/" + _pc("99") + "/" + "C" * 40 + "/z.mkv", "/mnt/disk/z.mkv"):
            with self.subTest(extra):
                (self.tmp / "data" / "emby_delete.json").unlink(missing_ok=True)
                self.svc = self.restart()
                self.send("Season", "Show/Season 1", ["11", "12", extra])
                self.refused(needle="找不到")

    def test_file_shared_by_two_mappings(self) -> None:
        # 停用的映射也算引用
        other = MappingCfg(name="all", cloud="2001", local_root=self.tmp / "all", enabled=False)
        self.cfg = replace(self.cfg, mappings=(self.mapping, other))
        self.unlink("12")
        self.send("Episode", self.local("12"), ["12"])
        self.refused(needle="多个映射")

    def test_offline_disk_never_deletes(self) -> None:
        shutil.rmtree(self.root)
        for kind, rel, fids in (("Episode", self.local("11"), ["11"]), ("Movie", self.local("31"), ["31"])):
            self.send(kind, rel, fids)
            self.svc.receive(self.event(kind, rel, event="library.deleted"))
        self.root.mkdir()
        self.run_batch()
        self.assertEqual((self.cloud.deleted, self.states()), ([], ["held", "held"]))
        self.assertIn("媒体盘", self.recs()[0]["reason"])


class TestNativeAndConfirm(_Base):
    def test_native_event_from_hub_rewrite_or_migration_leaves_no_record(self) -> None:
        self.send("Episode", self.local("11"), event="library.deleted")  # 重写：STRM 还在
        self.unlink("12")
        self.query(lambda c: c.execute("UPDATE master_files SET local_rel = 'New/E2.strm', local_key = 'new/e2.strm' WHERE fid = '12'"))
        self.send("Episode", self.local("12"), event="library.deleted")  # 迁移：索引库已指向新路径
        self.unlink("21")
        self.send("Season", "Show/Season 1", event="library.deleted")  # 目录里还有 STRM
        self.run_batch()
        self.assertEqual((self.cloud.deleted, self.recs()), ([], []))

    def test_native_event_waits_for_human_and_is_checked_again(self) -> None:
        self.unlink("12", "21")
        self.send("Episode", self.local("12"), event="library.deleted")
        self.send("Season", "Show/Season 2", event="library.deleted")
        self.run_batch()
        self.assertEqual((self.cloud.deleted, self.states()), ([], ["held", "held"]))
        self.assertEqual([f["name"] for f in self.recs()[0]["files"]], ["E2.mkv"])
        self.cloud.files["21"]["sha1"] = "B" * 40
        self.assertEqual(self.svc.decide([1, 2], "confirm"), 2)
        self.svc.tick()
        self.assertEqual((self.cloud.deleted, self.states()), (["12"], ["done", "skipped"]))
        self.assertEqual(self.svc.status()["used_today"], 0)

    def test_plugin_event_upgrades_native_one_and_dismiss_keeps_files(self) -> None:
        self.unlink("12", "21")
        self.send("Episode", self.local("12"), event="library.deleted", item_id="a")
        self.assertEqual(self.send("Episode", self.local("12"), ["12"], item_id="a"), "upgraded")
        self.assertEqual(self.send("Episode", self.local("12"), event="library.deleted", item_id="a"), "duplicate")
        self.send("Episode", self.local("21"), event="library.deleted")
        self.run_batch()
        self.svc.decide([2], "dismiss")
        self.svc.tick()
        self.assertEqual((self.cloud.deleted, self.states()), (["12"], ["done", "dismissed"]))

    def test_plugin_event_without_evidence_is_held(self) -> None:
        self.unlink("12")
        self.send("Episode", self.local("12"), ["/mnt/disk/z.mkv"])
        self.refused("held", "未附带")


class TestLimits(_Base):
    def limits(self, event: int, day: int) -> None:
        self.cfg = replace(self.cfg, emby_delete=replace(self.cfg.emby_delete, max_files_per_event=event, max_files_per_day=day))

    def test_single_event_over_limit(self) -> None:
        self.limits(2, 100)
        self.unlink("11", "12", "13")
        self.send("Season", "Show/Season 1", ["11", "12"])
        self.refused("held", "超过上限 2")
        self.svc.decide([1], "confirm")
        self.svc.tick()
        self.assertEqual(sorted(self.cloud.deleted), ["11", "12", "13"])

    def test_storm_holds_whole_batch_and_keeps_holding(self) -> None:
        self.limits(100, 2)
        self.unlink("21")
        self.send("Episode", self.local("21"), ["21"])
        self.run_batch()
        self.assertEqual(self.cloud.deleted, ["21"])
        apply_pending_fs_ops(self.cfg)
        self.unlink("11", "13")
        self.send("Episode", self.local("11"), ["11"])
        self.run_batch()
        self.unlink("31")
        self.send("Movie", self.local("31"), ["31"])  # 单看不超限，但风暴还没处理完
        self.run_batch()
        self.assertEqual((self.cloud.deleted, self.states()), (["21"], ["done", "held", "held"]))
        self.assertIn("累计 4 个文件", self.recs()[2]["reason"])
        self.advance(90000, "at")
        self.svc.decide([3], "dismiss")
        self.assertEqual(self.svc.status()["used_today"], 0)

    def test_queue_overflow_is_rejected_and_counted(self) -> None:
        with patch.object(embydelete, "_MAX_ACTIVE", 1):
            self.send("Episode", self.local("11"), ["11"])
            code, _ = self.svc.receive(self.event("Episode", self.local("12"), ["12"]))
        self.assertEqual((code, self.svc.status()["rejected"]), (429, 1))

    def test_stale_queue_needs_confirmation(self) -> None:
        self.unlink("12")
        self.send("Episode", self.local("12"), ["12"])
        self.advance(90000, "at")
        self.refused("held", "24 小时")


class TestUncertain(_Base):
    def start(self, *fids: str) -> None:
        self.unlink(*fids)
        for f in fids:
            self.send("Episode", self.local(f), [f])

    def break_at(self, when: str, exc: BaseException) -> None:
        def boom() -> None:
            setattr(self.cloud, when, lambda: None)
            raise exc
        setattr(self.cloud, when, boom)

    def verify(self) -> None:
        self.svc = self.restart()  # 进程重启后从台账继续
        self.svc.tick()
        self.advance(70)
        self.svc.tick()

    def test_timeout_after_115_deleted(self) -> None:
        self.start("12")
        self.break_at("after", TimeoutError("read timed out"))
        self.run_batch()
        self.assertEqual(self.states(), ["running"])
        self.verify()
        self.assertEqual((self.cloud.deleted, self.states()), (["12"], ["done"]))
        apply_pending_fs_ops(self.cfg)  # 补记的联动清掉索引库记录
        self.assertEqual(self.query(lambda c: c.execute("SELECT count(*) FROM master_files WHERE fid = '12'").fetchone()[0]), 0)

    def test_timeout_and_not_deleted_is_held_not_resent(self) -> None:
        self.start("12")
        self.break_at("before", TimeoutError("read timed out"))
        self.run_batch()
        self.verify()
        self.assertEqual((self.cloud.deleted, self.states()), ([], ["held"]))
        self.assertIn("仍在云端", self.recs()[0]["reason"])
        self.svc.decide([1], "confirm")
        self.svc.tick()
        self.assertEqual((self.cloud.deleted, self.states()), (["12"], ["done"]))

    def test_vanished_without_trace_is_held(self) -> None:
        self.start("12")
        self.break_at("after", TimeoutError())
        self.run_batch()
        self.cloud.trash[0]["name"] = "other.mkv"
        self.verify()
        self.assertEqual(self.states(), ["held"])
        self.assertFalse(self.busy())  # 没证据就不补联动

    def test_crash_before_and_after_the_request(self) -> None:
        for when, state, deleted in (("before", "held", []), ("after", "done", ["12"])):
            with self.subTest(when):
                self.setUp()
                self.start("12")
                self.break_at(when, KeyboardInterrupt())
                with self.assertRaises(KeyboardInterrupt):
                    self.run_batch()
                self.verify()
                self.assertEqual((self.cloud.deleted, self.states()), (deleted, [state]))

    def test_partial_result_settles_per_file(self) -> None:
        self.start("12", "21")
        real = self.cloud.batch_delete

        def partial(fids, **_k):
            from api115.errors import PartialBatchError
            real(fids[:1])
            raise PartialBatchError("half", partial_result={"deleted_fids": list(fids[:1])})
        self.cloud.batch_delete = partial
        self.run_batch()
        self.assertEqual(sorted(self.states()), ["done", "running"])
        apply_pending_fs_ops(self.cfg)
        self.verify()
        self.assertEqual((len(self.cloud.deleted), sorted(self.states())), (1, ["done", "held"]))

    def test_not_executed_is_retried_and_change_during_check_aborts(self) -> None:
        self.start("12")
        real = self.drive.delete
        with patch.object(self.drive, "delete", side_effect=embydelete.DriveConflictError("账号锁占用")):
            self.run_batch()
        self.assertEqual(self.states(), ["queued"])
        self.assertIn("账号锁占用", self.recs()[0]["reason"])

        def racing(**kw):  # 核对完、提交前同步任务把索引库改了
            self.query(lambda c: c.execute("UPDATE master_files SET sha1 = ? WHERE fid = '12'", ("B" * 40,)))
            return real(**kw)
        with patch.object(self.drive, "delete", racing):
            self.advance(70)
            self.run_batch()
        self.assertEqual((self.cloud.deleted, self.states()), ([], ["queued"]))
        self.advance(70)
        self.run_batch()
        self.assertEqual((self.cloud.deleted, self.states()), ([], ["skipped"]))

    def test_switched_off_or_busy_or_unwritable(self) -> None:
        self.start("12")
        with patch.object(self.svc, "_busy", return_value=True):
            self.run_batch()
        self.assertEqual(self.states(), ["queued"])
        with patch.object(embydelete, "atomic_write_bytes", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.svc.receive(self.event("Episode", self.local("21"), ["21"]))
            with self.assertRaises(OSError):
                self.run_batch()
        self.assertEqual((self.cloud.deleted, self.states()), ([], ["queued"]))  # 记不了账就不删
        self.cfg = replace(self.cfg, emby_delete=replace(self.cfg.emby_delete, enabled=False))
        self.svc.tick()
        self.assertEqual((self.cloud.deleted, self.states()), ([], ["skipped"]))


class TestRaces(_Base):
    """核对与提交之间、线程与接收之间、重试之间的时序。"""

    start, break_at, verify = TestUncertain.start, TestUncertain.break_at, TestUncertain.verify

    def test_subtitle_kept_by_emby_and_edited_later_stays(self) -> None:
        self.unlink("11")
        self.send("Episode", self.local("11"), ["11"])
        (self.root / self.local("13")).write_text("edited", encoding="utf-8")
        self.run_batch()
        self.assertEqual(self.cloud.deleted, ["11"])

    def test_strm_put_back_by_someone_else_is_respected(self) -> None:
        self.start("12")
        (self.root / self.local("12")).write_text(self.url("12") + "\n", encoding="utf-8")
        self.refused(needle="仍然存在")

    def test_cloud_change_between_check_and_submit(self) -> None:
        for name, change in {
            "移走": lambda: self.cloud.files["12"].update(parent_id="5000"),
            "联动未完成": lambda: self.drive._record_and_kick(op="move", payload={"items": []}, controlled=True),
        }.items():
            with self.subTest(name):
                self.setUp()
                self.start("12")

                def racing(_change=change, **kw):
                    _change()
                    return DriveService.delete(self.drive, **kw)
                with patch.object(self.drive, "delete", racing):
                    self.run_batch()
                self.assertEqual((self.cloud.deleted, self.states()), ([], ["queued"]))

    def test_roots_come_from_config_as_well(self) -> None:
        self.start("12")
        for cloud in ("115://2001", "https://115.com/?cid=3001&mode=wangpan", "/shows/Show", "115:///shows/Show/", "/"):
            with self.subTest(cloud):
                self.setUp()
                self.start("12")
                other = MappingCfg(name="new", cloud=cloud, local_root=self.tmp / "new")  # 新建、还没同步过
                self.cfg = replace(self.cfg, mappings=(self.mapping, other))
                self.refused(needle="多个映射")
        self.setUp()
        self.start("12")
        self.cfg = replace(self.cfg, mappings=(replace(self.mapping, cloud="5000"),))
        self.refused(needle="不一致")

    def test_upgrade_during_processing_is_not_lost(self) -> None:
        for present in (True, False):  # 旧快照的结论分别是「丢弃」和「待确认」
            with self.subTest(present):
                self.setUp()
                if not present:
                    self.unlink("12")
                self.send("Episode", self.local("12"), event="library.deleted", item_id="a")
                real, late = self.svc._check_local, self.event("Episode", self.local("12"), ["12"], item_id="a")

                def check(*a):
                    self.svc._check_local = real
                    self.svc.receive(late)
                    return real(*a)
                self.svc._check_local = check
                self.run_batch()
                (self.root / self.local("12")).unlink(missing_ok=True)
                self.run_batch()
                self.assertEqual((self.cloud.deleted, self.states()), (["12"], ["done"]))

    def test_unresolved_file_is_not_resent_by_another_event(self) -> None:
        self.start("12")
        self.break_at("before", TimeoutError())
        self.run_batch()
        self.unlink("11", "13")
        self.send("Season", "Show/Season 1", ["11", "12"])
        self.run_batch()
        self.assertEqual((self.cloud.deleted, self.states()), ([], ["running", "held"]))
        self.advance(70)
        self.svc.tick()
        self.send("Season", "Show/Season 1", ["11", "12"], item_id="again")
        self.run_batch()
        self.assertEqual((self.cloud.deleted, self.states()), ([], ["held"] * 3))

    def test_linkage_is_retried_until_recorded(self) -> None:
        self.start("12")
        self.break_at("after", TimeoutError())
        self.run_batch()
        self.advance(70)
        with patch.object(self.drive, "_record_and_kick", side_effect=OSError("db locked")):
            self.svc.tick()
        self.assertEqual((self.states(), self.busy()), (["running"], False))
        self.verify()
        self.assertEqual((self.states(), self.busy()), (["done"], True))

    def test_split_submission_keeps_uncertain_part(self) -> None:
        self.unlink("11", "12", "13")
        self.send("Season", "Show/Season 1", ["11", "12"])
        self.break_at("before", TimeoutError())
        with patch.object(embydelete, "_MAX_SUBMIT", 1):
            self.run_batch()
            self.run_batch()
        self.assertEqual(sorted(f["status"] for f in self.recs()[0]["files"]), ["pending", "pending", "sent"])
        self.assertEqual((self.cloud.deleted, self.states()), ([], ["running"]))

    def test_switching_off_cancels_delayed_retry(self) -> None:
        self.start("12")
        with patch.object(self.drive, "delete", side_effect=embydelete.DriveConflictError("busy")):
            self.run_batch()
        on = self.cfg
        self.cfg = replace(on, emby_delete=replace(on.emby_delete, enabled=False))
        self.svc.tick()
        self.cfg = on
        self.advance(70)
        self.run_batch()
        self.assertEqual((self.cloud.deleted, self.states()), ([], ["skipped"]))

    def test_one_oversized_event_holds_the_whole_batch(self) -> None:
        self.cfg = replace(self.cfg, emby_delete=replace(self.cfg.emby_delete, max_files_per_event=2))
        self.unlink("11", "12", "13")
        self.send("Season", "Show/Season 1", ["11", "12"])
        self.start("21")
        self.run_batch()
        self.assertEqual((self.cloud.deleted, self.states()), ([], ["held", "held"]))

    def test_older_trash_entry_is_not_taken_as_proof(self) -> None:
        self.start("12")
        self.break_at("after", TimeoutError())
        self.run_batch()
        self.cloud.trash[0].update(dtime=int(time.time()) - 60, pickcode="", sha1="")
        self.verify()
        self.assertEqual((self.states(), self.busy()), (["held"], False))


    def test_strm_restored_by_user_then_adopted_by_sync_is_respected(self) -> None:
        self.unlink("11")
        self.start("12")
        apply_pending_fs_ops(self.cfg)
        path = self.root / self.local("12")
        path.write_text(self.url("12") + "\n", encoding="utf-8")
        st = path.stat()  # 同步只把新的修改时间登记进索引库
        self.query(lambda c: c.execute("UPDATE master_files SET local_mtime_ns = ? WHERE fid = '12'", (st.st_mtime_ns,)))
        self.refused(needle="仍然存在")

    def test_recreated_mark_is_dropped_when_file_changes_and_absent_when_off(self) -> None:
        def mark() -> object:
            return self.query(lambda c: c.execute("SELECT state_detail FROM master_files WHERE fid = '12'").fetchone()[0])

        def linkage(fid: str) -> None:  # 同目录另一个文件被删，触发该目录的本地联动
            self.drive._record_and_kick(op="delete", controlled=True, payload={"confirm_local": 1, "items": [
                {"fid": fid, "pid": "3001", "name": _FILES[fid][1], "is_dir": False}]})
            apply_pending_fs_ops(self.cfg)
            self.assertTrue((self.root / self.local("12")).exists())
        self.unlink("12")
        linkage("11")
        self.assertEqual(mark(), "recreated")
        os.utime(self.root / self.local("12"), (1, 1))
        linkage("13")
        self.assertIsNone(mark())
        self.setUp()
        self.cfg = replace(self.cfg, emby_delete=EmbyDeleteCfg())
        self.unlink("12")
        linkage("11")
        self.assertIsNone(mark())

    def test_settings_changed_while_checking_cancels_submit(self) -> None:
        self.start("12")
        real = self.svc._check_cloud
        calls = []

        def check(*a):
            real(*a)
            calls.append(1)
            if len(calls) == 2:  # 账号锁内的那次核对
                self.cfg = replace(self.cfg, emby_delete=replace(self.cfg.emby_delete, enabled=False))
        self.svc._check_cloud = check
        self.run_batch()
        self.svc.tick()
        self.assertEqual((self.cloud.deleted, self.states()), ([], ["skipped"]))

    def test_subtitle_of_another_version_with_any_separator(self) -> None:
        names = {"31": "Film.mkv", "32": "FILM.2160p.mkv", "33": "Film.zh.srt", "34": "Film.2160p-zh.srt"}
        with patch.dict(_FILES, {f: ("2100", n) for f, n in names.items()}):
            self.setUp()
            self.check_other_version()

    def check_other_version(self) -> None:
        self.unlink("31", "33", "34")
        self.send("Movie", self.local("31"), ["31"])
        self.run_batch()
        self.assertEqual(sorted(self.cloud.deleted), ["31", "33"])

    def test_subtitle_of_a_new_cloud_version_not_synced_yet(self) -> None:
        self.cloud.files["88"] = {**self.cloud.files["32"], "id": "88", "name": "Film.1080p.zh.mkv"}
        self.unlink("31", "33")
        self.send("Movie", self.local("31"), ["31"])
        self.refused(needle="另一个版本")

    def test_batch_hold_is_written_at_once(self) -> None:
        self.cfg = replace(self.cfg, emby_delete=replace(self.cfg.emby_delete, max_files_per_event=1))
        self.unlink("11", "12", "13")
        self.send("Season", "Show/Season 1", ["11", "12"])
        self.start("21")
        real, calls = embydelete.atomic_write_bytes, []

        def flaky(*a, **k):
            calls.append(1)
            if len(calls) > 1:
                raise OSError("disk full")
            return real(*a, **k)
        with patch.object(embydelete, "atomic_write_bytes", flaky):
            self.run_batch()
        self.assertEqual(self.states(), ["held", "held"])

    def test_worst_linkage_result_is_shown(self) -> None:
        self.start("12", "21")
        self.run_batch()
        with self.svc._edit() as st:
            for r, op in zip(st["records"], (1, 2)):
                r["files"][0]["op_id"] = op
            st["records"][0]["files"].append({**st["records"][0]["files"][0], "op_id": 2})
        with patch.object(self.drive, "get_op_status", lambda op: {"local_state": {1: "queued", 2: "failed"}[op]}):
            self.assertEqual([r["local_state"] for r in self.recs()], ["failed", "failed"])

    def test_mapping_at_cloud_root(self) -> None:
        self.mapping = replace(self.mapping, cloud="0")
        self.cfg = replace(self.cfg, mappings=(self.mapping,))
        self.query(lambda c: [
            c.execute("UPDATE mappings SET cloud_cid = '0', cloud_path = '/'"),
            c.execute("UPDATE master_files SET rel_path = 'shows/' || rel_path"),
        ])
        self.start("12")
        self.run_batch()
        self.assertEqual((self.cloud.deleted, self.states()), (["12"], ["done"]))


class TestPlanMatchesSubmit(_Base):
    """补回标记只认真实写入；提交时的配置与归属规则必须和计划时、同步器一致。"""

    start = TestUncertain.start

    def marks(self) -> set:
        return self.query(lambda c: {r[0] for r in c.execute("SELECT state_detail FROM master_files WHERE file_type = 'video'")})

    def linkage(self) -> None:
        self.drive._record_and_kick(op="delete", controlled=True, payload={"confirm_local": 1, "items": [
            {"fid": "11", "pid": "3001", "name": "E1.mkv", "is_dir": False}]})
        apply_pending_fs_ops(self.cfg)

    def test_strm_restored_by_user_just_before_the_write_is_not_marked(self) -> None:
        from hub115.sync import executor
        self.start("12")
        real, path, restored = executor.stat_safe, self.root / self.local("12"), []

        def racing(p, *a, **k):  # 计划补回之后、写入之前，用户先恢复了同内容的文件
            if Path(p) == path and not restored:
                restored.append(path.write_text(self.url("12") + "\n", encoding="utf-8"))
            return real(p, *a, **k)
        with patch.object(executor, "stat_safe", racing):
            self.linkage()
        self.assertTrue(restored)
        self.assertEqual(self.marks(), {None})
        self.refused(needle="仍然存在")

    def test_strm_restored_between_check_and_write_is_not_marked(self) -> None:
        from hub115.sync import executor
        self.start("12")
        real, path, restored = executor.atomic_write_bytes, self.root / self.local("12"), []

        def racing(p, *a, **k):  # 已确认目标不存在，真正写入前用户恢复了文件
            if Path(p) == path and not restored:
                restored.append(path.write_text(self.url("12") + "\n", encoding="utf-8"))
            return real(p, *a, **k)
        with patch.object(executor, "atomic_write_bytes", racing):
            self.linkage()
        self.assertTrue(restored)
        self.assertEqual(self.marks(), {None})
        self.refused(needle="仍然存在")

    def test_mapping_switch_off_keeps_the_original_write(self) -> None:
        from hub115.sync import executor
        self.start("12")
        self.mapping = replace(self.mapping, emby_delete=False)
        self.cfg = replace(self.cfg, mappings=(self.mapping,))
        real, exclusive = executor.atomic_write_bytes, []

        def spy(p, *a, **k):
            exclusive.append(k.get("replace", True) is False)
            return real(p, *a, **k)
        with patch.object(executor, "atomic_write_bytes", spy):
            self.linkage()
        self.assertTrue((self.root / self.local("12")).exists())
        self.assertEqual((set(exclusive), self.marks()), ({False}, {None}))

    def test_mapping_folders_moved_while_event_waits(self) -> None:
        new = self.tmp / "moved"
        (new / "Film").mkdir(parents=True)
        moved = replace(self.mapping, local_root=new, emby_root="/emby/new")
        registered = lambda c: c.execute("UPDATE mappings SET local_root = ?", (str(new),))
        for name, mapping, reindex, needle in (
            ("两个目录都改、已重新同步", moved, True, "不一致"),
            ("只改 Emby 目录", replace(self.mapping, emby_root="/emby/new"), False, "不一致"),
            ("只改本地目录、未同步", replace(self.mapping, local_root=new), False, "不一致"),
            ("Emby 目录改成上一级", replace(self.mapping, emby_root="/emby"), False, "不一致"),
        ):
            with self.subTest(name):
                self.setUp()
                self.start("12")
                with patch.object(self.drive, "delete", side_effect=embydelete.DriveConflictError("busy")):
                    self.run_batch()
                (self.root / self.local("12")).write_text(self.url("12") + "\n", encoding="utf-8")
                for f in ("21", "31", "32"):  # 新目录里其他文件都在，只缺这一个
                    p = new / self.local(f)
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(self.url(f), encoding="utf-8")
                if mapping.emby_root != "/emby/shows" and mapping.local_root == self.root:
                    self.unlink("12")
                self.cfg = replace(self.cfg, mappings=(mapping,))
                if reindex:
                    self.query(registered)
                self.advance(70)
                self.refused(needle=needle)

    def test_bulk_writer_never_marks(self) -> None:
        with patch.dict(_FILES, {str(n): ("3001", f"E{n}.mkv") for n in range(100, 170)}):
            self.setUp()
            self.unlink(*(str(n) for n in range(100, 170)))
            self.linkage()
            self.assertTrue((self.root / self.local("169")).exists())
        self.assertEqual(self.marks(), {None})

    def test_limit_lowered_during_first_cloud_check_replans(self) -> None:
        self.start("12", "21")
        real = self.svc._check_cloud

        def check(*a):
            self.svc._check_cloud = real
            real(*a)
            self.cfg = replace(self.cfg, emby_delete=replace(self.cfg.emby_delete, max_files_per_day=1))
        self.svc._check_cloud = check
        self.run_batch()
        self.assertEqual((self.cloud.deleted, self.states()), ([], ["queued", "queued"]))
        self.advance(70)
        self.run_batch()
        self.assertEqual((self.cloud.deleted, self.states()), ([], ["held", "held"]))

    def test_subtitle_stem_is_split_like_the_syncer(self) -> None:
        names = {"31": "Film.mkv", "32": " Film.1080p.mkv", "33": "Film.zh.srt", "34": "Film.1080p-zh.srt"}
        with patch.dict(_FILES, {f: ("2100", n) for f, n in names.items()}):
            self.setUp()
            self.unlink("31", "33", "34")
            self.send("Movie", self.local("31"), ["31"])
            self.run_batch()
        self.assertEqual(sorted(self.cloud.deleted), ["31", "33"])

    def test_renamed_root_is_compared_verbatim(self) -> None:
        self.cfg = replace(self.cfg, mappings=(replace(self.mapping, cloud="/shows"),))
        self.cloud.dirs["1000"] = ("0", " shows")
        self.start("12")
        self.refused(needle="不一致")


class TestLife(unittest.TestCase):
    def test_late_life_event_neither_freezes_nor_touches_others(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        env = _Env(Path(td.name))
        env.seed_files()
        (env.tmp / "a" / "A1.strm").unlink()  # Emby 已删本地 STRM
        env.panel_delete("fa1", "A1.mkv")  # 本功能与面板删除共用同一条联动
        env.ev(22, "fa1", "A1.mkv")
        env.tick()
        self.assertEqual((env.state()["status"], env.flag("a"), env.strm("a")), ("idle", "", ["A2.strm", "A3.strm"]))


class TestWeb(_Base):
    def serve(self, **ed):
        raw = {
            "base_url": "http://127.0.0.1:8098", "db_path": str(self.cfg.db_path), "log_dir": str(self.tmp / "logs"),
            "account": {"cookie_path": self.cfg.account.cookie_path, "cookie_only": True}, "emby_delete": ed,
            "mappings": [{"name": "shows", "cloud": "1000", "local_root": str(self.root), "emby_root": "/emby/shows", "emby_delete": True}],
        }
        self.cfg.config_path.write_text(json.dumps(raw), encoding="utf-8")
        self.lines: list[str] = []
        log = logging.Logger("web-embydel", logging.DEBUG)
        handler = logging.Handler()
        handler.emit = lambda rec: self.lines.append(rec.getMessage())
        log.addHandler(handler)
        self.app = WebApp(load_config(self.cfg.config_path), log)
        self.addCleanup(self.app.emby_delete.stop)
        self.app.auth.load_or_init()
        srv = _Server(("127.0.0.1", 0), _make_handler(self.app, verbose=True))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.port = srv.server_address[1]

    def post(self, query: str = "", body: bytes | None = None, **headers) -> int:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        raw = json.dumps(self.event("Episode", self.local("11"), ["11"])).encode() if body is None else body
        hdrs = {"Content-Type": "application/json", **{k.replace("_", "-"): v for k, v in headers.items()}}
        try:
            conn.request("POST", "/api/emby/webhook" + query, raw, hdrs)
            return conn.getresponse().status
        finally:
            conn.close()

    @property
    def ledger(self) -> Path:
        return self.cfg.db_path.parent / "emby_delete.json"

    def test_disabled_is_the_same_as_an_unknown_api(self) -> None:
        self.serve(enabled=False, token=_TOKEN)
        self.app.emby_delete.sync()
        self.assertEqual(self.post(f"?token={_TOKEN}"), 401)
        with patch.object(self.app.auth, "verify_token", return_value=True):
            self.assertEqual(self.post(f"?token={_TOKEN}", X_Hub115="1"), 404)
        self.assertFalse(self.ledger.exists())
        self.assertIsNone(self.app.emby_delete._thread)

    def test_auth_encodings_and_log_redaction(self) -> None:
        self.serve(enabled=True, token=_TOKEN)
        for query in ("", "?token=", "?token=" + _TOKEN[:-1], "?token=" + _TOKEN + "x", "?Token=" + _TOKEN):
            self.assertEqual(self.post(query), 401, query)
        with patch.object(self.app.auth, "verify_token", return_value=True):
            self.assertEqual(self.post("", X_Hub115="1"), 401)  # 面板会话不能代替令牌
        self.assertFalse(self.ledger.exists())
        ev = json.dumps(self.event("Episode", self.local("11"), ["11"], Name="中文名"), ensure_ascii=False)
        multi = f'--b\r\nContent-Disposition: form-data; name="data"\r\n\r\n{ev}\r\n--b--\r\n'.encode()
        self.assertEqual(self.post(f"?token={_TOKEN}", multi, Content_Type="multipart/form-data; boundary=b"), 200)
        self.assertEqual(self.post("", X_Hub115_Token=_TOKEN), 200)
        self.assertEqual(self.post("?%74oken=" + _TOKEN), 200)
        for bad in (b"", b"[1]", b"{", b'{"Event":"deep.delete"}', b"\xff"):
            self.assertEqual(self.post(f"?token={_TOKEN}", bad), 400, bad)
        with patch.object(embydelete, "atomic_write_bytes", side_effect=OSError("x")):
            self.assertEqual(self.post(f"?token={_TOKEN}"), 500)
        text = "\n".join(self.lines)
        self.assertIn("/api/emby/webhook?***", text)
        self.assertNotIn(_TOKEN, text)
        self.assertNotIn(_TOKEN, self.ledger.read_text(encoding="utf-8"))
        self.assertEqual(os.stat(self.ledger).st_mode & 0o777, 0o600)
        self.assertEqual(self.app.emby_delete.status()["records"][-1]["title"], "中文名")

    def test_settings_hide_token_and_reject_bad_values(self) -> None:
        self.serve(enabled=True, token=_TOKEN)
        view = effective_settings(self.app)
        self.assertNotIn(_TOKEN, json.dumps(view, default=str))
        self.assertTrue(view["emby_delete"]["token_set"])
        store = ConfigStore(self.cfg.config_path)
        cfg = store.save_settings({"emby_delete": {"enabled": True, "token": "", "max_files_per_event": 5}})
        self.assertEqual((cfg.emby_delete.token, cfg.emby_delete.max_files_per_event), (_TOKEN, 5))
        for bad in ({"token": "short"}, {"token": "x" * 20 + "&a=1"}, {"max_files_per_day": 0}, {"max_files_per_event": 1.5}, {"enabled": 1}):
            with self.assertRaises(ConfigError):
                store.save_settings({"emby_delete": bad})
        raw = json.loads(self.cfg.config_path.read_text(encoding="utf-8"))
        raw["emby_delete"] = {"enabled": True}
        self.cfg.config_path.write_text(json.dumps(raw), encoding="utf-8")
        cfg = load_config(self.cfg.config_path)  # 写错只停用本功能，不影响启动
        self.assertFalse(cfg.emby_delete.enabled)
        self.assertIn("Emby 删片联动已停用", " ".join(cfg.warnings))
        self.assertFalse(store.upsert_mapping("shows", {"emby_delete": False}).mappings[0].emby_delete)

    def test_form_payload(self) -> None:
        self.assertEqual(parse_payload("application/x-www-form-urlencoded", b"data=%7B%22a%22%3A1%7D"), {"a": 1})


if __name__ == "__main__":
    unittest.main()
