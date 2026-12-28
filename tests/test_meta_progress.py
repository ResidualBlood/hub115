# -*- coding: utf-8 -*-
"""元数据与外挂字幕下载实时进度汇报、日志节流、异常日志防误标、TaskManager 标记行截获与 SSE 唤醒离线测试。"""

from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import random
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from api115 import BatchFatalError, BudgetExceededError
from hub115.core.config import load_config
from hub115.core.db import connect, ensure_mapping_row, transaction
from hub115.sync.executor import ExecResult, execute_metadata, execute_subtitles
from hub115.sync.planner import Op, OpKind
from hub115.sync.progress import (
    PROGRESS_ENV,
    PROGRESS_MARKER,
    StageProgress,
    emit_stdout_progress,
    encode_progress_line,
    parse_progress_line,
)
from hub115.sync.remote import RemoteFile
from hub115.web.logs import _ERR_HINT, _parse as _parse_sys_logs
from hub115.web.tasks import TaskManager, TaskSpec


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> float:
        self.t += float(sec)
        return self.t


def _make_rf(fid: str, pid: str, name: str, data: bytes, *, kind: str = "metadata") -> RemoteFile:
    return RemoteFile(
        fid=fid,
        pid=pid,
        name=name,
        size=len(data),
        sha1=hashlib.sha1(data).hexdigest().upper(),
        pickcode=f"pc{fid}",
        mtime=1700000000,
        dir_parts=(),
        ext=os.path.splitext(name)[1].lower(),
        kind=kind,
    )


