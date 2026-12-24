# -*- coding: utf-8 -*-
"""谷歌盘 → 115：命中风控即停、列举期间响应暂停/终止、列不全不当作空目录、替换不被打断。"""

from __future__ import annotations

import threading
import time
import unittest
from unittest import mock

from fake115 import ROOT, Base, Drive, SimpleNamespace, risk_405

import hub115.rapid.engine as re_mod
from hub115.core.db import connect
from hub115.rapid.dao import rapid_job_create
from hub115.rapid.transfer import TransferOutcome

SAME, CHANGED = "B" * 40, "A" * 40  # 假 115 列出的文件 SHA-1 恒为 SAME
LISTING = ("list", "flat_files", "flat_dirs", "info")


class RapidDrive(Drive):
    status = 2

    def rapid_upload_round(self, *, filename, filesize, pid, **_k):
        self._record("upload", str(pid))
        if self.status != 2:
            return {"state": True, "status": self.status}
        self.uploaded.append(filename)
        fid = self._new(str(pid), filename, False, filesize)
        return {"state": True, "status": 2, "file_id": fid, "pickcode": "pc" + fid}

    def fs_rename(self, pairs):
        """Cookie 批量改名走 batch_ops，不经过 gate.call。"""
        self._record("batch_rename", "")
        return {"state": True}


class FailingUploader:
    """与真实上传器一样把 115 异常吞成 failed。"""

    def __init__(self, *, api, **_k):
        self.api = api

    def transfer_item(self, *, upload_name, dst_cid, size, sha1, **_k):
        try:
            self.api.rapid_upload(filename=upload_name, sha1=sha1, filesize=size, pid=dst_cid)
        except Exception as exc:
            return TransferOutcome(status="failed", reason=str(exc))
        raise AssertionError("unreachable")


class RapidBase(Base):
    def setUp(self) -> None:
        super().setUp()
        self.drive = RapidDrive()
        self.gd: dict[str, dict[str, dict]] = {"g0": {}}
        for target in ("socket.socket.connect", "socket.create_connection"):
            offline = mock.patch(target, side_effect=OSError("测试禁止联网"))
            offline.start()
            self.addCleanup(offline.stop)

    def _client(self, account_id: int):
        api, gate, uid = super()._client(account_id)
        api.batch_ops.client = self.drive  # 批量通道自己持有客户端引用
        return api, gate, uid

    def source(self, *rels: str, sha: str = SAME) -> None:
        for rel in rels:
            parent = "g0"
            *dirs, name = rel.split("/")
            for seg in dirs:
                fid = f"{parent}/{seg}"
                self.gd[parent][seg] = {"id": fid, "name": seg, "is_dir": True, "size": 0, "sha1": ""}
                self.gd.setdefault(fid, {})
                parent = fid
            self.gd[parent][name] = {"id": f"{parent}/{name}", "name": name, "is_dir": False, "size": 10, "sha1": sha}

    def job(self, **opts) -> int:
        conn = connect(self.cfg.db_path)
        jid = rapid_job_create(
            conn, drive_id=None, drive_name="gd", src_items=[{"id": "g0"}], dst_cid=ROOT, dst_path="/backup",
            options={"sync_mode": "copy", "dir_mode": "contents", "conflict": "replace", "concurrency": 4, **opts},
        )
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("UPDATE rapid_jobs SET drive_id=1 WHERE id=?", (jid,))
        conn.commit()
        conn.close()
        return jid

    def run_job(self, jid: int) -> dict:
        self.logs = []
        self.drive.calls.clear()
        self.drive.uploaded.clear()
        gd = SimpleNamespace(
            get_file=lambda i: {"id": "g0", "name": "lib", "is_dir": True, "size": 0, "sha1": ""},
            list_folder=lambda f, **k: {"items": list(self.gd[f].values()), "next_page_token": ""},
            read_range=None,
            close=lambda: None,
        )
        runtime = SimpleNamespace(client_id="", client_secret="", refresh_token="", proxy="", rate=1.0, name="gd")
        registry = SimpleNamespace(get_drive_runtime=lambda d: runtime)
        with mock.patch.object(re_mod, "CloudRegistry", lambda f: registry), \
             mock.patch.object(re_mod, "GDriveClient", lambda **k: gd), \
             mock.patch.object(re_mod, "create_client", lambda **k: self._client(0)[:2]), \
             mock.patch.object(re_mod, "StreamingUploader", FailingUploader), \
             mock.patch.object(re_mod, "resolve_master_uid", lambda c: "1"):
            self.assertEqual(re_mod.RapidEngine(self.cfg, jid, logger=self.logs.append).run(), 0)
        return self._load(jid)

    def block(self, *apis: str) -> None:
        def hook(api: str, cid: str) -> None:
            if api in apis:
                risk_405()

        self.drive.hook = hook

    def assertCooling(self, job: dict) -> None:
        self.assertEqual((job["state"], job["wait_reason"]), ("queued", "risk"), (job["error"], self.logs))
        self.assertGreaterEqual(job["cooldown_until"] - time.time(), 1800)
        self.assertIn("风控", job["error"])
        self.assertNotIn("failed", job["items"].values())

    def assertNoDuplicates(self) -> None:
        self.assertEqual(self.drive.files(), sorted(set(self.drive.files())))


