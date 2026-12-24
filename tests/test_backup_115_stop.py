# -*- coding: utf-8 -*-
"""本机 → 115 备份：命中风控即停、列举期间响应暂停/终止、列不全不当作空目录。"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import threading
import time
import unittest
from pathlib import Path

from fake115 import ROOT, Base, base, risk_405


class RiskStopTests(Base):
    def setUp(self) -> None:
        super().setUp()
        base._write(self.src, "a/new.mkv", "b/new.mkv")
        self.drive.add("a/new.mkv")
        self.drive.add("b/old.mkv")

    def _block_listing(self, api: str, cid: str) -> None:
        if api in ("list", "flat_files", "flat_dirs"):
            risk_405()

    def test_risk_control_stops_without_further_listing(self) -> None:
        for mode in ("copy", "sync"):
            with self.subTest(mode=mode):
                self.drive.hook = self._block_listing
                job = self._exec(self._make(sync_mode=mode))
                self.assertEqual(len(self.drive.calls), 1, self.drive.calls)  # 客户端自带的重试也不发
                self.assertEqual(self.drive.uploaded, [])
                self.assertEqual((job["state"], job["wait_reason"]), ("queued", "risk"))
                self.assertGreaterEqual(job["cooldown_until"] - time.time(), 1800)
                self.assertIn("风控", job["error"])
                self.assertEqual(set(job["items"].values()), {"pending"})
                self._sql("DELETE FROM rapid_jobs")

    def test_risk_on_115_source_does_not_fall_back(self) -> None:
        for failing in (("flat_dirs",), ("flat_dirs", "list")):
            with self.subTest(failing=failing):
                def hook(api: str, cid: str) -> None:
                    if api == "flat_dirs" and len(failing) > 1:
                        raise ValueError("flat unavailable")  # 非风控仍回退，回退中命中风控同样停下
                    if api in failing:
                        risk_405()

                self.drive.hook = hook
                job = self._exec(self._make(
                    src_ep={"kind": "115", "id": ROOT, "path": "/backup"},
                    dst_ep={"kind": "local", "path": str(self.dst)},
                ))
                self.assertEqual((job["state"], job["wait_reason"], job["items"]), ("queued", "risk", {}))
                self.assertEqual(self._apis().count("list"), 1 if "list" in failing else 0)
                self._sql("DELETE FROM rapid_jobs")

    def test_resumes_after_cooldown(self) -> None:
        self.drive.hook = self._block_listing
        jid = self._make()
        self._exec(jid)
        self.drive.hook = lambda api, cid: None
        self._sql("UPDATE rapid_jobs SET cooldown_until=1")
        job = self._exec(jid)
        self.assertEqual((job["state"], job["error"], self.drive.uploaded), ("done", "", ["new.mkv"]))
        self.assertEqual(job["items"], {"a/new.mkv": "exists", "b/new.mkv": "ok"})

    def test_other_jobs_wait_until_cooldown_ends(self) -> None:
        self.drive.hook = self._block_listing
        first = self._make()
        self._exec(first)
        self.drive.hook = lambda api, cid: None
        second = self._make()
        job = self._exec(second)
        self.assertEqual((job["state"], job["wait_reason"], self.drive.calls), ("queued", "risk_hold", []))
        self._sql("UPDATE rapid_jobs SET state='cancelled' WHERE id=?", first)
        self.assertEqual(self._exec(second)["state"], "done")

    def test_risk_during_upload_keeps_remaining_items(self) -> None:
        def hook(api: str, cid: str) -> None:
            if api == "mkdir":
                risk_405()

        base._write(self.src, "c/1.mkv", "c/2.mkv")
        self.drive.hook = hook
        job = self._exec(self._make())
        self.assertEqual((job["state"], job["wait_reason"]), ("queued", "risk"))
        self.assertNotIn("failed", job["items"].values())
        self.assertEqual(self._apis().count("mkdir"), 1)

    def test_first_risk_stops_the_other_upload_threads(self) -> None:
        base._write(self.src, *(f"d{i}/x.mkv" for i in range(6)))

        def hook(api: str, cid: str) -> None:
            if api == "mkdir":
                time.sleep(0.2)  # 让其他线程排到闸门上
                risk_405()

        self.drive.hook = hook
        job = self._exec(self._make())
        self.assertEqual(self._apis().count("mkdir"), 1)
        self.assertEqual((job["state"], job["wait_reason"]), ("queued", "risk"))
        self.assertNotIn("failed", job["items"].values())

    def test_cancel_during_the_upload_risk_pause_neither_waits_nor_resends(self) -> None:
        jid = self._make()

        def hook(api: str, cid: str) -> None:
            if api == "mkdir":
                timer = threading.Timer(0.3, self._sql, ("UPDATE rapid_jobs SET control='cancel' WHERE id=?", jid))
                timer.start()
                self.addCleanup(timer.join)
                risk_405()

        base._write(self.src, "c/1.mkv")
        self.risk_pause, self.drive.hook = 4.0, hook
        started = time.monotonic()
        self._exec(jid)
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(self._apis().count("mkdir"), 1)

    def test_risk_on_115_download_link_stops_and_keeps_items(self) -> None:
        for name in ("1.mkv", "2.mkv", "3.mkv"):
            self.drive.add(f"movies/{name}")

        def hook(api: str, cid: str) -> None:
            if api == "url":
                risk_405()

        self.drive.hook = hook
        job = self._exec(self._make(
            src_ep={"kind": "115", "id": ROOT, "path": "/backup"},
            dst_ep={"kind": "local", "path": str(self.dst)},
        ))
        self.assertEqual(self._apis().count("url"), 1)
        self.assertEqual((job["state"], job["wait_reason"]), ("queued", "risk"))
        self.assertGreaterEqual(job["cooldown_until"] - time.time(), 1800)
        self.assertLessEqual(set(job["items"].values()), {"pending", "need_upload"})


class ControlTests(Base):
    def setUp(self) -> None:
        super().setUp()
        base._write(self.src, "a/new.mkv", "b/new.mkv", "c/new.mkv")
        for name in "abc":
            self.drive.add(f"{name}/old.mkv")

    def test_cancel_or_pause_stops_listing_at_once(self) -> None:
        for mode in ("copy", "sync"):
            for control, state in (("cancel", "cancelled"), ("pause", "paused")):
                with self.subTest(mode=mode, control=control):
                    jid = self._make(sync_mode=mode)
                    self.drive.hook = lambda api, cid: self._sql("UPDATE rapid_jobs SET control=? WHERE id=?", control, jid)
                    job = self._exec(jid)
                    self.assertEqual((job["state"], len(self.drive.calls), self.drive.uploaded), (state, 1, []))
                    self.assertEqual(set(job["items"].values()), {"pending"})

    def test_sigterm_stops_listing_at_once(self) -> None:
        self.drive.hook = lambda api, cid: os.kill(os.getpid(), signal.SIGTERM)
        job = self._exec(self._make())
        self.assertEqual((job["state"], len(self.drive.calls), self.drive.uploaded), ("paused", 1, []))

    def test_cancel_arriving_with_a_risk_response_ends_at_once(self) -> None:
        jid = self._make()

        def hook(api: str, cid: str) -> None:
            self._sql("UPDATE rapid_jobs SET control='cancel' WHERE id=?", jid)
            risk_405()

        self.risk_pause, self.drive.hook = 30.0, hook
        started = time.monotonic()
        job = self._exec(jid)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual((job["state"], len(self.drive.calls)), ("cancelled", 1))


class ReplaceSwapTests(Base):
    """覆盖同名文件：新文件先以临时名上传，再改名、删旧。"""

    def setUp(self) -> None:
        super().setUp()
        base._write(self.src, "a/same.mkv")
        self.drive.add("a/same.mkv", size=99)

    def _replace(self, hook, *, name_taken: bool = False):
        jid = self._make(conflict="replace")
        real = self.drive.fs_rename_open
        rejected = []

        def rename(payload):
            if name_taken and not rejected:
                rejected.append(1)
                self.drive.calls.append(("rename", str(payload["file_id"])))
                return {"state": False, "code": 20004, "message": "名称已存在"}
            return real(payload)

        self.drive.fs_rename_open = rename
        self.drive.hook = lambda api, cid: hook(jid, api)
        return self._exec(jid)

    def _sizes(self) -> dict[str, int]:
        return {self.drive.path(k): v[3] for k, v in self.drive.nodes.items() if not v[2]}

    def test_risk_on_rename_keeps_the_old_file(self) -> None:
        def hook(_jid, api: str) -> None:
            if api == "rename":
                risk_405()

        job = self._replace(hook)
        self.assertNotIn("delete", self._apis())
        self.assertEqual(self._sizes()["a/same.mkv"], 99)
        self.assertEqual((job["state"], job["wait_reason"], job["items"]["a/same.mkv"]), ("queued", "risk", "uncertain"))

    def test_started_swap_finishes_despite_risk_elsewhere(self) -> None:
        def hook(_jid, api: str) -> None:
            if api == "delete":
                self.gate.pause.hit(0.01)  # 别的线程此刻命中风控

        job = self._replace(hook, name_taken=True)
        self.assertEqual(self._sizes(), {"a/same.mkv": 10})
        self.assertEqual(job["items"]["a/same.mkv"], "ok")

    def test_started_swap_finishes_despite_cancel(self) -> None:
        def hook(jid, api: str) -> None:
            if api == "delete":
                self._sql("UPDATE rapid_jobs SET control='cancel' WHERE id=?", jid)

        job = self._replace(hook, name_taken=True)
        self.assertEqual(self._sizes(), {"a/same.mkv": 10})
        self.assertEqual(job["state"], "cancelled")


class TaskBadgeTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "需要 node")
    def test_tasks_page_shows_risk_cooldown(self) -> None:
        src = (Path(__file__).parents[1] / "hub115/web/static/tasks.js").read_text(encoding="utf-8")
        func = re.search(r"function jobStateBadge\(j\) \{.*?\n    \}", src, re.S).group(0)
        script = (
            "const JOB_STATE_META={queued:{lbl:'排队中'}};const fmtCountdown=()=>'01:00';"
            f"{func};for(const w of ['risk','risk_hold',''])"
            "console.log(jobStateBadge({state:'queued',wait_reason:w}).lbl)"
        )
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout.split("\n")
        self.assertEqual(out[:3], ["风控冷却 01:00", "风控冷却 01:00", "排队中"])


class IncompleteListingTests(Base):
    def test_failed_listing_is_not_an_empty_target(self) -> None:
        base._write(self.src, "a/same.mkv")
        self.drive.add("a/same.mkv")

        def hook(api: str, cid: str) -> None:
            if api in ("list", "flat_files", "flat_dirs"):
                raise ValueError("boom")

        for mode in ("copy", "sync"):
            with self.subTest(mode=mode):
                self.drive.hook = hook
                job = self._exec(self._make(sync_mode=mode))
                self.assertEqual((job["state"], self.drive.uploaded), ("paused", []))
                self.assertIn("boom", job["error"])

    def test_short_listing_blocks_that_folder_only(self) -> None:
        base._write(self.src, "a/same.mkv", "b/new.mkv")
        short = self.drive.add("a/")
        self.drive.add("a/same.mkv")
        self.drive.add("b/")
        real = self.drive.fs_files_open

        def listing(payload):
            resp = real(payload)
            if not payload["cur"]:
                raise ValueError("flat unavailable")
            return {**resp, "count": 1, "data": []} if str(payload["cid"]) == short else resp

        self.drive.fs_files_open = listing
        job = self._exec(self._make())
        self.assertEqual(job["items"], {"a/same.mkv": "failed", "b/new.mkv": "ok"})
        self.assertEqual(self.drive.uploaded, ["new.mkv"])
        self.assertNotIn(("mkdir", ROOT), self.drive.calls)

    def _per_folder(self, reshape) -> None:
        real = self.drive.fs_files_open

        def listing(payload):
            resp = real(payload)
            if not payload["cur"]:
                raise ValueError("flat unavailable")
            return reshape(str(payload["cid"]), payload, resp)

        self.drive.fs_files_open = listing

    def test_listing_without_count_is_not_an_empty_folder(self) -> None:
        base._write(self.src, "a/same.mkv")
        short = self.drive.add("a/")
        self.drive.add("a/same.mkv")
        self._per_folder(lambda cid, _p, resp: {"state": True, "path": resp["path"], "data": []} if cid == short else resp)
        job = self._exec(self._make())
        self.assertEqual((job["state"], self.drive.uploaded), ("paused", []))

    def test_short_pages_are_read_to_the_end(self) -> None:
        base._write(self.src, "a/1.mkv", "a/2.mkv")
        self.drive.add("a/1.mkv")
        self.drive.add("a/2.mkv")
        self._per_folder(lambda _c, _p, resp: {**resp, "data": resp["data"][:1]})
        job = self._exec(self._make())
        self.assertEqual(job["items"], {"a/1.mkv": "exists", "a/2.mkv": "exists"})
        self.assertEqual(self.drive.uploaded, [])


if __name__ == "__main__":
    unittest.main()
