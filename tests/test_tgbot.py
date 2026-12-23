# -*- coding: utf-8 -*-
"""Telegram 机器人命令反例：真实 WebApp / LinksApi / 传输层跑在假 115 上，Bot API 是本机假服务。"""

from __future__ import annotations

import base64
import http.client
import json
import logging
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from api115 import transport
from hub115.core.config import load_config
from hub115.core.db import connect, ensure_mapping_row, mapping_set_held
from hub115.web import tgapi, tgbot
from hub115.web.config_store import ConfigError, ConfigStore
from hub115.web.server import WebApp
from hub115.web.tasks import TaskBusyError
from test_links import Fake115, _RC, _SUB_MAPPED, write_config

_SECRET = "AAsecretsecretsecret"
_TOKEN = f"123456:{_SECRET}"
_OWNER, _OTHER, _STRANGER = "700001", "700002", "999999"
_GROUP, _NEW_GROUP = "-1001111111111", "-1002222222222"
_MAGNET = "magnet:?xt=urn:btih:" + "a" * 34 + "123abc"
_HTTP = "https://files.example.invalid/dl/a.bin?sign=SECRETSIGN"
_SHARE = f"https://115.com/s/swgood?password={_RC}"


class _Api(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.updates: list[dict] = []
        self.fail: dict[str, list[tuple[int, str]]] = {}  # 方法 -> 依次返回的错误
        self.drop: dict[str, int] = {}  # 方法 -> 收下请求但不回应的次数
        self.slow = False  # 按请求里的 timeout 真的挂起长轮询
        super().__init__(("127.0.0.1", 0), _Bot)
        threading.Thread(target=self.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server_address[1]}"

    def of(self, method: str) -> list[dict]:
        return [b for m, b in self.calls if m == method]

    def sent(self) -> list[str]:
        return [b["text"] for b in self.of("sendMessage")]


class _Bot(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        method = self.path.rsplit("/", 1)[1]
        self.server.calls.append((method, body))
        if self.server.drop.get(method):
            self.server.drop[method] -= 1
            self.close_connection = True
            return
        status, out = 200, {"ok": True, "result": {}}
        if queue := self.server.fail.get(method):
            status, description, *parameters = queue.pop(0)
            out = {"ok": False, "error_code": status, "description": description, "parameters": dict(*parameters)}
        elif method == "getMe":
            out["result"] = {"username": "demo_bot"}
        elif method == "getUpdates":
            offset = body.get("offset", 0)
            if offset == -1:
                del self.server.updates[:-1]
            else:
                self.server.updates[:] = [u for u in self.server.updates if u["update_id"] >= offset]
                deadline = time.monotonic() + (body.get("timeout", 0) if self.server.slow else 0.05)
                while not self.server.updates and time.monotonic() < deadline:
                    time.sleep(0.05)
            out["result"] = self.server.updates[: body.get("limit", 100)]
        data = json.dumps(out).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class _Base(unittest.TestCase):
    life = False

    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.fake = Fake115()
        for p in (
            patch.dict(os.environ, {"P115_LOCK_DIR": str(self.tmp / "locks"), "P115_AUTH_COOKIE": str(self.tmp / "none"),
                                    "NO_PROXY": "127.0.0.1"}),
            patch.object(transport._POOL, "send", self.fake.send),
            patch.object(transport, "rsa_encrypt", lambda b: base64.b64encode(b)),
            patch.object(transport, "rsa_decrypt", lambda s: base64.b64decode(s)),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.api = _Api()
        self.addCleanup(self.api.server_close)
        self.addCleanup(self.api.shutdown)
        self.cfg_path = write_config(self.tmp)
        self.raw = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.raw["life"] = {"enabled": self.life}
        self.raw["mappings"].append({"name": "tv", "label": "剧集库", "cloud": "/TV", "local_root": str(self.tmp / "tv"),
                                     "emby_root": "/tv"})
        self.log = logging.getLogger("test_tgbot")
        self.write(save_only=True)
        self.app = WebApp(load_config(self.cfg_path), self.log)
        self.bot = self.app.telegram_bot
        self.bot._me = "demo_bot"
        self.started: list = []
        self.kicked: list = []
        self.app.tasks.start = self._start_task
        self.app.life_runner.kick = lambda *, force=False: self.kicked.append(force)
        self.addCleanup(self.bot.stop)
        self.seq = 0

    def _start_task(self, spec):
        self.started.append(spec)
        return {"id": len(self.started)}

    def write(self, save_only: bool = False, **tg) -> None:
        self.tg = {"commands": True, "bot_token": _TOKEN, "targets": [_GROUP, _OWNER], "users": [_OWNER, _OTHER],
                   "link_dir": _SUB_MAPPED, "api_base": self.api.base, **(getattr(self, "tg", {})), **tg}
        self.raw["telegram"] = self.tg
        self.cfg_path.write_text(json.dumps(self.raw), encoding="utf-8")
        if not save_only:
            self.app.cfg = load_config(self.cfg_path)

    # ------------------------------------------------ 构造更新
    def message(self, text: str, user: str = _OWNER, chat: str = _GROUP, **extra) -> dict:
        self.seq += 1
        kind = "private" if not chat.startswith("-") else "supergroup"
        return {"update_id": self.seq, "message": {"message_id": self.seq, "date": int(time.time()), "text": text,
                "chat": {"id": int(chat), "type": kind}, "from": {"id": int(user), "is_bot": False}, **extra}}

    def click(self, data: str, user: str = _OWNER, chat: str = _GROUP) -> dict:
        self.seq += 1
        return {"update_id": self.seq, "callback_query": {"id": str(self.seq), "data": data,
                "from": {"id": int(user), "is_bot": False}, "message": {"message_id": 1, "chat": {"id": int(chat)}}}}

    def feed(self, update: dict) -> None:
        epoch, tg = self.bot._snapshot()
        self.bot._handle(update, epoch, tg)

    def say(self, text: str, **kw) -> str:
        before = len(self.api.sent())
        self.feed(self.message(text, **kw))
        return "\n".join(self.api.sent()[before:])

    def buttons(self) -> list[str]:
        for body in reversed(self.api.of("sendMessage")):
            if markup := body.get("reply_markup"):
                return [b["callback_data"] for row in markup["inline_keyboard"] for b in row]
        self.fail("没有发出按钮")

    def press(self, data: str, **kw) -> tuple[str, str]:
        """返回 (点击提示, 之后发出的消息)。"""
        before = len(self.api.sent())
        self.feed(self.click(data, **kw))
        return self.api.of("answerCallbackQuery")[-1]["text"], "\n".join(self.api.sent()[before:])

    def wrote(self, ep: str = "add") -> int:
        return sum(1 for name, _ in self.fake.writes if name == ep)


class TestIdentity(_Base):
    def test_only_the_configured_person_speaking_directly_is_heard(self) -> None:
        cases = [
            dict(user=_STRANGER), dict(chat="-1009999999999"), dict(chat=_STRANGER),
            dict(sender_chat={"id": int(_GROUP)}), dict(forward_origin={"type": "user"}), dict(forward_date=1),
            dict(via_bot={"id": 5}), dict(is_automatic_forward=True), dict(business_connection_id="x"),
        ]
        for case in cases:
            for text in ("/sync", "/status", "/id", _MAGNET):
                self.feed(self.message(text, **case))
        bot_user = self.message("/sync")
        bot_user["message"]["from"]["is_bot"] = True
        self.feed(bot_user)
        edited = self.message("/sync")
        self.feed({"update_id": 500, "edited_message": edited["message"]})
        self.feed({"update_id": 501, "channel_post": edited["message"]})
        self.assertEqual((self.api.calls, self.started, self.fake.requests), ([], [], []))
        self.assertEqual(self.say("/sync@someone_else_bot"), "")
        self.assertIn(f"用户 ID：{_OWNER}", self.say("/id@Demo_Bot"))

    def test_buttons_are_bound_to_initiator_single_use_and_expire(self) -> None:
        preview = self.say(_MAGNET)
        yes, _no = self.buttons()
        self.assertEqual(self.press(yes, user=_STRANGER), ("无权操作", ""))
        self.assertEqual(self.press(yes, user=_OTHER), ("只有发起人能操作", ""))
        self.assertEqual(self.press(yes, chat=_OWNER), ("按钮已失效，请重新发命令", ""))
        self.assertEqual(self.wrote(), 0)
        note, result = self.press(yes)
        self.assertEqual((note, self.wrote()), ("收到", 1))
        self.assertIn("✅ 已提交", result)
        self.assertEqual(self.press(yes), ("按钮已失效，请重新发命令", ""))
        self.assertEqual(self.wrote(), 1)
        self.assertIn("保存到：/Media/New", preview)

        self.say(_HTTP)
        yes, no = self.buttons()
        self.bot._buttons[yes[2:]].expires = time.monotonic() - 1
        self.assertIn("已失效", self.press(yes)[0])
        self.say(_HTTP)
        yes, no = self.buttons()
        self.assertEqual(self.press(no)[0], "已取消")
        self.assertIn("已失效", self.press(yes)[0])
        self.assertEqual(self.wrote(), 1)

    def test_restart_or_settings_change_voids_old_buttons(self) -> None:
        self.say(_MAGNET)
        yes = self.buttons()[0]
        self.bot = self.app.telegram_bot = tgbot.TelegramBot(self.app, self.log)
        self.assertIn("已失效", self.press(yes)[0])
        self.say(_MAGNET)
        yes = self.buttons()[0]
        self.write(link_dir="")
        self.assertIn("已失效", self.press(yes)[0])
        self.write(link_dir=_SUB_MAPPED, commands=False)
        self.say("/sync")
        self.assertEqual((self.wrote(), self.started), (0, []))


class TestLinks(_Base):
    def test_echo_and_logs_carry_no_full_link_code_or_token(self) -> None:
        with self.assertLogs(level="DEBUG") as logs:
            self.log.debug("start")
            preview = self.say(f"{_MAGNET}&dn=My%0AShow%3C%26%3E*_%20%F0%9F%8E%AC\n{_HTTP}\n{_SHARE}")
            result = self.press(self.buttons()[0])[1]
        everything = preview + result + "\n".join(logs.output)
        for secret in (_MAGNET, "SECRETSIGN", _HTTP, _RC, "swgood", _SECRET):
            self.assertNotIn(secret, everything)
        self.assertIn("磁力链接 · My Show<&>*_ 🎬 · 末尾 123abc", preview)
        self.assertIn("HTTP 链接 · a.bin · 指纹 ", preview)
        self.assertIn("分享码末 4 位 good）全部 151 项", preview)
        self.assertNotIn("parse_mode", self.api.of("sendMessage")[0])
        self.assertEqual((self.wrote("add"), self.wrote("receive")), (1, 1))

    def test_accepted_by_115_but_timed_out_is_not_sent_twice(self) -> None:
        self.say(_MAGNET)
        self.fake.faults["add"] = "timeout_after"
        self.assertIn("结果不明", self.press(self.buttons()[0])[1])
        self.say(_MAGNET)
        self.assertIn("此前已提交", self.press(self.buttons()[0])[1])
        self.assertEqual(self.wrote(), 1)

    def test_switching_off_stops_a_write_that_is_still_waiting(self) -> None:
        self.say(_MAGNET)
        yes = self.buttons()[0]
        real = self.fake._dir

        def off_during_target_check(q, form):
            self.write(commands=False)
            return real(q, form)

        self.fake._dir = off_during_target_check
        self.feed(self.click(yes))
        self.assertEqual(self.wrote(), 0)

    def test_115_error_text_is_not_forwarded(self) -> None:
        self.say(_SHARE)
        yes = self.buttons()[0]
        self.fake.receive_reply = {"state": False, "errno": 12345, "error": "内部路径 /secret/abc"}
        result = self.press(yes)[1]
        self.assertIn("❌ 失败", result)
        self.assertNotIn("secret", result)

    def test_topic_replies_stay_in_topic_and_closed_topic_leaves_no_button(self) -> None:
        topic = dict(message_thread_id=7, is_topic_message=True)
        self.say(_MAGNET, **topic)
        self.assertEqual(self.api.of("sendMessage")[-1]["message_thread_id"], 7)
        self.bot._buttons.clear()
        self.api.fail["sendMessage"] = [(400, "Bad Request: TOPIC_CLOSED")]
        before = len(self.api.of("sendMessage"))
        self.feed(self.message(_HTTP, **topic))
        self.assertEqual((len(self.api.of("sendMessage")), self.bot._buttons), (before + 1, {}))

    def test_group_upgrade(self) -> None:
        self.assertEqual(self.say("/id", chat=_NEW_GROUP), "")
        self.feed(self.message("", user=_STRANGER, migrate_to_chat_id=int(_NEW_GROUP)))
        self.assertIn(_NEW_GROUP, self.say("/id", chat=_NEW_GROUP))

    def test_long_preview_is_split_and_button_comes_last(self) -> None:
        links = "\n".join(f"magnet:?xt=urn:btih:{i:040d}&dn=" + "名" * 80 for i in range(50))
        self.feed(self.message(links))
        parts = self.api.of("sendMessage")
        self.assertGreater(len(parts), 1)
        self.assertEqual([bool(p.get("reply_markup")) for p in parts], [False] * (len(parts) - 1) + [True])
        self.assertIn("50. ", parts[-1]["text"] + parts[-2]["text"])
        self.assertNotIn("…\n保存", parts[0]["text"])


_UPGRADED = (400, "Bad Request: group chat was upgraded to a supergroup chat", {"migrate_to_chat_id": int(_NEW_GROUP)})


class TestRevocation(_Base):
    def test_group_upgrade_reply_is_not_redirected_after_access_is_revoked(self) -> None:
        real = tgapi.call

        def revoke_on_upgrade(tg, method, payload, **kw):
            reply = real(tg, method, payload, **kw)
            if reply.migrate_to:
                self.write(targets=[_OWNER])
            return reply

        self.api.fail["sendMessage"] = [_UPGRADED]
        with patch.object(tgbot.tgapi, "call", revoke_on_upgrade):
            self.feed(self.message("/id"))
        self.assertEqual([b["chat_id"] for b in self.api.of("sendMessage")], [_GROUP])

    def test_button_still_works_when_the_upgrade_is_found_while_sending_it(self) -> None:
        self.api.fail["sendMessage"] = [_UPGRADED]
        self.say(_MAGNET)
        self.assertEqual(self.press(self.buttons()[0], chat=_NEW_GROUP)[0], "收到")
        self.assertEqual(self.wrote(), 1)

    def test_shares_over_the_limit_together_are_refused_as_a_whole(self) -> None:
        rows = [{"fid": str(5000 + i), "cid": "0", "n": f"f{i}.mkv", "s": 1, "fc": 1} for i in range(300)]
        for code in ("swbig1", "swbig2"):
            self.fake.shares[code] = {"rc": _RC, "state": 1, "owner": "555", "tree": {"0": rows}}
        text = self.say(f"https://115.com/s/swbig1?password={_RC}\nhttps://115.com/s/swbig2?password={_RC}")
        self.assertIn("请分批发送", text)
        self.assertEqual(self.bot._buttons, {})


class TestSync(_Base):
    def hold(self, name: str, reason: str = "待删数 300 超过上限 200，已抑制删除；/secret/path 出错") -> None:
        conn = connect(self.app.cfg.db_path)
        try:
            m = next(m for m in self.app.cfg.mappings if m.name == name)
            ensure_mapping_row(conn, name=name, cloud_cid="1" if name == "lib" else "2", cloud_path=m.cloud,
                               local_root=str(m.local_root), emby_root=m.emby_root)
            mapping_set_held(conn, name, reason)
        finally:
            conn.close()

    def test_sync_uses_task_entry_without_force_delete(self) -> None:
        self.say("/sync")
        self.say("/sync 剧集库")
        self.assertEqual([(s.mappings, s.apply, s.force_delete, s.force_refresh) for s in self.started],
                         [(["lib", "tv"], True, False, True), (["tv"], True, False, True)])
        self.assertIn("没有唯一匹配", self.say("/sync nope"))
        self.app.tasks.start = lambda spec: (_ for _ in ()).throw(TaskBusyError("x"))
        self.assertIn("已有任务在运行", self.say("/sync"))

    def test_all_frozen_never_becomes_all_libraries(self) -> None:
        self.hold("lib")
        self.say("/sync")
        self.assertEqual(self.started[-1].mappings, ["tv"])
        self.hold("tv")
        self.assertIn("没有可同步的库", self.say("/sync"))
        self.assertIn("已冻结", self.say("/sync tv"))
        with patch.object(tgbot.health, "_read_db", side_effect=OSError):
            self.assertIn("读不到库状态", self.say("/sync"))
        self.assertEqual(len(self.started), 1)

    def test_frozen_library_notice_detail_and_second_confirmation(self) -> None:
        self.write(enabled=True)
        self.hold("tv")
        epoch, tg = self.bot._snapshot()
        self.bot._after_poll(epoch, tg)
        self.bot._after_poll(epoch, tg)
        notices = self.api.sent()
        self.assertEqual(len(notices), 2)  # 两个目标各一次
        view = self.buttons()[0]
        detail = self.press(view, user=_OTHER, chat=_OWNER)[1]
        self.assertIn("待删数 300 超过上限 200", detail)
        self.assertNotIn("secret", detail)
        confirm = self.press(self.buttons()[0], user=_OTHER, chat=_OWNER)[1]
        self.assertIn("再次确认", confirm)
        self.assertEqual(self.started, [])
        run = self.buttons()[0]
        self.press(run, user=_OTHER, chat=_OWNER)
        self.press(run, user=_OTHER, chat=_OWNER)
        self.assertEqual(self.started[-1].label, "重新对账解冻：剧集库")
        self.assertEqual([(s.mappings, s.force_delete, s.force_refresh) for s in self.started], [(["tv"], False, True)])
        history = [{"id": 1, "label": "x", "status": "tripped", "apply": True, "finished_at": time.time()}]
        self.app.tasks.history = lambda limit=50: history
        self.bot._after_poll(epoch, tg)
        self.assertIn("仍处于冻结状态", self.api.sent()[-1])

    def test_notifications_switched_off_during_a_poll(self) -> None:
        self.write(enabled=True)
        self.hold("tv")
        epoch, tg = self.bot._snapshot()  # 轮询开始时通知还开着
        self.write(enabled=False)
        self.bot._watch[1] = (_GROUP, 0, "")
        self.app.tasks.history = lambda limit=50: [{"id": 1, "label": "x", "status": "ok", "apply": True}]
        self.bot._after_poll(epoch, tg)
        self.assertEqual([t.split("\n")[0] for t in self.api.sent()], ["任务完成：x"])

    def test_requester_always_hears_the_result_whatever_the_notification_switch_says(self) -> None:
        self.write(enabled=True)  # 任务在通知关闭时跑完、随后才打开：通知线程不会补发
        epoch, tg = self.bot._snapshot()
        self.bot._watch[1] = (_GROUP, 0, "")
        self.app.tasks.history = lambda limit=50: [{"id": 1, "label": "x", "status": "ok", "apply": True}]
        self.bot._after_poll(epoch, tg)
        self.assertEqual(self.api.sent(), ["任务 #1（x）结束：✅ 成功"])

    def test_notice_cancelled_by_switching_alerts_off_comes_back(self) -> None:
        self.write(enabled=True)
        self.hold("tv")
        real = self.bot._frozen

        def off_while_reading():
            self.write(alerts=False)
            return real()

        epoch, tg = self.bot._snapshot()
        with patch.object(self.bot, "_frozen", off_while_reading):
            self.bot._after_poll(epoch, tg)
        self.assertEqual(self.api.sent(), [])
        self.write(alerts=True)
        self.bot._after_poll(*self.bot._snapshot())
        self.assertEqual(len(self.api.sent()), 2)

    def test_no_unsolicited_notice_when_notifications_are_off(self) -> None:
        self.hold("tv")
        epoch, tg = self.bot._snapshot()
        self.bot._after_poll(epoch, tg)
        self.assertEqual(self.api.calls, [])
        self.assertIn("已冻结：剧集库", self.say("/status"))

    def test_status_and_tasks(self) -> None:
        self.assertIn("当前任务：无", self.say("/status"))
        self.fake.tasks.append({"info_hash": "f" * 40, "name": "https://x.invalid/a?sign=SECRETSIGN", "status": 1,
                                "percentDone": 40})
        text = self.say("/tasks")
        self.assertIn("（未命名任务） · 40% · 下载中", text)
        self.assertNotIn("SECRETSIGN", text)


class TestSyncWithLife(_Base):
    life = True

    def test_bare_sync_is_the_incremental_check(self) -> None:
        self.say("/sync")
        self.assertEqual((self.kicked, self.started), ([True], []))
        self.say("/sync tv")
        self.assertEqual([s.mappings for s in self.started], [["tv"]])
        with patch.object(self.bot, "_db", return_value=({"paused": 1}, {})):
            self.assertIn("熔断或暂停", self.say("/sync"))
        self.assertEqual(self.kicked, [True])


class TestPolling(_Base):
    def until(self, cond, what: str) -> None:
        end = time.time() + 10
        while not cond():
            self.assertLess(time.time(), end, what)
            time.sleep(0.02)

    def polls(self) -> int:
        return len(self.api.of("getUpdates"))

    def test_backlog_is_dropped_and_new_commands_run_once(self) -> None:
        self.api.updates = [self.message("/sync"), self.message("/sync")]
        self.bot.sync()
        self.until(lambda: self.api.of("setMyCommands"), "菜单未注册")
        self.assertEqual(self.started, [])
        self.api.updates.append(self.message("/sync"))
        self.until(lambda: self.started, "新命令未执行")
        seen = self.polls()
        self.until(lambda: self.polls() > seen + 3, "没有继续轮询")
        self.assertEqual(len(self.started), 1)
        self.assertEqual(self.bot.status()["state"], "ok")

    def test_long_outage_drops_what_piled_up(self) -> None:
        with patch.object(tgbot, "_GAP", 0.0):
            self.bot.sync()
            self.until(lambda: self.polls() > 2, "未开始轮询")
            self.api.updates.append(self.message("/sync"))
            self.until(lambda: not self.api.updates or self.polls() > 8, "未处理")
        self.assertEqual(self.started, [])

    def test_conflict_stops_instead_of_fighting(self) -> None:
        conflict = (409, "Conflict: terminated by other getUpdates request")
        self.api.fail["getUpdates"] = [conflict]
        with self.assertLogs(self.log, "WARNING") as logs:
            self.bot.sync()
            self.until(lambda: self.bot.status()["state"] == "conflict", "未报冲突")
        self.assertIn("正被别的程序使用", logs.output[0])
        time.sleep(1.5)
        self.assertEqual([m for m, _ in self.api.calls], ["getUpdates"])
        self.bot.retry()
        self.until(lambda: self.bot.status()["state"] == "ok", "重新保存后未恢复")
        self.assertNotIn("deleteWebhook", [m for m, _ in self.api.calls])

    def test_off_means_no_thread_and_switching_off_drops_the_batch(self) -> None:
        self.write(commands=False)
        self.bot.sync()
        self.assertIsNone(self.bot._thread)
        self.assertEqual(self.api.calls, [])
        self.write(commands=True)
        self.bot.sync()
        self.until(lambda: self.api.of("setMyCommands"), "未开始")
        real = self.bot._call

        def off_while_polling(tg, method, payload, **kw):
            reply = real(tg, method, payload, **kw)
            if method == "getUpdates" and reply.result:
                self.write(commands=False)
            return reply

        self.bot._call = off_while_polling
        seen = self.polls()
        self.until(lambda: self.polls() > seen + 2, "补丁未生效")
        self.api.updates.append(self.message("/sync"))
        self.until(lambda: self.bot._thread is None, "线程未退出")
        self.assertEqual((self.started, self.bot.status()["state"]), ([], "off"))


class TestFlakyNetwork(_Base):
    def setUp(self) -> None:
        super().setUp()
        self.connects, self.refuse = 0, 0
        self.while_refused = lambda: None
        real = http.client.HTTPConnection.connect

        def connect(conn):
            self.connects += 1
            if self.refuse:
                self.refuse -= 1
                self.while_refused()
                raise ConnectionRefusedError
            real(conn)

        for p in (patch.object(http.client.HTTPConnection, "connect", connect),
                  patch.object(tgbot, "_RETRY_PAUSE", 0.0, create=True)):
            p.start()
            self.addCleanup(p.stop)

    def test_reply_that_never_left_is_sent_again_without_resubmitting(self) -> None:
        self.refuse = 1
        self.assertIn("识别结果", self.say(_MAGNET))
        yes = self.buttons()[0]
        self.refuse = 1  # 这次是点按钮的应答
        note, result = self.press(yes)
        self.assertEqual((note, self.wrote()), ("收到", 1))
        self.assertIn("✅ 已提交", result)
        self.refuse = 1
        self.assertEqual(self.press(yes)[0], "按钮已失效，请重新发命令")
        self.assertEqual((len(self.api.of("answerCallbackQuery")), self.wrote()), (2, 1))

    def test_only_one_retry_and_the_command_runs_once(self) -> None:
        self.refuse = 9
        with self.assertLogs(self.log, "WARNING"):
            self.assertEqual(self.say("/sync"), "")
        self.assertEqual((self.connects, len(self.started)), (2, 1))

    def test_possibly_delivered_message_is_not_repeated_but_the_toast_is(self) -> None:
        self.api.drop["sendMessage"] = 1
        with self.assertLogs(self.log, "WARNING"):
            self.say("/sync")
        self.assertEqual((len(self.api.of("sendMessage")), len(self.started)), (1, 1))
        self.say(_MAGNET)
        yes = self.buttons()[0]
        self.api.drop["answerCallbackQuery"] = 1
        self.press(yes)
        self.assertEqual((len(self.api.of("answerCallbackQuery")), self.wrote()), (2, 1))

    def test_no_second_toast_once_access_is_revoked(self) -> None:
        self.say(_MAGNET)
        yes = self.buttons()[0]
        self.refuse, self.while_refused = 1, lambda: self.write(users=[_OTHER])
        self.feed(self.click(yes))
        self.assertEqual((self.api.of("answerCallbackQuery"), self.wrote()), ([], 0))

    def test_switched_off_sender_does_not_even_connect(self) -> None:
        reply = tgapi.call(self.app.cfg.telegram, "sendMessage", {}, allowed=lambda: False)
        self.assertEqual((reply.aborted, self.connects), (True, 0))


class TestResultDelay(_Base):
    def test_task_that_fell_out_of_history_is_forgotten(self) -> None:
        self.say("/sync tv")
        self.app.tasks.history = lambda limit=50: [{"id": i, "label": "x", "status": "ok"} for i in range(301, 1, -1)]
        self.bot._after_poll(*self.bot._snapshot())
        self.assertEqual(self.bot._watch, {})  # 否则会一直按 3 秒轮询
    def test_task_result_does_not_wait_for_the_long_poll(self) -> None:
        self.api.slow = True
        history: list[dict] = []
        self.app.tasks.history = lambda limit=50: list(history)

        def start(spec):
            threading.Timer(1.0, history.append, [{"id": 1, "label": "x", "status": "ok", "apply": True}]).start()
            return {"id": 1}

        self.app.tasks.start = start
        self.bot.sync()
        end = time.time() + 10
        while not self.api.of("getUpdates")[1:]:
            self.assertLess(time.time(), end)
            time.sleep(0.02)
        self.api.updates.append(self.message("/sync tv"))
        end = time.time() + 8
        while not any("任务完成" in t for t in self.api.sent()):
            self.assertLess(time.time(), end, "结果还在等长轮询")
            time.sleep(0.05)
        while self.api.of("getUpdates")[-1]["timeout"] != 25:  # 没有待回的任务就回到长轮询
            self.assertLess(time.time(), end, "没有恢复长轮询")
            time.sleep(0.05)


class TestLayout(_Base):
    def test_confirm_and_cancel_share_a_row_and_history_has_a_heading(self) -> None:
        self.say(_MAGNET)
        rows = self.api.of("sendMessage")[-1]["reply_markup"]["inline_keyboard"]
        self.assertEqual([[b["text"] for b in row] for row in rows], [["确认提交", "取消"]])
        self.assertNotIn("最近任务", self.say("/status"))
        self.app.tasks.history = lambda limit=50: [{"id": 1, "label": "x", "status": "ok", "finished_at": time.time()}]
        self.assertIn("当前任务：无\n最近任务\n· x：", self.say("/status"))
        self.say("/sync tv")
        self.assertEqual(self.started[-1].label, "映射: 剧集库")


class TestConfig(_Base):
    def test_commands_need_users_and_never_disable_notifications(self) -> None:
        store = ConfigStore(self.cfg_path)
        for bad in ({"users": []}, {"users": ["1087968824"]}, {"users": ["abc"]}, {"targets": ["@public_group"]},
                    {"link_dir": "0"}):
            with self.assertRaises(ConfigError, msg=str(bad)):
                store.save_settings({"telegram": bad})
        self.write(enabled=True, users=[])
        self.assertEqual((self.app.cfg.telegram.enabled, self.app.cfg.telegram.commands), (True, False))
        self.assertTrue(any("机器人命令已停用" in w for w in self.app.cfg.warnings))

    def test_bot_settings_do_not_interrupt_an_in_flight_notification(self) -> None:
        self.write(enabled=True)
        before = self.app.cfg.telegram
        self.write(users=[_OWNER], link_dir="", commands=False)
        self.assertEqual(before, self.app.cfg.telegram)


if __name__ == "__main__":
    unittest.main()