# ============================================================ 1. 进度口径与单调性
class TestStageProgressMathAndThrottle(unittest.TestCase):
    def test_monotonic_percentage_across_200_random_scenarios(self) -> None:
        rng = random.Random(20261228)
        for _ in range(200):
            n_maps = rng.randint(1, 4)
            per_map = [(f"m{i}", rng.randint(1, 40)) for i in range(n_maps)]
            total_need = sum(c for _, c in per_map)
            limit = rng.choice([None, rng.randint(1, max(1, total_need))])
            clk = _FakeClock()
            emitted: list[dict] = []
            prog = StageProgress(
                "metadata",
                per_map,
                limit=limit,
                emit=emitted.append,
                clock=clk,
                threaded=False,
                log=False,
            )
            prev_pct = 0.0
            with prog:
                queue = [i for i, (_, cnt) in enumerate(per_map) for _ in range(cnt)]
                rng.shuffle(queue)
                rem = limit
                dropped: set[int] = set()
                for m_idx in queue:
                    clk.advance(0.2)
                    if m_idx in dropped or rem == 0:
                        prog.defer(m_idx)
                    else:
                        act = rng.choices(["ok", "failed", "kept", "skip", "drop"], weights=[55, 10, 5, 25, 5])[0]
                        if act == "skip":
                            prog.skip(m_idx, "exists")
                        elif act == "drop":
                            if rem is not None:
                                rem -= 1
                            prog.settle(m_idx, "failed")
                            prog.drop_map(m_idx)
                            dropped.add(m_idx)
                        else:
                            if rem is not None:
                                rem -= 1
                            prog.settle(m_idx, act, 1024 if act == "ok" else 0)
                    sn = prog.snapshot()
                    pl = sn["planned"]
                    pct = (sn["done"] / pl) if pl > 0 else 1.0
                    self.assertGreaterEqual(pct + 1e-12, prev_pct)
                    self.assertLessEqual(pct, 1.0 + 1e-12)
                    prev_pct = pct
            final = emitted[-1]
            if final["planned"] > 0:
                self.assertEqual(final["done"], final["planned"])
            self.assertIn(final["state"], ("done", "limit"))

    def test_limit_500_of_3929_and_budget_freeze_never_jumps_to_100(self) -> None:
        clk = _FakeClock()
        logs: list[str] = []
        emitted: list[dict] = []
        with StageProgress(
            "metadata",
            [("国产剧", 3929)],
            limit=500,
            logger=logs.append,
            emit=emitted.append,
            clock=clk,
            threaded=False,
        ) as prog:
            self.assertTrue(any("本次计划下载 500 个 / 共缺 3,929 个" in ln for ln in logs))
            for i in range(120):
                clk.advance(0.5)
                prog.begin(0, f"show/ep{i}.nfo")
                prog.settle(0, "ok", 2048)
            prog.freeze("budget", "quota")
            for _ in range(3929 - 120):
                prog.defer(0)
        final = emitted[-1]
        self.assertEqual(final["state"], "budget")
        self.assertEqual(final["done"], 120)
        self.assertEqual(final["planned"], 500)
        self.assertEqual(final["need"], 3929)
        for ln in logs:
            self.assertIsNone(_ERR_HINT.search(ln), f"进度日志误触发异常日志关键词: {ln}")

    def test_4000_files_log_throttling_pause_once_and_no_err_hint(self) -> None:
        clk = _FakeClock()
        logs: list[str] = []
        emitted: list[dict] = []
        pause_rem = [0.0]

        with StageProgress(
            "metadata",
            [("电影", 2500), ("剧集", 1500)],
            limit=None,
            logger=logs.append,
            emit=emitted.append,
            pause_left=lambda: pause_rem[0],
            clock=clk,
            threaded=False,
        ) as prog:
            for i in range(4000):
                m_idx = 0 if i < 2500 else 1
                if i == 1000:
                    # 模拟 60 秒风控暂停期间多次心跳，日志仅提示一次
                    pause_rem[0] = 60.0
                    for _ in range(10):
                        clk.advance(5.0)
                        pause_rem[0] = max(1.0, pause_rem[0] - 5.0)
                        prog.tick()
                    pause_rem[0] = 0.0
                    clk.advance(1.0)
                    prog.tick()
                clk.advance(0.1)
                prog.begin(m_idx, f"dir/item_{i}.jpg")
                prog.settle(m_idx, "ok" if i % 20 else "failed", 4096)

        pause_lines = [ln for ln in logs if "风控暂停" in ln]
        self.assertEqual(len(pause_lines), 1)
        # 4000 文件 400 秒，按 20s + 10% 节流，日志行数应远小于 60 行（绝不刷 4000 行）
        self.assertLess(len(logs), 60)
        self.assertGreaterEqual(len(logs), 8)
        for ln in logs:
            self.assertIsNone(_ERR_HINT.search(ln), f"进度日志误命中 _ERR_HINT: {ln}")

    def test_encode_progress_line_single_line_and_under_4096_bytes(self) -> None:
        evil = {
            "v": 1,
            "phase": "metadata",
            "state": "running",
            "done": 1,
            "planned": 10,
            "need": 10,
            "mapping": "国产剧\r\n恶意换行",
            "file": "极长目录名_" + ("中文路径/" * 40) + "a\nb\rc.jpg",
            "maps": [{"name": f"映射_{i}_" + ("长" * 30), "done": i, "need": 100, "ok": i, "failed": 0} for i in range(30)],
        }
        line = encode_progress_line(evil)
        self.assertTrue(line.startswith(PROGRESS_MARKER))
        self.assertTrue(line.endswith("\n"))
        self.assertEqual(line.count("\n"), 1)
        self.assertNotIn("\r", line)
        self.assertLessEqual(len(line.encode("utf-8")), 4096)
        parsed = parse_progress_line(line.rstrip("\n"))
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertLessEqual(len(parsed["maps"]), 20)
        self.assertNotIn("\n", parsed["file"])

        # 未设置 HUB115_PROGRESS=1 时不向 stdout 输出
        buf = io.StringIO()
        with patch.dict(os.environ, {PROGRESS_ENV: "0"}, clear=False), patch.object(sys, "stdout", buf):
            emit_stdout_progress(evil)
        self.assertEqual(buf.getvalue(), "")

    def test_m2_logs_exempt_progress_lines_with_keyword_names_and_keep_real_failures(self) -> None:
        clk = _FakeClock()
        logs: list[str] = []
        with StageProgress(
            "metadata",
            [("异常生物见闻录", 30)],
            limit=30,
            logger=logs.append,
            emit=lambda _: None,
            clock=clk,
            threaded=False,
        ) as prog:
            for i in range(30):
                clk.advance(1.0)
                prog.begin(0, f"错误的喜剧/Error_{i}.nfo")
                prog.settle(0, "ok", 512)
        formatted = [f"2026-12-28 20:00:00 [INFO] {ln}" for ln in logs]
        formatted.append("2026-12-28 20:00:31 [INFO] [hub115-meta] 下载失败（已隔离跳过）a/poster.jpg: timeout")
        parsed = _parse_sys_logs(formatted, "sync")
        self.assertGreater(len(parsed), 2)
        for it in parsed[:-1]:
            self.assertFalse(it["error"], f"正常进度行误标为异常日志: {it['msg']}")
        self.assertTrue(parsed[-1]["error"], "真实单文件下载失败行应保留异常标记")

    def test_l1_l2_limit_equal_need_not_limit_and_drop_map_summary(self) -> None:
        clk = _FakeClock()
        emitted: list[dict] = []
        logs: list[str] = []
        # limit == need 且有 1 个失败，没有被限额延后的条目 -> state 为 done 而非 limit
        with StageProgress("metadata", [("m1", 10)], limit=10, logger=logs.append, emit=emitted.append, clock=clk, threaded=False) as prog:
            for i in range(10):
                clk.advance(3.0)
                prog.settle(0, "failed" if i == 0 else "ok", 100)
        self.assertEqual(emitted[-1]["state"], "done")

        # drop_map 场景：上报 dropped_maps 且仍缺计数不把被跳过的硬链接目录减没
        emitted2: list[dict] = []
        logs2: list[str] = []
        with StageProgress("metadata", [("m_fat", 5)], limit=None, logger=logs2.append, emit=emitted2.append, clock=clk, threaded=False) as prog2:
            clk.advance(25.0)
            prog2.settle(0, "failed")
            prog2.drop_map(0)
            for _ in range(4):
                prog2.defer(0)
        self.assertEqual(emitted2[-1]["dropped_maps"], 1)
        self.assertTrue(any("不支持硬链接" in ln and "仍缺约 5 个" in ln for ln in logs2))


