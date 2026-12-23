# -*- coding: utf-8 -*-
"""内置 Telegram 通知：发送与错误处理、去重与重启、入库识别（真实规划器和执行器，115 全部为桩）。"""

from __future__ import annotations

import hashlib
import http.client
import json
import logging
import os
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from api115.pickcode import id_to_pickcode
from hub115.core.config import TelegramCfg, load_config, telegram_problem
from hub115.core.db import connect
from hub115.sync import ingest
from hub115.sync.remote import RemoteFile, RemoteTree
from hub115.web import telegram, tgapi, webhook
from hub115.web.config_store import ConfigError, ConfigStore
from hub115.web.server import WebApp, _make_handler, _Server
from test_life_per_mapping_trip import CIDS, _Env

_SECRET_PART = "AAsecretsecretsecret"
_TOKEN = f"123456:{_SECRET_PART}"
_LONG_ID = "-1009999999999123456"  # 超过 2**53，走 JS Number 会丢精度
log = logging.getLogger("test_telegram")


class _Api(ThreadingHTTPServer):
    """假 Bot API：replies[chat_id] 是依次返回的 (状态码, 响应体)，用完后返回成功。"""

    daemon_threads = True

    def __init__(self):
        self.got: list[dict] = []
        self.paths: list[str] = []
        self.replies: dict[str, list[tuple[int, dict]]] = {}
        super().__init__(("127.0.0.1", 0), _Bot)
        threading.Thread(target=self.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server_address[1]}"

    def texts(self, chat: str | None = None) -> list[str]:
        return [b["text"] for b in self.got if chat is None or b["chat_id"] == chat]


