# -*- coding: utf-8 -*-
"""定时运行与手动运行的备份任务要能分得开。"""

from __future__ import annotations

import logging
import unittest
from unittest import mock

import test_backup_mirror_prune as base
from hub115.backup.rules import backup_rule_create
from hub115.core.db import connect
from hub115.web.server import WebApp


class TriggerTests(base._Base):
    def test_only_scheduler_runs_are_marked_scheduled(self) -> None:
        conn = connect(self.cfg.db_path)
        rid = backup_rule_create(conn, {
            "name": "r", "src_endpoint": {"kind": "local", "path": str(self.src)},
            "dst_endpoint": {"kind": "local", "path": str(self.dst)},
        })["id"]
        conn.close()
        app = WebApp(self.cfg, logging.getLogger("test"))
        with mock.patch.object(app.rapid_runner, "kick"):
            for run, scheduled in ((app.backup_run_rule, False), (app.backup_scheduler._trigger_rule, True)):
                job = run(rid)["job"]
                self.assertEqual(job["options"]["scheduled"], scheduled)
                conn = connect(self.cfg.db_path)
                conn.execute("UPDATE rapid_jobs SET state='done' WHERE id=?", (job["id"],))
                conn.commit()
                conn.close()


if __name__ == "__main__":
    unittest.main()