class RiskStopTests(RapidBase):
    def setUp(self) -> None:
        super().setUp()
        self.source("a/1.mkv", "b/2.mkv", "c/3.mkv", "d/4.mkv")
        for name in "abcd":
            self.drive.add(f"{name}/old.mkv")

    def test_first_405_on_listing_is_the_last_request(self) -> None:
        for mode in ("copy", "sync"):
            with self.subTest(mode=mode):
                self.block(*LISTING)
                job = self.run_job(self.job(sync_mode=mode))
                self.assertEqual(len(self.drive.calls), 1, self.drive.calls)
                self.assertCooling(job)
                self.assertEqual(set(job["items"].values()), {"pending"})
                self._sql("DELETE FROM rapid_jobs")

    def test_first_405_while_transferring_stops_every_thread(self) -> None:
        self.source("e/5.mkv", "f/6.mkv")
        for api in ("mkdir", "upload", "list"):
            with self.subTest(api=api):
                def hook(name: str, cid: str) -> None:
                    if name == "flat_files":
                        raise ValueError("flat unavailable")  # 非风控照旧逐目录列举
                    if name == api:
                        risk_405()

                self.drive.hook = hook
                job = self.run_job(self.job())
                self.assertEqual(self._apis()[-1], api, self.drive.calls)
                self.assertEqual(self._apis().count(api), 1, self.drive.calls)
                self.assertCooling(job)
                self._sql("DELETE FROM rapid_jobs")

    def test_batch_channel_does_not_resend_after_405(self) -> None:
        self.gd = {"g0": {}}
        self.drive = RapidDrive()
        for i in range(6):
            self.source(f"new{i}.mkv")
            self.drive.add(f"old{i}.mkv")
        self.block("batch_rename")
        job = self.run_job(self.job(sync_mode="sync"))
        self.assertEqual((self._apis()[-1], self._apis().count("batch_rename")), ("batch_rename", 1), self.drive.calls)
        self.assertCooling(job)

    def test_resumes_after_cooldown_without_duplicates(self) -> None:
        self.block("mkdir")
        self.source("e/5.mkv")
        jid = self.job()
        self.run_job(jid)
        self.drive.hook = lambda api, cid: None
        self._sql("UPDATE rapid_jobs SET cooldown_until=1")
        job = self.run_job(jid)
        self.assertEqual((job["state"], job["wait_reason"], job["error"]), ("done", "", ""))
        self.assertEqual(set(job["items"].values()), {"ok"})
        self.assertNoDuplicates()

    def test_uploader_hitting_risk_keeps_the_item(self) -> None:
        self.drive.status = 1
        sent: list[str] = []

        def hook(api: str, cid: str) -> None:
            if api == "upload" and threading.current_thread().name.startswith("hub115-ossup"):
                sent.append(cid)
                risk_405()

        self.drive.hook = hook
        job = self.run_job(self.job(transfer_mode="rapid_then_upload"))
        self.assertEqual((len(sent), self._apis()[-1]), (1, "upload"), self.drive.calls)
        self.assertCooling(job)

    def test_risk_while_pruning_cools_down_instead_of_failing(self) -> None:
        self.gd = {"g0": {}}
        self.source("a/1.mkv")
        for api in ("info", "delete"):
            with self.subTest(api=api):
                seen: list[str] = []

                def hook(name: str, cid: str) -> None:
                    if name == api and (api == "delete" or (seen.append(cid) or len(seen) > 1)):
                        risk_405()

                self.drive.hook = hook
                job = self.run_job(self.job(sync_mode="sync"))
                self.assertEqual(self._apis()[-1], api, self.drive.calls)
                self.assertCooling(job)
                self._sql("DELETE FROM rapid_jobs")

    def test_other_jobs_wait_until_cooldown_ends(self) -> None:
        self.block(*LISTING)
        first = self.job()
        self.run_job(first)
        self.drive.hook = lambda api, cid: None
        second = self.job()
        job = self.run_job(second)
        self.assertEqual((job["state"], job["wait_reason"], self.drive.calls), ("queued", "risk_hold", []))
        job = self._exec(self._make())  # 本机 → 115 备份同样避让
        self.assertEqual((job["state"], job["wait_reason"], self.drive.calls), ("queued", "risk_hold", []))
        self._sql("UPDATE rapid_jobs SET state='cancelled' WHERE id=?", first)
        self.assertEqual(self.run_job(second)["state"], "done")