class _Bot(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.paths.append(self.path)
        self.server.got.append(body)
        queue = self.server.replies.get(body["chat_id"])
        status, reply = queue.pop(0) if queue else (200, {"ok": True, "result": {}})
        data = json.dumps(reply).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


def _fail(status: int, description: str, **parameters) -> tuple[int, dict]:
    return status, {"ok": False, "error_code": status, "description": description, "parameters": parameters}


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        env = patch.dict(os.environ, {"P115_LOCK_DIR": str(self.tmp / "locks"), "NO_PROXY": "127.0.0.1"})
        env.start()
        self.addCleanup(env.stop)
        self.api = _Api()
        self.addCleanup(self.api.server_close)
        self.addCleanup(self.api.shutdown)
        self.data = self.tmp / "data"
        self.data.mkdir()
        self.cfg_path = self.tmp / "config.json"
        self.write_config()

    def write_config(self, **tg) -> None:
        section = {"enabled": True, "bot_token": _TOKEN, "targets": [_LONG_ID], "api_base": self.api.base, **tg}
        raw = {
            "base_url": "http://127.0.0.1:8098", "db_path": str(self.data / "hub115.db"), "log_dir": str(self.tmp / "logs"),
            "account": {"cookie_path": str(self.tmp / "no-cookie"), "cookie_only": True},
            "emby": {"enabled": False}, "proxy": {"vault_key_path": str(self.tmp / "vault.key")},
            "mappings": [{"name": "tv", "label": "剧集库", "cloud": "/SecretDir", "local_root": str(self.tmp / "strm"), "emby_root": "/strm"}],
            "telegram": section,
        }
        self.cfg_path.write_text(json.dumps(raw), encoding="utf-8")
        self.cfg = load_config(self.cfg_path)

    def notifier(self) -> telegram.TelegramNotifier:
        n = telegram.TelegramNotifier(lambda: self.cfg, self.data / "web_tasks.json", log)
        n._load()
        return n

    def spool(self, rels: list[str], *, ts: float | None = None, name: str = "", removed: list | None = None, **extra) -> None:
        folder = self.data / ingest.SPOOL_DIR
        folder.mkdir(exist_ok=True)
        batch = {"ts": ts or time.time(), "mapping": "tv", "bulk": False,
                 "added": [[[f"i:{r}"], r, 0] for r in rels], "removed": removed or [],
                 "to": list(self.cfg.telegram.targets), **extra}
        (folder / (name or f"{time.time_ns()}.json")).write_text(json.dumps(batch), encoding="ascii")


class TestSending(_Base):
    def test_long_id_topic_and_general_topic(self) -> None:
        self.write_config(targets=[f"{_LONG_ID}:4", "@public_group:1", "406"])
        self.notifier()._broadcast("<b>&_*[ ]` \udcff 文件名", "alerts", 0)
        self.assertEqual([b["chat_id"] for b in self.api.got], [_LONG_ID, "@public_group", "406"])
        self.assertEqual([b.get("message_thread_id") for b in self.api.got], [4, None, None])
        self.assertEqual(self.api.got[0]["text"], "<b>&_*[ ]` ? 文件名")
        self.assertNotIn("parse_mode", self.api.got[0])
        self.assertEqual(self.api.paths[0], f"/bot{_TOKEN}/sendMessage")

    def test_long_text_is_clipped_in_utf16_units(self) -> None:
        for text in ("a" * 10000, "😀" * 5000):
            self.api.got.clear()
            self.notifier()._broadcast(text, "alerts", 0)
            sent = self.api.got[0]["text"]
            self.assertLessEqual(len(sent.encode("utf-16-le")) // 2, 4096)
            self.assertTrue(sent.endswith("…"))

    def test_one_failing_target_does_not_stop_the_others(self) -> None:
        self.write_config(targets=["1", "2", "3"])
        self.api.replies["2"] = [_fail(403, "Forbidden: bot is not a member of the supergroup chat")]
        with self.assertLogs(log, "WARNING") as logs:
            self.assertTrue(self.notifier()._broadcast("x", "alerts", 0))
        self.assertEqual([b["chat_id"] for b in self.api.got], ["1", "2", "3"])
        self.assertIn("第 2 个目标", logs.output[0])
        self.assertIn("机器人不在群里", logs.output[0])

    def test_errors_are_explained(self) -> None:
        cases = {
            "Unauthorized": (401, "Token"), "Bad Request: chat not found": (400, "找不到会话"),
            "Bad Request: message thread not found": (400, "话题不存在"), "Bad Request: TOPIC_CLOSED": (400, "话题已关闭"),
            "Bad Request: not enough rights to send text messages to the chat": (400, "没有发言权限"),
        }
        for description, (status, expected) in cases.items():
            self.api.got.clear()
            self.api.replies[_LONG_ID] = [_fail(status, description)]
            result = self.notifier().test()
            self.assertFalse(result["ok"])
            self.assertIn(expected, result["results"][0]["error"])
            self.assertEqual(len(self.api.got), 1)  # 4xx 不重试

    def test_429_waits_retry_after_with_a_cap_and_gives_up(self) -> None:
        self.api.replies[_LONG_ID] = [_fail(429, "Too Many Requests", retry_after=7), _fail(429, "x", retry_after=9999)]
        waits: list[float] = []
        reply = tgapi.send(self.cfg.telegram, _LONG_ID, "x", chats={}, on_migrate=lambda: None, wait=lambda s: waits.append(s) or True)
        self.assertEqual((reply.ok, [s for s in waits if s], len(self.api.got)), (True, [7.0, 60.0], 3))
        self.api.got.clear()
        self.api.replies[_LONG_ID] = [_fail(500, "boom")] * 9
        reply = tgapi.send(self.cfg.telegram, _LONG_ID, "x", chats={}, on_migrate=lambda: None, wait=lambda s: True)
        self.assertEqual((reply.ok, len(self.api.got)), (False, 3))

    def test_group_upgrade_redirects_once_and_is_remembered_without_touching_config(self) -> None:
        self.write_config(targets=["-42"])
        before = self.cfg_path.read_bytes()
        self.api.replies["-42"] = [_fail(400, "Bad Request: group chat was upgraded to a supergroup chat", migrate_to_chat_id=int(_LONG_ID))]
        os.chmod(self.tmp, 0o700)
        with self.assertLogs(log, "WARNING"):
            self.notifier()._broadcast("x", "alerts", 0)
        self.assertEqual([b["chat_id"] for b in self.api.got], ["-42", _LONG_ID])
        self.assertIn(_LONG_ID, self.api.got[1]["text"])
        restarted = self.notifier()
        restarted._broadcast("y", "alerts", 0)
        self.assertEqual(self.api.got[-1], {**self.api.got[-1], "chat_id": _LONG_ID, "text": "y"})
        self.assertEqual(restarted.migrated(), {"-42": _LONG_ID})
        self.assertEqual(self.cfg_path.read_bytes(), before)
        # 状态目录写不进时本进程内仍然直接用新 ID
        self.api.got.clear()
        self.api.replies["-42"] = [_fail(400, "upgraded", migrate_to_chat_id=int(_LONG_ID))]
        (self.data / "telegram_chats.json").unlink()
        n = self.notifier()
        with patch.object(os, "replace", side_effect=PermissionError), self.assertLogs(log, "WARNING"):
            n._broadcast("a", "alerts", 0)
            n._broadcast("b", "alerts", 0)
        self.assertEqual([b["chat_id"] for b in self.api.got], ["-42", _LONG_ID, _LONG_ID])

    def test_token_never_reaches_logs_or_results(self) -> None:
        self.api.replies[_LONG_ID] = [_fail(400, f"bad path /bot{_TOKEN}/sendMessage and {_SECRET_PART}")]
        with self.assertLogs(log, "WARNING") as logs:
            self.notifier()._broadcast("x", "alerts", 0)
        boom = ValueError(f"URL can't contain control characters '/bot{_TOKEN}/sendMessage'")
        with patch.object(http.client.HTTPConnection, "request", side_effect=boom):
            result = self.notifier().test()
        self.assertIn("ValueError", result["error"])
        self.assertNotIn("secret", "".join(logs.output) + json.dumps(result))
        self.assertNotIn("secret", repr(self.cfg.telegram))

    def test_dead_proxy_is_reported_and_plain_http_never_uses_a_proxy(self) -> None:
        dead = "http://127.0.0.1:1"
        self.write_config(api_base="", proxy=dead)
        self.assertIn("代理不通", self.notifier().test()["error"])
        self.write_config(proxy=dead)  # http 的本机 API：直连，代理看不到带 Token 的地址
        self.assertTrue(self.notifier().test()["ok"])

    def test_disabling_stops_a_pending_retry_at_once(self) -> None:
        self.api.replies[_LONG_ID] = [_fail(429, "x", retry_after=60)]
        n = self.notifier()
        out: list[bool] = []
        thread = threading.Thread(target=lambda: out.append(n._broadcast("x", "alerts", 0)))
        thread.start()
        while not self.api.got:
            time.sleep(0.02)
        self.write_config(enabled=False)
        thread.join(3)
        self.assertEqual((thread.is_alive(), out, len(self.api.got)), (False, [False], 1))

    def test_switched_off_nothing_more_is_sent(self) -> None:
        for kind, off in (("alerts", {"alerts": False}), ("tasks", {"tasks": False}), ("ingest", {"enabled": False})):
            with self.subTest(kind=kind):
                self.write_config(**off)
                self.assertFalse(self.notifier()._broadcast("x", kind, 0))
        self.assertEqual(self.api.got, [])
        self.write_config(targets=["-42"])  # 收到「群已升级」的同时被关闭：不再改投
        self.api.replies["-42"] = [_fail(400, "upgraded", migrate_to_chat_id=int(_LONG_ID))]
        waits: list[float] = []
        reply = tgapi.send(self.cfg.telegram, "-42", "x", chats={}, on_migrate=lambda: waits.append(False),
                           wait=lambda _: not waits)
        self.assertEqual((reply.aborted, len(self.api.got)), (True, 1))

    def test_slow_targets_stop_retrying_after_the_budget(self) -> None:
        self.write_config(targets=["1", "2"])
        self.api.replies["1"] = [_fail(500, "boom")]
        self.api.replies["2"] = [_fail(500, "boom")]
        with patch.object(telegram, "_MAX_WAIT", 0.0), self.assertLogs(log, "WARNING"):
            self.assertTrue(self.notifier()._broadcast("x", "alerts", 0))
        self.assertEqual([b["chat_id"] for b in self.api.got], ["1", "2"])

    def test_general_topic_is_the_same_target_as_no_topic(self) -> None:
        self.write_config(targets=["1", "1:1", "1:4"])
        self.assertEqual(self.cfg.telegram.targets, ("1", "1:4"))

class TestDedupAndRestart(_Base):
    def test_batches_merge_and_restart_sends_exactly_once(self) -> None:
        start = time.time()
        for lo in (1, 5, 9):
            self.spool([f"剧名 (2024)/Season 1/S01E{i:02d}.strm" for i in range(lo, lo + 4)], ts=start)
        n = self.notifier()
        n._ingest_tick(start + 10)
        self.assertEqual((self.api.got, list((self.data / ingest.SPOOL_DIR).glob("*.json"))), ([], []))
        n = self.notifier()  # 汇总等待期间进程退出
        n._ingest_tick(start + 120)
        self.assertEqual(self.api.texts(), ["📥 入库 12 项\n【剧集库】\n剧名 (2024) S01E01–E12"])
        n._ingest_tick(start + 900)
        self.notifier()._ingest_tick(start + 900)
        self.assertEqual(len(self.api.got), 1)

    def test_max_wait_forces_a_flush_while_items_keep_arriving(self) -> None:
        start = time.time()
        n = self.notifier()
        for i in range(12):
            self.spool([f"剧 (2024)/Season 1/S01E{i + 1:02d}.strm"], ts=start + i * 60)
            n._ingest_tick(start + i * 60)
        self.assertEqual(len(self.api.got), 1)
        self.assertIn("S01E01–E11", self.api.texts()[0])

    def test_crash_between_merge_and_delete_does_not_double_count(self) -> None:
        start = time.time()
        self.spool([], ts=start, name="1.json", bulk=True, n_added=3000)
        batch = json.loads((self.data / ingest.SPOOL_DIR / "1.json").read_text())
        del batch["added"]
        (self.data / ingest.SPOOL_DIR / "1.json").write_text(json.dumps(batch))
        with patch.object(Path, "unlink", side_effect=OSError("killed")), self.assertRaises(OSError):
            self.notifier()._ingest_tick(start)
        n = self.notifier()
        n._ingest_tick(start + 1)
        n._ingest_tick(start + 200)
        self.assertEqual(self.api.texts(), ["📥 入库 3000 项（数量较多，不逐条列出）\n【剧集库】\n3000 项"])

    def test_old_records_are_dropped(self) -> None:
        self.spool(["旧片 (2020)/a.strm"], ts=time.time() - 90000)
        n = self.notifier()
        n._ingest_tick(time.time())
        self.spool(["旧片 (2021)/a.strm"])
        n._ingest_tick(time.time())
        n._ingest_tick(time.time() + 90000)  # 面板停了一天多
        self.assertEqual(self.api.got, [])

    def test_long_lists_are_capped_and_deletes_only_add_a_line(self) -> None:
        now = time.time()
        self.spool([f"片{i:02d} (2024)/a.strm" for i in range(30)], removed=[["i:gone1"], ["i:gone2"]])
        n = self.notifier()
        n._ingest_tick(now)
        n._ingest_tick(now + 200)
        text = self.api.texts()[0]
        self.assertTrue(text.startswith("📥 入库 30 项\n"))
        self.assertTrue(text.endswith("另有 10 项未列出\n删除 2 项"))
        self.api.got.clear()
        self.spool([], removed=[["i:gone3"]])
        n._ingest_tick(time.time())
        n._ingest_tick(time.time() + 900)
        self.assertEqual(self.api.got, [])

    def flush(self, n: telegram.TelegramNotifier) -> list[str]:
        n._ingest_tick(time.time())
        n._ingest_tick(time.time() + 900)
        return self.api.texts()

    def test_replacing_a_pending_item_keeps_exactly_one(self) -> None:
        old, new = ["i:old", "k:tv:m:x:2024"], ["i:new", "k:tv:m:x:2024"]
        second = [[new, "x (2024)/b.strm", 1]]  # 库里已有旧版本，执行器把新版本记为替换
        for name, batches in (("same_batch", [(second, [old])]), ("add_then_delete", [(second, []), ([], [old])])):
            with self.subTest(order=name):
                self.api.got.clear()
                (self.data / "telegram_ingest.json").unlink(missing_ok=True)
                self.spool([], name="0.json", added=[[old, "x (2024)/a.strm", 0]])
                for number, (added, removed) in enumerate(batches, 1):
                    self.spool([], name=f"{number}.json", added=added, removed=removed)
                self.assertEqual(self.flush(self.notifier()), ["📥 入库 1 项\n【剧集库】\nx (2024)"])

    def test_added_then_deleted_before_flush_says_nothing(self) -> None:
        self.spool(["x (2024)/a.strm"])
        self.spool([], removed=[["i:x (2024)/a.strm"]])
        self.assertEqual(self.flush(self.notifier()), [])

    def test_stale_pending_does_not_swallow_a_new_batch(self) -> None:
        n = self.notifier()
        self.spool(["旧 (2020)/a.strm"])
        n._ingest_tick(time.time())
        later = time.time() + 90000
        self.spool(["新 (2024)/a.strm"], ts=later)
        n._ingest_tick(later)
        n._ingest_tick(later + 200)
        self.assertEqual(self.api.texts(), ["📥 入库 1 项\n【剧集库】\n新 (2024)"])

    def test_disk_errors_neither_lose_nor_repeat(self) -> None:
        n = self.notifier()
        self.spool(["x (2024)/a.strm"])
        with patch.object(Path, "read_text", side_effect=PermissionError), self.assertRaises(PermissionError):
            n._ingest_tick(time.time())  # 循环里记日志，下一轮再来
        self.assertEqual(len(list((self.data / ingest.SPOOL_DIR).glob("*.json"))), 1)
        n._ingest_tick(time.time())
        with patch.object(os, "replace", side_effect=PermissionError), self.assertLogs(log, "WARNING"):
            n._ingest_tick(time.time() + 900)  # 记不下「已发」就先不发
        self.assertEqual(self.api.got, [])
        n._ingest_tick(time.time() + 900)
        self.notifier()._ingest_tick(time.time() + 900)
        self.assertEqual(len(self.api.got), 1)

    def test_unrecognized_files_in_different_folders_are_counted_apart(self) -> None:
        self.spool(["甲/01.strm", "乙/01.strm", "丙/01.strm"])
        self.assertTrue(self.flush(self.notifier())[0].startswith("📥 入库 3 项\n"))

    def test_a_summary_falling_due_after_switching_off_is_not_sent(self) -> None:
        n = self.notifier()
        self.spool(["x (2024)/a.strm"])
        n._ingest_tick(time.time())
        self.write_config(enabled=False)
        n._ingest_tick(time.time() + 900)
        self.assertEqual(self.api.got, [])

    def test_disabling_drops_pending_and_leftovers(self) -> None:
        n = self.notifier()
        self.spool(["片 (2024)/a.strm"])
        n._ingest_tick(time.time())
        self.write_config(enabled=False)
        n.sync()
        self.assertEqual(n._thread, None)
        self.spool(["迟到 (2024)/a.strm"])  # 关闭期间旧子进程写下的
        self.write_config()
        with patch.object(telegram, "_STEP", 0.02), patch.object(telegram, "_QUIET_MIN", 0.0), \
                patch.object(webhook, "components", lambda *_: {}):
            n.sync()
            time.sleep(0.3)
            n.stop()
        self.assertEqual(self.api.got, [])
        self.assertEqual(list((self.data / ingest.SPOOL_DIR).glob("*.json")), [])

    def test_task_summaries_are_not_backfilled_or_repeated(self) -> None:
        def record(finished: float, **extra) -> dict:
            return {"label": "定时: 巡检", "apply": True, "status": "partial", "finished_at": finished,
                    "duration": 192, "totals": {"create": 12, "move": 1}, "results": [{"errors": 4}],
                    "fatal_error": "/mnt/private/trace", **extra}

        history = self.data / "web_tasks.json"
        history.write_text(json.dumps([record(time.time() - 100)]), encoding="utf-8")
        n = self.notifier()
        n._tasks_tick()
        self.assertEqual(self.api.got, [])
        n._since = time.time() - 50
        history.write_text(json.dumps([record(time.time() - 2), record(time.time() - 1, apply=False)]), encoding="utf-8")
        n._tasks_tick()
        n._tasks_tick()
        self.assertEqual(self.api.texts(), [
            "任务完成：定时: 巡检\n结果：⚠️ 部分失败 · 耗时 3 分 12 秒\n新建 12 · 改写 0 · 移动 1 · 删除 0\n错误 4 项（以上数量含未成功项）"
        ])
        self.notifier()._tasks_tick()  # 重启
        self.assertEqual(len(self.api.got), 1)


class TestFixedFields(_Base):
    """报错原文、路径、账号、Cookie、直链、Token 不是消息字段，记录里带着也进不了消息。"""

    dirty = f"/mnt/private/data UID=1_A1_2;CID=abc https://115.com/s/xyz?password=ab12 boss@example.com {_TOKEN}"

    def test_task_summary(self) -> None:
        rec = {"label": "映射: 剧集库", "status": self.dirty, "duration": self.dirty, "fatal_error": self.dirty,
               "mappings": [self.dirty], "totals": {"create": self.dirty, "delete": 2},
               "results": [{"errors": [self.dirty]}, {"errors": 1, "error": self.dirty, "name": self.dirty}]}
        self.assertEqual(telegram.task_text(rec),
                         "任务完成：映射: 剧集库\n结果：❌ 失败 · 耗时 0 秒\n新建 0 · 改写 0 · 移动 0 · 删除 2\n"
                         "错误 1 项（以上数量含未成功项）")

    def test_ingest_summary_has_no_directories(self) -> None:
        rels = ["/mnt/private/UID=1_A1/剧名 (2024)/Season 1/剧名.S01E01.strm", "/srv/secret-dir/01.strm"]
        pending = [["tv", [], rel, False, 1] for rel in rels]
        self.assertEqual(telegram.ingest_text(pending, {}, 0, lambda _: "剧集库"),
                         "📥 入库 2 项\n【剧集库】\n01\n剧名 (2024) S01E01")

    def test_component_alert_only_uses_known_words(self) -> None:
        n = self.notifier()
        with patch.object(webhook, "components", lambda *_: {"last_task": self.dirty}):
            n._tick()
            n._tick()
        self.assertEqual(self.api.texts(), ["⚠️ hub115 告警\n最近的同步任务：状态异常"])


class TestSwitching(_Base):
    """启停或换目标之后，之前攒下和正在发的都不能到新目标。"""

    def switch(self, n: telegram.TelegramNotifier, **tg) -> None:
        self.write_config(**tg)  # 同设置页保存后的热更新，但不起后台线程
        with patch.object(webhook.WebhookNotifier, "sync", lambda _: None):
            n.sync()

    def test_task_summaries_left_in_a_round(self) -> None:
        for name, steps in (("off_retarget_on", ({"enabled": False}, {"targets": ["2"]})), ("retarget", ({"targets": ["2"]},))):
            with self.subTest(order=name):
                self.write_config()
                self.api.got.clear()
                n = self.notifier()
                n._since = time.time() - 50
                records = [{"label": label, "apply": True, "status": "ok", "finished_at": time.time() - age}
                           for label, age in (("甲", 2), ("乙", 1))]
                history = self.data / "web_tasks.json"
                history.write_text(json.dumps(records), encoding="utf-8")
                real = tgapi.send

                def send_then_switch(*args, **kw):
                    reply = real(*args, **kw)
                    if len(self.api.got) == 1:
                        for step in steps:
                            self.switch(n, **step)
                    return reply

                with patch.object(tgapi, "send", side_effect=send_then_switch):
                    n._tasks_tick()
                history.write_text(json.dumps(records, indent=1), encoding="utf-8")
                n._tasks_tick()
                self.assertEqual([b["chat_id"] for b in self.api.got], [_LONG_ID])

    def test_summary_switched_while_being_marked_sent(self) -> None:
        n = self.notifier()
        self.spool(["x (2024)/a.strm"])
        n._ingest_tick(time.time())
        write = n._write_json

        def write_then_switch(path, data):
            done = write(path, data)
            if not data["pending"]:  # 记下「已发」之后、投递之前
                self.switch(n, enabled=False)
                self.switch(n, targets=["2"])
            return done

        with patch.object(n, "_write_json", side_effect=write_then_switch):
            n._ingest_tick(time.time() + 900)
        self.assertEqual(self.api.got, [])

    def test_pending_summary_does_not_follow_a_new_target(self) -> None:
        for restart in (False, True):
            with self.subTest(restart=restart):
                self.write_config()
                n = self.notifier()
                self.spool(["x (2024)/a.strm"])
                n._ingest_tick(time.time())
                if restart:  # 面板停着时改了配置
                    self.write_config(targets=["2"])
                    n = self.notifier()
                else:
                    self.switch(n, targets=["2"])
                n._ingest_tick(time.time() + 900)
                self.assertEqual(self.api.got, [])

    def test_unmerged_spool_never_follows_a_new_target(self) -> None:
        batch = {"mapping": "tv", "bulk": False, "added": [[["i:1"], "x (2024)/a.strm", 0]], "removed": []}
        for name in ("switched_while_stopped", "written_late_by_an_old_process"):
            with self.subTest(case=name):
                self.write_config(targets=["1"])
                old = self.cfg
                n = self.notifier()
                if name == "switched_while_stopped":
                    ingest.write(old, {**batch, "ts": time.time()})
                    self.write_config(targets=["2"])
                    n = self.notifier()
                else:
                    self.switch(n, targets=["2"])
                    n._ingest_tick(time.time())  # 面板已按新目标清理过
                    ingest.write(old, {**batch, "ts": time.time()})  # 换目标前启动的同步这时才写完
                n._ingest_tick(time.time())
                n._ingest_tick(time.time() + 900)
                self.assertEqual(self.api.got, [])
                self.assertEqual(list((self.data / ingest.SPOOL_DIR).glob("*.json")), [])
        ingest.write(self.cfg, {**batch, "ts": time.time()})  # 目标没变的照常发
        n._ingest_tick(time.time())
        n._ingest_tick(time.time() + 900)
        self.assertEqual([b["chat_id"] for b in self.api.got], ["2"])

    def test_switch_just_before_the_request_goes_out(self) -> None:
        test = self
        for moment in ("reading_upgraded_groups", "connecting"):
            for change in ({"enabled": False}, {"targets": ["2"]}):
                with self.subTest(moment=moment, change=change):
                    self.write_config()
                    self.api.got.clear()
                    n = self.notifier()
                    read, connection = n._read_json, http.client.HTTPConnection

                    def read_then_switch(path):
                        data = read(path)
                        if path.name == "telegram_chats.json":
                            test.switch(n, **change)
                        return data

                    class SwitchingConnection(connection):
                        def __init__(self, *args, **kw):
                            test.switch(n, **change)
                            super().__init__(*args, **kw)

                    hook = patch.object(n, "_read_json", side_effect=read_then_switch) \
                        if moment == "reading_upgraded_groups" else patch.object(http.client, "HTTPConnection", SwitchingConnection)
                    with hook:
                        self.assertFalse(n._broadcast("x", "alerts", 0))
                    self.assertEqual(self.api.got, [])

    def test_failing_cleanup_does_not_break_the_settings_reload(self) -> None:
        n = self.notifier()
        self.switch(n, enabled=False)
        self.spool(["x (2024)/a.strm"])
        with patch.object(Path, "unlink", side_effect=PermissionError):
            self.switch(n)  # 重新启用
            with self.assertRaises(PermissionError):
                n._ingest_tick(time.time())  # 清不掉就什么都不发
        n._ingest_tick(time.time())
        n._ingest_tick(time.time() + 900)
        self.assertEqual(self.api.got, [])

    def test_unreadable_state_files_are_not_treated_as_empty(self) -> None:
        chats = self.data / "telegram_chats.json"
        chats.write_text(json.dumps({"-42": _LONG_ID}), encoding="utf-8")
        (self.data / "telegram_state.json").write_text(json.dumps({"master_cookie": "invalid"}), encoding="utf-8")
        self.write_config(targets=["-43"])
        self.api.replies["-43"] = [_fail(400, "upgraded", migrate_to_chat_id=-100222)]
        texts, raw = Path.read_text, Path.read_bytes

        def guard(real):
            def read(path, *args, **kw):
                if path.name in ("telegram_chats.json", "telegram_state.json"):
                    raise PermissionError
                return real(path, *args, **kw)
            return read

        with patch.object(webhook, "components", lambda *_: {"master_cookie": "invalid"}), self.assertLogs(log, "WARNING"):
            with patch.object(Path, "read_text", guard(texts)), patch.object(Path, "read_bytes", guard(raw)):
                n = self.notifier()
                n.test()  # 期间群升级：不能拿内存里的半份记录覆盖文件
                n._tick()
                n._tick()
            self.api.got.clear()
            for _ in range(3):
                n._tick()
        self.assertEqual(self.api.got, [])
        self.assertEqual(json.loads(chats.read_text())["-42"], _LONG_ID)


class TestAlertsAndThreads(_Base):
    def test_webhook_and_telegram_deliver_independently(self) -> None:
        values = {"life": "ok", "master_cookie": "missing", "last_task": "none", "risk_pause": "none"}
        hook = replace(self.cfg.webhook, enabled=True, url=f"{self.api.base}/hook")
        self.cfg = replace(self.cfg, webhook=hook)
        self.api.replies[_LONG_ID] = [_fail(400, "Bad Request: chat not found")]
        with patch.object(webhook, "components", lambda *_: dict(values)), patch.object(webhook, "_post", return_value="") as post:
            web = webhook.WebhookNotifier(lambda: self.cfg, self.data / "web_tasks.json", log)
            tg = self.notifier()
            for n in (web, tg, web, tg):
                n._tick()
            self.assertEqual(post.call_count, 1)
            self.assertEqual(self.api.texts(), ["⚠️ hub115 告警\n115 Cookie：缺失"])
            values["master_cookie"] = "ok"
            tg = self.notifier()  # 重启后不重复告警，只报恢复
            tg._tick(), tg._tick()
        self.assertEqual(self.api.texts()[1:], ["✅ hub115 恢复\n115 Cookie：正常"])
        saved = json.loads((self.data / "webhook_state.json").read_text())
        self.assertEqual(saved["master_cookie"], "missing")  # webhook 的记录只由 webhook 改

    def test_disabled_by_default_changes_nothing(self) -> None:
        raw = json.loads(self.cfg_path.read_text())
        del raw["telegram"]
        self.cfg_path.write_text(json.dumps(raw))
        self.cfg = load_config(self.cfg_path)
        self.assertFalse(self.cfg.telegram.enabled)
        n = telegram.TelegramNotifier(lambda: self.cfg, self.data / "web_tasks.json", log)
        n.sync()
        self.assertEqual(n._thread, None)
        self.assertEqual(list(self.data.iterdir()), [])

    def test_thread_exits_quickly_when_disabled(self) -> None:
        with patch.object(telegram, "_STEP", 0.02), patch.object(webhook, "components", lambda *_: {}):
            n = self.notifier()
            n.sync()
            thread = n._thread
            self.write_config(enabled=False)
            thread.join(2)
            self.assertFalse(thread.is_alive())

    def test_bad_hand_written_config_only_disables_telegram(self) -> None:
        for bad in ({"targets": []}, {"targets": "1"}, {"targets": ["12ab"]}, {"bot_token": "x/y"},
                    {"api_base": "http://api.example.org"}, {"enabled": "yes"}):
            with self.subTest(bad=bad):
                self.write_config(**bad)
                self.assertFalse(self.cfg.telegram.enabled)
                self.assertTrue(any("Telegram" in w for w in self.cfg.warnings))
                self.assertNotIn("secret", "".join(self.cfg.warnings))
        for base in ("http://10.1.2.3:8081", "http://bot-api:8081", "https://api.example.org/base"):
            self.assertEqual(telegram_problem(TelegramCfg(api_base=base)), "")


class TestPanel(_Base):
    def test_settings_roundtrip_and_test_endpoint(self) -> None:
        app = WebApp(self.cfg, log)
        app.auth.load_or_init()
        srv = _Server(("127.0.0.1", 0), _make_handler(app, verbose=False))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.addCleanup(app.telegram.stop)

        def call(method: str, path: str, body=None):
            conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
            try:
                with patch.object(app.auth, "verify_token", return_value=True):
                    conn.request(method, path, json.dumps(body) if body is not None else None, {"X-Hub115": "1"})
                    resp = conn.getresponse()
                    return resp.status, resp.read().decode("utf-8")
            finally:
                conn.close()

        targets = [f"{_LONG_ID}:4", "@public_group"]
        status, _ = call("POST", "/api/settings", {"telegram": {"targets": targets, "bot_token": "", "proxy": ""}})
        self.assertEqual(status, 200)
        status, body = call("GET", "/api/settings")
        self.assertEqual(json.loads(body)["telegram"]["targets"], targets)
        self.assertTrue(json.loads(body)["telegram"]["bot_token_set"])
        self.assertNotIn("secret", body)
        self.assertEqual(app.cfg.telegram.bot_token, _TOKEN)
        # 手改配置写错：带账号的代理、带 Token 的 API 地址都不回显
        for bad in ({"proxy": "http://me:secretpw@clash_host:7890"}, {"api_base": f"https://api.telegram.org/bot{_TOKEN}"}):
            with self.subTest(bad=bad):
                self.write_config(**bad)
                app.cfg = self.cfg
                self.assertNotIn("secret", call("GET", "/api/settings")[1])
                with self.assertRaises(ConfigError):
                    ConfigStore(self.cfg_path).save_settings({"telegram": {"alerts": True}})
        # Token 填错地方：代理路径、API 地址路径里的后半段、发送目标，都不回显原值
        for name, bad in (
            ("proxy_path", {"proxy": f"http://127.0.0.1:7890/bot{_TOKEN}/sendMessage"}),
            ("api_base_secret", {"api_base": f"{self.api.base}/{_SECRET_PART}"}),
            ("token_as_target", {"targets": [_TOKEN]}),
        ):
            with self.subTest(case=name):
                self.write_config(**bad)
                app.cfg = self.cfg
                self.assertNotIn("secret", call("GET", "/api/settings")[1])
        self.write_config(proxy="socks5h://127.0.0.1:7890/")
        app.cfg = self.cfg
        self.assertEqual(json.loads(call("GET", "/api/settings")[1])["telegram"]["proxy"], "socks5://127.0.0.1:7890")
        for url in (f"http://127.0.0.1:7890/bot{_TOKEN}", "http://127.0.0.1:7890?a=1", "http://127.0.0.1:7890#a"):
            with self.subTest(proxy=url), self.assertRaises(ConfigError):
                ConfigStore(self.cfg_path).save_settings({"telegram": {"proxy": url}})
        self.write_config(targets=targets)
        app.cfg = self.cfg
        status, body = call("POST", "/api/telegram/test", {})
        self.assertEqual([r["ok"] for r in json.loads(body)["results"]], [True, True])
        self.assertNotIn("secret", call("GET", "/health")[1])

        store = ConfigStore(self.cfg_path)
        before = self.cfg_path.read_bytes()
        for patch_ in ({"api_base": "http://127.0.0.1:9"}, {"api_base": ""}, {"targets": ["no spaces allowed"]}, {"proxy": "ftp://x"}):
            with self.subTest(patch=patch_), self.assertRaises(ConfigError) as ctx:
                store.save_settings({"telegram": patch_})
            self.assertNotIn("secret", str(ctx.exception))
        self.assertEqual(self.cfg_path.read_bytes(), before)
        cfg = store.save_settings({"telegram": {"api_base": "", "clear_bot_token": True, "enabled": False}})
        self.assertEqual(cfg.telegram.bot_token, "")


class _Library(_Env):
    """带子目录的云端：cloud[映射] = {fid: 相对路径}；全量同步走真实 run_sync。"""

    def __init__(self, tmp: Path, *, enabled: bool = True):
        super().__init__(tmp)
        self.safety(max_delete_count=100, fsync=True)
        self.sha1: dict[str, str] = {}
        if enabled:
            self.cfg = replace(self.cfg, telegram=TelegramCfg(enabled=True, bot_token=_TOKEN, targets=("1",)))
        self.state = telegram._empty()
        self._ids: dict[str, int] = {}

    def _load_tree(self, _api, mcfg, _cfg, **kw):
        files, dirs = {}, {}
        for fid, rel in self.cloud[mcfg.name].items():
            *folders, name = rel.split("/")
            parent = mcfg.cloud
            for depth, folder in enumerate(folders):
                cid = str(int(hashlib.sha1("/".join((mcfg.name, *folders[: depth + 1])).encode()).hexdigest()[:12], 16))
                dirs[cid] = (parent, folder, tuple(folders[: depth + 1]))
                parent = cid
            sha1 = self.sha1.get(fid, hashlib.sha1(fid.encode()).hexdigest().upper())
            number = self._ids.setdefault(fid, len(self._ids) + 1)
            files[fid] = RemoteFile(fid=fid, pid=parent, name=name, size=1024, sha1=sha1, pickcode=id_to_pickcode(number, prefix="a"),
                                    mtime=1_700_000_000, dir_parts=tuple(folders), ext=".mkv", kind="video")
        return RemoteTree(
            mapping=mcfg, scan_cid=mcfg.cloud, scan_path=f"/{mcfg.name}", dirs=dirs, all_descendant_cids=set(dirs),
            files=files, unresolved_fids=set(), reported_count=len(files), listed_count=len(files), complete=True,
            snapshot_at=int(time.time()), life_cursor=kw["life_cursor"], subs_complete=True,
        )

    def put(self, m: str = "a", **files: str) -> None:
        self.cloud[m].update(files)

    def drop(self, *fids: str) -> None:
        for files in self.cloud.values():
            for fid in fids:
                files.pop(fid, None)

    def run(self, *names: str) -> str:
        """同步一次，返回此刻的汇总文本（空串表示没有可发的）。"""
        assert self.sync(*(names or ("a",))) == 0, self.logs
        return self.collect()

    def collect(self) -> str:
        folder = self.cfg.db_path.parent / ingest.SPOOL_DIR
        for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
            telegram.merge(self.state, json.loads(path.read_text()), time.time())
            path.unlink()
        st = self.state
        if not st["pending"] and not st["bulk"]:
            return ""
        return telegram.ingest_text(st["pending"], st["bulk"], len(st["deleted"]), lambda n: n)

    def flushed(self) -> None:
        self.state.update(pending=[], bulk={}, deleted=[], first=0.0, last=0.0)


def _ep(i: int, show: str = "剧名 (2024)", suffix: str = "") -> str:
    return f"{show}/Season 1/剧名.S01E{i:02d}{suffix}.mkv"


class TestWhatCountsAsNew(unittest.TestCase):
    def library(self, **kw) -> _Library:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        env = patch.dict(os.environ, {"P115_LOCK_DIR": str(Path(td.name) / "locks")})
        env.start()
        self.addCleanup(env.stop)
        return _Library(Path(td.name), **kw)

    def seeded(self) -> _Library:
        """两个库各有一个旧文件，之后的新增按增量处理。"""
        env = self.library()
        env.put(base="旧片 (2000)/旧片.mkv")
        env.put("b", baseb="另一部 (2001)/另一部.mkv")
        env.run("a", "b")
        env.flushed()
        return env

    def test_first_full_sync_only_reports_the_total(self) -> None:
        env = self.library()
        env.put(**{f"e{i}": _ep(i) for i in range(1, 4)})
        self.assertEqual(env.run(), "📥 入库 3 项\n【a】\n3 项")

    def test_episodes_and_movies_across_batches(self) -> None:
        env = self.seeded()
        env.put(**{f"e{i}": _ep(i) for i in range(1, 5)})
        env.run()
        env.put(m1="新片 (2023)/新片.2023.2160p.mkv", **{f"e{i}": _ep(i) for i in range(5, 13)})
        self.assertEqual(env.run(), "📥 入库 13 项\n【a】\n剧名 (2024) S01E01–E12\n新片 (2023)")

    def test_rename_move_and_rewrite_are_not_new(self) -> None:
        env = self.seeded()
        env.put(e1=_ep(1), e2=_ep(2))
        env.run()
        env.flushed()
        env.put(e1="改名后 (2024)/Season 1/改名.S01E01.mkv")
        self.assertEqual(env.run(), "")
        env.put(e2="剧名 (2024)/Season 1/剧名.S01E02.v2.mkv")
        self.assertEqual(env.run(), "")
        env.cfg = replace(env.cfg, base_url="http://127.0.0.1:9999")  # 全部改写
        self.assertEqual(env.run(), "")
        (env.tmp / "a" / "改名后 (2024)" / "Season 1" / "改名.S01E01.strm").unlink()  # 补写丢失的 STRM
        self.assertEqual(env.run(), "")
        self.assertEqual(env.state["deleted"], [])

    def test_version_replacement_is_not_new_in_any_order(self) -> None:
        better = {"e9": "剧名 (2024)/2160p/剧名.S01E01.2160p.mkv"}
        for order in ("same_batch", "add_then_delete", "delete_then_add"):
            with self.subTest(order=order):
                env = self.seeded()
                env.put(e1=_ep(1))
                env.run()
                env.flushed()
                if order == "same_batch":
                    env.drop("e1")
                    env.put(**better)
                    self.assertEqual(env.run(), "")
                elif order == "add_then_delete":
                    env.put(**better)
                    self.assertEqual(env.run(), "")
                    env.drop("e1")
                    self.assertEqual(env.run(), "")
                else:
                    env.drop("e1")
                    self.assertEqual(env.run(), "")
                    env.put(e9=_ep(1, suffix=".2160p"))
                    self.assertEqual(env.run(), "")
                self.assertEqual(env.state["deleted"], [])

    def test_quality_change_in_quality_folders_is_not_new(self) -> None:
        cases = (
            ("Show (2024)/1080p/Season 1/Show.S01E01.1080p.mkv", "Show (2024)/2160p/Season 1/Show.S01E01.2160p.mkv"),
            ("片子/1080p/片子.1080p.mkv", "片子/2160p/片子.2160p.mkv"),
            ("家庭/旅行.1080p.花絮.mkv", "家庭/旅行.2160p.花絮.mkv"),
        )
        for old, new in cases:
            with self.subTest(new=new):
                env = self.seeded()
                env.put(v1=old)
                env.run()
                env.flushed()
                env.drop("v1")
                env.put(v2=new)
                self.assertEqual(env.run(), "")
                self.assertEqual(env.state["deleted"], [])

    def test_huge_delete_counts_only_videos_that_had_a_strm(self) -> None:
        env = self.seeded()
        conn = connect(env.cfg.db_path)
        self.addCleanup(conn.close)
        mapping_id = conn.execute("SELECT mapping_id FROM master_files WHERE fid = 'base'").fetchone()[0]
        batch = ingest.collect(conn, mapping_id=mapping_id, mapping_name="a", created=[], paired={},
                               deletes=["base", *(f"sub{i}" for i in range(2500))])
        self.assertEqual(len(batch["removed"]), 1)

    def test_same_title_different_year_is_a_different_movie(self) -> None:
        env = self.seeded()
        env.put(d1="电影/Dune.1984.mkv")
        env.run()
        env.flushed()
        env.drop("d1")
        env.put(d2="电影/Dune.2021.mkv")
        text = env.run()
        self.assertIn("Dune (2021)", text)
        self.assertTrue(text.endswith("删除 1 项"))

    def test_cross_mapping_move_in_either_order_is_not_new(self) -> None:
        for order in (("a", "b"), ("b", "a")):
            for empty_target in (False, True):
                with self.subTest(order=order, empty_target=empty_target):
                    env = self.library()
                    env.put(base="旧片 (2000)/旧片.mkv", e1=_ep(1))
                    if not empty_target:
                        env.put("b", baseb="另一部 (2001)/另一部.mkv")
                    env.run("a", "b")
                    env.flushed()
                    env.drop("e1")
                    env.put("b", e1=_ep(1))
                    self.assertEqual(env.run(*order), "")
                    self.assertEqual(env.state["deleted"], [])

    def test_placeholder_that_never_had_a_strm_counts_when_it_completes(self) -> None:
        env = self.seeded()
        env.put(e1=_ep(1))
        env.sha1["e1"] = ""  # 第一次事件缺 SHA-1：只占位
        self.assertEqual(env.run(), "")
        del env.sha1["e1"]
        self.assertIn("剧名 (2024) S01E01", env.run())

    def test_life_increment_is_recorded(self) -> None:
        env = self.seeded()
        env.sync("a")
        env.ev(2, "f1", "新片.2024.mkv")
        env.tick()
        self.assertIn("新片 (2024)", env.collect())

    def test_disabled_writes_nothing_and_syncs_the_same(self) -> None:
        on, off = self.library(), self.library(enabled=False)
        for env in (on, off):
            env.put(e1=_ep(1))
            env.run()
            env.put(e2=_ep(2))
            env.run()
        self.assertFalse((off.cfg.db_path.parent / ingest.SPOOL_DIR).exists())
        self.assertEqual(off.strm("a"), on.strm("a"))

    def test_huge_first_sync_records_only_counts(self) -> None:
        ops = [SimpleNamespace(prev_row=None, fid=str(i)) for i in range(300_000)]
        batch = ingest.collect(None, mapping_id=1, mapping_name="tv", created=ops, paired={}, deletes=[])
        self.assertEqual((batch["n_added"], "added" in batch), (300_000, False))
        self.assertLess(len(json.dumps(batch)), 200)
        state = telegram._empty()
        telegram.merge(state, batch, time.time())
        self.assertIn("入库 300000 项", telegram.ingest_text(state["pending"], state["bulk"], 0, lambda n: n))

    def test_collect_failure_never_breaks_sync(self) -> None:
        env = self.seeded()
        env.put(e1=_ep(1))
        with patch.object(ingest, "describe", side_effect=RuntimeError("boom")):
            self.assertEqual(env.run(), "")
        self.assertIn("剧名.S01E01.strm", " ".join(env.strm("a")))


class TestDescribe(unittest.TestCase):
    def test_layouts(self) -> None:
        cases = {
            "剧名 (2024)/Season 2/剧名.S02E03.strm": ("剧名", "2024", 2, (3,)),
            "剧名 (2024) {tmdb-123}/S01/05.strm": ("剧名", "2024", 1, (5,)),
            "Show.Name.S01E02.1080p.WEB-DL.strm": ("Show Name", "", 1, (2,)),
            "剧名 (2024)/1080p/S01E01-E02.strm": ("剧名", "2024", 1, (1, 2)),
            "片名 (2023)/片名-1080p.strm": ("片名", "2023", 0, ()),
            "movies/Movie.Name.2022.2160p.strm": ("Movie Name", "2022", 0, ()),
            "misc/家庭录像.strm": ("", "", 0, ()),
        }
        for rel, expected in cases.items():
            with self.subTest(rel=rel):
                m = ingest.describe(rel)
                self.assertEqual((m.title, m.year, m.season, m.eps), expected)


if __name__ == "__main__":
    unittest.main()