# ============================================================ 2. execute_metadata 与 execute_subtitles 真实接入
class TestExecutorProgressIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.tmp = Path(self._td.name)
        self.m1_root = self.tmp / "m1"
        self.m2_root = self.tmp / "m2"
        self.m1_root.mkdir()
        self.m2_root.mkdir()
        cookie = self.tmp / "cookie.txt"
        cookie.write_text("UID=900000001_A1_1; CID=c; SEID=s", encoding="utf-8")
        cfg_path = self.tmp / "config.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "base_url": "http://127.0.0.1:8098",
                    "db_path": str(self.tmp / "data" / "hub115.db"),
                    "log_dir": str(self.tmp / "logs"),
                    "account": {"cookie_path": str(cookie), "cookie_only": True},
                    "life": {"enabled": False},
                    "emby": {"enabled": False},
                    "metadata": {"enabled": True, "max_downloads_per_run": 3},
                    "mappings": [
                        {"name": "m1", "cloud": "/M1", "local_root": str(self.m1_root), "enabled": True},
                        {"name": "m2", "cloud": "/M2", "local_root": str(self.m2_root), "enabled": True},
                    ],
                }
            ),
            encoding="utf-8",
        )
        self.cfg = load_config(cfg_path)
        self.conn = connect(self.cfg.db_path, readonly=False)
        self.addCleanup(self.conn.close)
        self.row1 = ensure_mapping_row(self.conn, name="m1", cloud_cid="100", cloud_path="/M1", local_root=str(self.m1_root), emby_root="")
        self.row2 = ensure_mapping_row(self.conn, name="m2", cloud_cid="200", cloud_path="/M2", local_root=str(self.m2_root), emby_root="")

    def test_execute_metadata_shared_limit_stats_and_progress_events(self) -> None:
        res1 = ExecResult("m1", False)
        res2 = ExecResult("m2", False)
        # m1 放 3 个（其中 1 个下载失败），m2 放 2 个；共享上限 3 -> 处理 3 个，其余 2 个 defer
        for i in range(1, 4):
            d = f"ok-m1-{i}".encode()
            rf = _make_rf(str(1000 + i), "100", f"p{i}.jpg", d)
            res1.pending_meta_ops.append(Op(kind=OpKind.META_FETCH, fid=rf.fid, dst_rel=rf.name, remote_file=rf))
        for i in range(1, 3):
            d = f"ok-m2-{i}".encode()
            rf = _make_rf(str(2000 + i), "200", f"q{i}.jpg", d)
            res2.pending_meta_ops.append(Op(kind=OpKind.META_FETCH, fid=rf.fid, dst_rel=rf.name, remote_file=rf))

        def _fake_dl(_api, rf: RemoteFile):
            if rf.fid == "1002":
                return None, "timeout"
            return f"ok-{rf.fid}".encode(), "ok"

        emitted: list[dict] = []
        logs: list[str] = []
        with patch("hub115.sync.executor.download_verified", side_effect=_fake_dl):
            execute_metadata(
                [
                    (self.cfg.mappings[0], self.row1.id, "100", res1),
                    (self.cfg.mappings[1], self.row2.id, "200", res2),
                ],
                conn=self.conn,
                api=MagicMock(),
                cfg=self.cfg,
                logger=logs.append,
                progress_emit=emitted.append,
            )

        # 原有 stats 计数完全一致
        self.assertEqual(res1.stats["meta_ok"], 2)
        self.assertEqual(res1.stats["meta_error"], 1)
        self.assertEqual(res2.stats["meta_defer"], 2)
        # 最终进度标记到达 limit 且 done == planned == 3
        final = emitted[-1]
        self.assertEqual(final["state"], "limit")
        self.assertEqual(final["done"], 3)
        self.assertEqual(final["planned"], 3)
        self.assertEqual(final["need"], 5)
        self.assertEqual(final["ok"], 2)
        self.assertEqual(final["failed"], 1)
        self.assertTrue(any("已达单次上限" in ln for ln in logs))

    def test_execute_metadata_budget_and_keyboard_interrupt_freeze(self) -> None:
        res1 = ExecResult("m1", False)
        for i in range(1, 5):
            rf = _make_rf(str(3000 + i), "100", f"b{i}.jpg", b"abc")
            res1.pending_meta_ops.append(Op(kind=OpKind.META_FETCH, fid=rf.fid, dst_rel=rf.name, remote_file=rf))

        calls = [0]

        def _dl_budget(_api, _rf):
            calls[0] += 1
            if calls[0] == 2:
                raise BudgetExceededError("budget out")
            return b"abc", "ok"

        emitted: list[dict] = []
        with patch("hub115.sync.executor.download_verified", side_effect=_dl_budget):
            execute_metadata(
                [(self.cfg.mappings[0], self.row1.id, "100", res1)],
                conn=self.conn,
                api=MagicMock(),
                cfg=self.cfg,
                logger=lambda _: None,
                progress_emit=emitted.append,
            )
        self.assertEqual(emitted[-1]["state"], "budget")
        self.assertEqual(emitted[-1]["done"], 1)
        self.assertEqual(emitted[-1]["planned"], 3)

        # KeyboardInterrupt 优雅输出 stopped 并原样抛出
        res2 = ExecResult("m1", False)
        for i in range(1, 4):
            rf = _make_rf(str(4000 + i), "100", f"k{i}.jpg", b"abc")
            res2.pending_meta_ops.append(Op(kind=OpKind.META_FETCH, fid=rf.fid, dst_rel=rf.name, remote_file=rf))
        emitted2: list[dict] = []
        with patch("hub115.sync.executor.download_verified", side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):
                execute_metadata(
                    [(self.cfg.mappings[0], self.row1.id, "100", res2)],
                    conn=self.conn,
                    api=MagicMock(),
                    cfg=self.cfg,
                    logger=lambda _: None,
                    progress_emit=emitted2.append,
                )
        self.assertEqual(emitted2[-1]["state"], "stopped")

    def test_execute_subtitles_updates_progress_and_preserves_budget_freeze(self) -> None:
        res1 = ExecResult("m1", False)
        rf = _make_rf("5001", "100", "ep1.srt", b"1\n00:00:01,000 --> 00:00:02,000\nhi\n", kind="subtitle")
        op = Op(kind=OpKind.SUB_FETCH, fid=rf.fid, dst_rel=rf.name, remote_file=rf)
        emitted: list[dict] = []
        logs: list[str] = []

        def _fake_sub(_api, _rf, dst_p: Path, **_kw):
            dst_p.write_bytes(b"hello")
            return True, dst_p.stat(), "ok"

        with patch("hub115.sync.executor.fetch_subtitle", side_effect=_fake_sub):
            with StageProgress("subtitles", [("m1", 1)], emit=emitted.append, threaded=False, log=False) as sp:
                execute_subtitles(
                    [op],
                    mapping_cfg=self.cfg.mappings[0],
                    mapping_id=self.row1.id,
                    run_id=1,
                    conn=self.conn,
                    api=MagicMock(),
                    cfg=self.cfg,
                    res=res1,
                    logger=logs.append,
                    progress=sp,
                    progress_map_idx=0,
                )
        self.assertEqual(emitted[-1]["phase"], "subtitles")
        self.assertEqual(emitted[-1]["done"], 1)
        self.assertEqual(emitted[-1]["ok"], 1)
        self.assertEqual(emitted[-1]["state"], "done")
        self.assertEqual(logs, [])

        # M1：字幕阶段预算耗尽抛出 BudgetExceededError 时，最终状态必须保持 "budget" 而非 "failed"
        res_b = ExecResult("m1", False)
        rf2 = _make_rf("5002", "100", "ep2.srt", b"sub", kind="subtitle")
        op2 = Op(kind=OpKind.SUB_FETCH, fid=rf2.fid, dst_rel=rf2.name, remote_file=rf2)
        emitted_b: list[dict] = []
        with patch("hub115.sync.executor.fetch_subtitle", side_effect=BudgetExceededError("budget")):
            with self.assertRaises(BudgetExceededError):
                with StageProgress("subtitles", [("m1", 1)], emit=emitted_b.append, threaded=False, log=False) as sp2:
                    execute_subtitles(
                        [op2],
                        mapping_cfg=self.cfg.mappings[0],
                        mapping_id=self.row1.id,
                        run_id=1,
                        conn=self.conn,
                        api=MagicMock(),
                        cfg=self.cfg,
                        res=res_b,
                        logger=None,
                        progress=sp2,
                        progress_map_idx=0,
                    )
        self.assertEqual(emitted_b[-1]["state"], "budget")

        # L9：transaction 在 KeyboardInterrupt 下必须正确 ROLLBACK（不留下未提交事务锁库）
        with self.assertRaises(KeyboardInterrupt):
            with transaction(self.conn):
                self.conn.execute("UPDATE mappings SET last_run_id = 999 WHERE id = ?", (self.row1.id,))
                raise KeyboardInterrupt()
        row_chk = self.conn.execute("SELECT last_run_id FROM mappings WHERE id = ?", (self.row1.id,)).fetchone()
        self.assertNotEqual(row_chk[0], 999)