class ControlTests(RapidBase):
    def setUp(self) -> None:
        super().setUp()
        self.source("a/1.mkv", "b/2.mkv", "c/3.mkv")
        for name in "abc":
            self.drive.add(f"{name}/old.mkv")

    def test_cancel_or_pause_stops_listing_at_once(self) -> None:
        for mode in ("copy", "sync"):
            for control, state in (("cancel", "cancelled"), ("pause", "paused")):
                with self.subTest(mode=mode, control=control):
                    jid = self.job(sync_mode=mode)
                    self.drive.hook = lambda api, cid: self._sql("UPDATE rapid_jobs SET control=? WHERE id=?", control, jid)
                    job = self.run_job(jid)
                    self.assertEqual((job["state"], len(self.drive.calls)), (state, 1), self.drive.calls)
                    self.assertEqual(set(job["items"].values()), {"pending"})

    def test_cancel_during_a_risk_answer_does_not_sleep_or_resend(self) -> None:
        jid = self.job()

        def hook(api: str, cid: str) -> None:
            self._sql("UPDATE rapid_jobs SET control='cancel' WHERE id=?", jid)
            risk_405()

        self.risk_pause, self.drive.hook = 30.0, hook
        started = time.monotonic()
        job = self.run_job(jid)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual((job["state"], len(self.drive.calls)), ("cancelled", 1))


class ReplaceTests(RapidBase):
    def setUp(self) -> None:
        super().setUp()
        self.source("m.mkv", sha=CHANGED)
        self.old = self.drive.add("m.mkv")

    def test_pause_during_a_replacement_lets_it_finish(self) -> None:
        jid = self.job()

        def hook(api: str, cid: str) -> None:
            if api == "rename":
                self._sql("UPDATE rapid_jobs SET control='pause' WHERE id=?", jid)

        self.drive.hook = hook
        job = self.run_job(jid)
        self.assertEqual(job["state"], "paused")
        self.assertEqual(job["items"], {"m.mkv": "ok"}, self.drive.calls)
        self.assertEqual(self.drive.files(), ["m.mkv"])
        self.assertNotIn(self.old, self.drive.nodes)

    def test_risk_elsewhere_does_not_split_a_replacement(self) -> None:
        def hook(api: str, cid: str) -> None:
            if api == "rename":
                self.gate.pause.hit(0.01)  # 别的线程刚撞上风控

        self.drive.hook = hook
        job = self.run_job(self.job())
        self.assertEqual(self._apis()[-3:], ["rename", "rename", "delete"], self.drive.calls)
        self.assertEqual((job["items"], self.drive.files()), ({"m.mkv": "ok"}, ["m.mkv"]))
        self.assertCooling(job)

    def test_blocked_rename_never_deletes_the_old_file(self) -> None:
        for first_blocked in (1, 2):
            with self.subTest(rename=first_blocked):
                renames: list[str] = []

                def hook(api: str, cid: str) -> None:
                    if api == "rename":
                        renames.append(cid)
                        if len(renames) >= first_blocked:
                            risk_405()

                self.drive.hook = hook
                job = self.run_job(self.job())
                self.assertNotIn("delete", self._apis(), self.drive.calls)
                self.assertIn(self.old, self.drive.nodes)
                self.assertCooling(job)
                self.assertEqual(job["items"], {"m.mkv": "pending"})
                self.setUp()


class ExistingFolderTests(RapidBase):
    """建目录拿回的是已有目录时，必须列过内容才能写入。"""

    def setUp(self) -> None:
        super().setUp()
        self.source("a/same.mkv")

    def appear_on_mkdir(self) -> None:
        def hook(api: str, cid: str) -> None:
            if api == "mkdir" and not self.drive.files():
                self.drive.add("a/same.mkv")  # 列举之后、建目录之前别处建好了

        self.drive.hook = hook

    def cookie_only(self) -> None:
        make, drive = self._client, self.drive

        def client(account_id: int):
            api, gate, uid = make(account_id)
            api.open_client = None
            return api, gate, uid

        def makedirs(path, pid=0, app=""):
            drive._record("mkdir", str(pid))
            found = next((k for k, v in drive.nodes.items() if v[:3] == (str(pid), path, True)), "")
            return {"state": True, "cid": found or drive._new(str(pid), path, True, 0)}

        def delete(ids):
            drive._record("delete", ",".join(map(str, ids)))
            for fid in ids:
                del drive.nodes[str(fid)]
            return {"state": True}

        self._client = client
        drive.fs_files_app, drive.fs_makedirs_app, drive.fs_delete = drive.fs_files_open, makedirs, delete

    def test_folder_created_elsewhere_is_listed_before_upload(self) -> None:
        self.appear_on_mkdir()
        job = self.run_job(self.job(conflict="rename"))
        self.assertEqual((job["items"], self.drive.uploaded), ({"a/same.mkv": "exists"}, []), self.drive.calls)

    def test_cookie_only_folder_is_listed_before_upload(self) -> None:
        self.cookie_only()
        self.appear_on_mkdir()
        job = self.run_job(self.job(conflict="rename"))
        self.assertEqual((job["items"], self.drive.uploaded), ({"a/same.mkv": "exists"}, []), self.drive.calls)

    def test_cookie_only_new_folder_is_still_cleaned_up(self) -> None:
        self.cookie_only()
        self.drive.status = 1  # 秒传未命中，新建目录应清掉
        self.run_job(self.job())
        self.assertEqual(self._apis()[-1], "delete", self.drive.calls)
        self.assertEqual(list(self.drive.nodes), [ROOT])

    def test_short_folder_only_listing_is_not_trusted(self) -> None:
        self.drive.add("a/same.mkv")
        real, seen = self.drive.fs_files_open, []

        def listing(payload):
            resp = real(payload)
            if str(payload["cid"]) == ROOT and payload["cur"]:
                seen.append(payload)
                if len(seen) == 1:
                    return {**resp, "data": []}
            return resp

        self.drive.fs_files_open = listing
        job = self.run_job(self.job(conflict="rename"))
        self.assertEqual((job["items"], self.drive.uploaded), ({"a/same.mkv": "failed"}, []), self.drive.calls)


class CompleteListingTests(RapidBase):
    """list_dir_children(require_complete=True) 要么取齐，要么报错。"""

    def listing(self, *pages: tuple, **kwargs) -> list[str]:
        left = list(pages)

        def fs_files_open(payload):
            count, names = left.pop(0)
            resp = {"state": True, "path": [{"cid": ROOT}], "data": [{"fid": n, "fc": "1", "fn": n} for n in names]}
            return resp if count is None else {**resp, "count": count}

        self.drive.fs_files_open = fs_files_open
        api = self._client(0)[0]
        return [it["name"] for it in api.list_dir_children(ROOT, page_size=2, **kwargs)]

    def test_incomplete_answers_are_rejected(self) -> None:
        cases = {
            "missing count": [(None, ["a"])],
            "missing count and data": [(None, [])],
            "empty continuation": [(3, ["a", "b"]), (0, [])],
            "count zero with entries": [(0, ["a"])],
        }
        for name, pages in cases.items():
            with self.subTest(name), self.assertRaisesRegex(RuntimeError, "不完整"):
                self.listing(*pages, require_complete=True)

    def test_first_page_count_decides_when_to_stop(self) -> None:
        pages = [(5, ["a", "b"]), (0, ["c"]), (0, ["d", "e"])]
        self.assertEqual(self.listing(*pages, require_complete=True), list("abcde"))

    def test_empty_folder_and_default_behaviour_are_unchanged(self) -> None:
        self.assertEqual(self.listing((0, []), require_complete=True), [])
        self.assertEqual(self.listing((None, ["a"])), ["a"])
        self.assertEqual(self.listing((3, ["a", "b"]), (0, [])), ["a", "b"])