# ============================================================ 3. TaskManager 截获标记行、SSE 唤醒与强退兜底
class TestTaskManagerProgressInterception(unittest.TestCase):
    def test_intercept_marker_no_log_pollution_wait_update_and_exit_fallback(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        tmp = Path(td.name)
        cfg_path = tmp / "config.json"
        cfg_path.write_text("{}", encoding="utf-8")

        tm = TaskManager(
            config_path=cfg_path,
            data_dir=tmp / "data",
            log_dir=tmp / "logs",
            repo_root=tmp,
        )

        # 假子进程：先打普通日志，再发进度标记行，暂停 0.25s 供测试观测 current() 与 wait_update()，再模拟非正常退出（不发 done）
        script = (
            "import sys, time, os\n"
            "assert os.environ.get('HUB115_PROGRESS') == '1'\n"
            "print('normal-line-1', flush=True)\n"
            "print('@@HUB115_PROGRESS@@ ' + '{\"v\":1,\"phase\":\"metadata\",\"state\":\"running\",\"done\":42,\"planned\":500,\"need\":3929,\"ok\":40,\"failed\":2}', flush=True)\n"
            "print('@@HUB115_PROGRESS@@ {malformed-json', flush=True)\n"
            "time.sleep(0.35)\n"
            "sys.exit(1)\n"
        )

        with patch.object(tm, "_build_cmd", return_value=[sys.executable, "-c", script]):
            rev0 = tm.progress_rev()
            tm.start(TaskSpec(label="测试进度", apply=True))

            # 无新日志行时 wait_update 必须因进度修订号递增立即唤醒
            got_prog = None
            deadline = time.monotonic() + 5.0
            cur_seq = 0
            cur_rev = rev0
            while time.monotonic() < deadline:
                _, cur_seq, new_rev = tm.wait_update(cur_seq, cur_rev, timeout=0.5)
                if new_rev != cur_rev:
                    cur_rev = new_rev
                    cur_t = tm.current()
                    if cur_t and cur_t.get("progress"):
                        got_prog = cur_t["progress"]
                        break
            self.assertIsNotNone(got_prog)
            assert got_prog is not None
            self.assertEqual(got_prog["done"], 42)
            self.assertEqual(got_prog["planned"], 500)

            # 等子进程结束并 join 读取线程（M3：避免 _finalize 置空闲后读取线程尚未写完 task_1.log）
            deadline2 = time.monotonic() + 5.0
            while tm.busy and time.monotonic() < deadline2:
                time.sleep(0.05)
            for th in threading.enumerate():
                if th.name == "hub115-task-1":
                    th.join(timeout=3.0)

        self.assertIsNone(tm.current())
        # 标记行绝不进入任务日志文件与环形缓冲；强退后必须补一条停驻兜底行
        log_txt = tm.log_path(1).read_text(encoding="utf-8")
        self.assertNotIn(PROGRESS_MARKER, log_txt)
        self.assertIn("normal-line-1", log_txt)
        self.assertIn("元数据下载停在 42/500", log_txt)
        # 历史记录 web_tasks.json 中不含 progress 字段
        hist = tm.history(10)
        self.assertEqual(len(hist), 1)
        self.assertNotIn("progress", hist[0])
        # 原 wait_lines 接口仍兼容
        lines, seq = tm.wait_lines(0, timeout=0.05)
        self.assertGreater(seq, 0)
        self.assertFalse(any(PROGRESS_MARKER in t for _, t in lines))


if __name__ == "__main__":
    unittest.main()