class IncompleteListingTests(RapidBase):
    def short(self, kind: str) -> None:
        real = self.drive.fs_files_open

        def listing(payload):
            resp = real(payload)
            if kind == "flat" and not payload["cur"]:
                return {**resp, "data": []}
            if kind == "dir" and payload["cur"] and not payload.get("nf"):
                return {**resp, "data": []}
            return resp

        self.drive.fs_files_open = listing

    def test_short_flat_listing_is_not_an_empty_target(self) -> None:
        self.source("a/same.mkv", "b/same.mkv", "c/same.mkv")
        for name in "abc":
            self.drive.add(f"{name}/same.mkv")
        self.drive.add("a/extra.mkv")
        self.short("flat")
        for mode in ("copy", "sync"):
            with self.subTest(mode=mode):
                job = self.run_job(self.job(sync_mode=mode, conflict="rename"))
                self.assertEqual((job["state"], self.drive.uploaded), ("done", []), self.drive.calls)
                self.assertEqual(set(job["items"].values()), {"exists"})
                self.assertNotIn("delete", self._apis())

    def test_short_folder_listing_uploads_nothing_there(self) -> None:
        self.source("a/same.mkv")
        self.drive.add("a/same.mkv")
        self.short("dir")
        job = self.run_job(self.job(conflict="rename"))
        self.assertEqual((job["items"], self.drive.uploaded), ({"a/same.mkv": "failed"}, []), self.drive.calls)

    def test_listing_without_count_uploads_nothing_there(self) -> None:
        self.source("a/same.mkv")
        folder = self.drive.add("a/")
        self.drive.add("a/same.mkv")
        real = self.drive.fs_files_open

        def listing(payload):
            resp = real(payload)
            if str(payload["cid"]) == folder:
                return {"state": True, "path": resp["path"], "data": []}
            return resp

        self.drive.fs_files_open = listing
        job = self.run_job(self.job(conflict="rename"))
        self.assertEqual((job["items"], self.drive.uploaded), ({"a/same.mkv": "failed"}, []), self.drive.calls)

    def three_places(self) -> None:
        self.source("same.mkv", "a/same.mkv", "b/same.mkv")
        for rel in ("same.mkv", "a/same.mkv", "b/same.mkv", "a/extra.mkv"):
            self.drive.add(rel)

    def assertNothingResent(self) -> None:
        for mode in ("copy", "sync"):
            with self.subTest(mode=mode):
                job = self.run_job(self.job(sync_mode=mode, conflict="rename"))
                self.assertEqual((job["state"], self.drive.uploaded), ("done", []), self.drive.calls)
                self.assertEqual(set(job["items"].values()), {"exists"})
                self.assertNotIn("delete", self._apis())

    def test_flat_listing_reporting_zero_is_not_an_empty_target(self) -> None:
        self.three_places()
        real = self.drive.fs_files_open
        self.drive.fs_files_open = lambda p: real(p) if p["cur"] else {**real(p), "count": 0, "data": []}
        self.assertNothingResent()

    def test_missing_folder_statistics_are_not_an_empty_target(self) -> None:
        self.three_places()
        real = self.drive.fs_info_open
        self.drive.fs_info_open = lambda p: {**real(p), "data": {"file_id": ROOT, "file_category": "0"}}
        self.assertNothingResent()

    def test_other_listing_errors_still_fall_back(self) -> None:
        self.source("a/same.mkv", "b/same.mkv", "c/new.mkv")
        for name in "abc":
            self.drive.add(f"{name}/same.mkv")

        def hook(api: str, cid: str) -> None:
            if api in ("flat_files", "flat_dirs"):
                raise ValueError("flat unavailable")

        self.drive.hook = hook
        job = self.run_job(self.job())
        self.assertEqual((job["state"], self.drive.uploaded), ("done", ["new.mkv"]))


if __name__ == "__main__":
    unittest.main()
