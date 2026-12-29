# -*- coding: utf-8 -*-
"""Telegram 机器人命令（默认关闭）：长轮询收命令和链接，只认配置里的用户和会话。

授权、按钮、等待中的任务都记在本类里，一把锁、一个配置版本号：相关设置一变版本号加一，
按钮和等待全部作废。什么都不落盘：停机或断线期间积压的命令直接丢弃，不补执行。
链接走面板「添加链接」同一个后端，同步走面板同一个任务入口和删除熔断。
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import threading
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from logging import Logger
from typing import Any

from ..core.config import HubConfig, TelegramCfg
from ..drive.service import DriveError
from . import health, links_api, telegram, tgapi
from .tasks import TaskBusyError, TaskSpec

_POLL, _WATCH_POLL = 25, 3  # 长轮询秒数；有任务结果要回时缩短
_RETRY_PAUSE = 1.0
_GAP = 120.0  # 超过这么久没轮询成功，先丢弃积压
_TTL, _VIEW_TTL = 600.0, 86400.0  # 操作按钮、冻结通知里「查看明细」按钮的有效期
_BUTTONS_MAX, _CHUNK = 500, 3800
_MAX_SHARES = 5
_CONFLICT = "同一个机器人正被别的程序使用"
_MENU = (("status", "组件状态、当前任务、最近结果"), ("sync", "触发增量同步，可带库名"), ("tasks", "115 离线任务列表"),
         ("id", "查看用户、会话和话题 ID"), ("help", "使用说明"))
_HELP = (
    "直接发磁力、ed2k、HTTP 或 115 分享链接（可多条，提取码写在链接里或后面），确认后提交。\n"
    "/status 组件状态、当前任务、最近结果\n/sync 触发一次增量同步；/sync 库名 只同步一个库\n"
    "/tasks 离线任务列表\n/id 查看用户、会话和话题 ID\n/help 本说明"
)
# 带这些字段的消息不是用户本人此刻直接发的
_INDIRECT = ("sender_chat", "forward_origin", "forward_date", "forward_from", "forward_from_chat", "forward_sender_name",
             "is_automatic_forward", "via_bot", "business_connection_id")
_LINKISH = re.compile(r"magnet:|ed2k://|https?://", re.I)
_STATE_ZH = {"disabled": "未开启", "unknown": "未知", "none": "无"}
_LIFE_RUN_ZH = {"ok": "正常", "idle": "没有新事件", "error": "出错", "tripped": "熔断", "flood": "事件过多", "backoff": "退避中"}
_RESULT_ZH = {"added": "✅ 已提交", "exists": "ℹ️ 已存在", "failed": "❌ 失败", "unknown": "❓ 结果不明"}
_OFFLINE_ZH = {-1: "下载失败", 0: "分配中", 1: "下载中", 2: "已完成"}
# 冻结原因里只摘取这些计数句式，其余（可能带路径、报错原文）不进消息
_REASONS = re.compile(
    r"待删数 \d+ 超过上限 \d+|待删比例 [\d.]+% \(\d+/\d+\) 超过阈值 [\d.]+%|远端返回 0 个文件但本地有 \d+ 个文件"
    r"|列举文件数与接口返回不一致 \(\d+ != \d+\)|无法溯源到根目录的孤儿文件过多 \(\d+ > \d+\)")
# 链接后端的提示里只放行固定文案，115 返回的原文不转发
_KNOWN = frozenset(links_api._ERRORS.values()) | {
    links_api.CANCELLED, "已添加", "分享已失效", "分享还在审核中，请稍后再试", "分享还在生成中，请稍后再试", "分享链接已过期"}
_PREFIXES = ("提交结果不明", "已转存 ", "目标目录", "请选择一个具体的 115 目录", "整理或合并入库作业", "这是你自己账号",
             "相同内容正在提交", "115 风控冷却", "115 触发风控", "连接 115 失败", "115 登录", "一次最多识别")


def _safe(message: Any) -> str:
    text = str(message).split("（此前")[0].split("；另有")[0]
    return text if text in _KNOWN or text.startswith(_PREFIXES) else "115 没有接受请求，详情请到面板查看"


def _clean(text: Any, limit: int = 60) -> str:
    """名称放进消息前去掉换行和控制类字符，避免伪造出别的行。"""
    out = "".join(c if c.isprintable() or c == "\u200d" else " " for c in str(text)).strip()
    return out if len(out) <= limit else out[: limit - 1] + "…"


def describe_link(url: str) -> str:
    """回显只给类型、名称和末尾几位，不出现完整链接。"""
    mark = f"指纹 {hashlib.sha256(url.encode('utf-8', 'replace')).hexdigest()[:6]}"
    low = url.lower()
    if low.startswith("magnet:"):
        kind, hit = "磁力链接", re.search(r"xt=urn:btih:([0-9a-z]+)", low)
        name = urllib.parse.parse_qs(url.partition("?")[2]).get("dn", [""])[0]
        mark = f"末尾 {hit.group(1)[-6:]}" if hit else mark
    elif low.startswith("ed2k:"):
        parts = url.split("|")
        kind, name = "ed2k 链接", urllib.parse.unquote(parts[2]) if len(parts) > 4 else ""
        if len(parts) > 4 and re.fullmatch(r"[0-9a-fA-F]{32}", parts[4]):
            mark = f"末尾 {parts[4][-6:]}"
    else:  # 网址的末尾常是签名或密码，只给指纹；路径末段像文件名才显示
        kind, u = "HTTP 链接", urllib.parse.urlsplit(url)
        last = urllib.parse.unquote(u.path.rstrip("/").rsplit("/", 1)[-1])
        name = last if re.search(r"\.[A-Za-z0-9]{2,5}$", last) else u.hostname or ""
    return f"{kind} · {_clean(name) or '（无名称）'} · {mark}"


def _chunks(text: str) -> list[str]:
    out = [""]
    for line in text.split("\n"):
        joined = f"{out[-1]}\n{line}" if out[-1] else line
        if out[-1] and len(joined.encode("utf-16-le", "replace")) > _CHUNK * 2:
            out.append(line)
        else:
            out[-1] = joined
    return out


@dataclass
class _Button:
    kind: str
    data: Any
    user: str  # 空串：任一授权用户（只用于冻结通知）
    chat: str
    thread: int
    expires: float


@dataclass(frozen=True)
class _Ctx:
    """一次操作的来源和所属版本号。"""

    epoch: int
    tg: TelegramCfg
    chat: str
    thread: int = 0
    user: str = ""

    @property
    def target(self) -> str:
        return f"{self.chat}:{self.thread}" if self.thread else self.chat


class TelegramBot:
    def __init__(self, app: Any, logger: Logger):
        self._app = app  # WebApp：cfg、tasks、links、life_runner、telegram
        self._log = logger
        self._lock = threading.RLock()
        self._stop, self._wake = threading.Event(), threading.Event()
        self._thread: threading.Thread | None = None
        self._key: tuple = ()
        self._epoch = 0
        self._state, self._error = "off", ""
        self._buttons: dict[str, _Button] = {}
        self._watch: dict[int, tuple[str, int, str]] = {}  # 任务号 -> (会话, 话题, 冻结库名)
        self._held: set[str] = set()  # 已发过冻结通知的库
        self._me = ""

    # ------------------------------------------------------------ 开关与版本号
    def _snapshot(self) -> tuple[int, TelegramCfg]:
        with self._lock:
            tg = self._app.cfg.telegram
            key = (tg.commands, tg.bot_token, tg.users, tg.targets, tg.api_base, tg.link_dir)
            if key != self._key:
                self._key, self._epoch = key, self._epoch + 1
                self._buttons.clear()
                self._watch.clear()
                if self._state == "conflict":
                    self._state = "starting"
            return self._epoch, tg

    def _alive(self, epoch: int) -> bool:
        current, tg = self._snapshot()
        return current == epoch and tg.commands and not self._stop.is_set()

    def sync(self) -> None:
        """面板启动和配置热更新时调用。"""
        with self._lock:
            _, tg = self._snapshot()
            if tg.commands and self._thread is None and not self._stop.is_set():
                self._state = "starting"
                self._thread = threading.Thread(target=self._loop, name="hub115-tgbot", daemon=True)
                self._thread.start()
        self._wake.set()

    def retry(self) -> None:
        """用户在设置页重新保存后，409 停下的轮询再试一次。"""
        with self._lock:
            if self._state == "conflict":
                self._state = "starting"
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def status(self) -> dict[str, str]:
        with self._lock:
            state = self._state if self._app.cfg.telegram.commands else "off"
            text = {"off": "未启用", "starting": "正在连接", "ok": "运行中",
                    "conflict": f"{_CONFLICT}，已停止接收命令；停掉另一个程序后重新保存本页设置",
                    "error": f"连接异常：{self._error}"}[state]
            return {"state": state, "text": text}

    # ------------------------------------------------------------ Bot API
    def _call(self, tg: TelegramCfg, method: str, payload: dict, **kw: Any) -> tgapi.Reply:
        return tgapi.call(tg, method, payload, proxy=self._app.cfg.tidy.proxy, **kw)

    def _send(self, ctx: _Ctx, text: str, rows: list[list[tuple[str, str]]] | None = None,
              allowed: Callable[[], bool] = lambda: True) -> bool:
        """回到来源会话和话题；发不出去只记日志，不改投别处。rows（按钮行）挂在最后一段上。
        每个请求发出前（含群升级后的改投）复核版本号和 allowed。"""
        def still(_seconds: float = 0) -> bool:
            return self._alive(ctx.epoch) and allowed()

        parts = _chunks(text)
        for number, part in enumerate(parts, 1):
            if not still():
                return False
            markup = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]} \
                if rows and number == len(parts) else None
            notify = self._app.telegram

            def deliver() -> tgapi.Reply:
                return tgapi.send(ctx.tg, ctx.target, part, chats=notify._known_chats(), on_migrate=notify._save_chats,
                                  proxy=self._app.cfg.tidy.proxy, markup=markup, wait=still, retry=False)

            reply = deliver()
            if reply.unsent:  # 请求一定没发出，重发一次不会重复；超时之类可能已送达的不重发
                self._stop.wait(_RETRY_PAUSE)
                reply = deliver()
            if reply.aborted:
                return False
            if not reply.ok:
                self._log.warning("[hub115-tgbot] 回复失败: %s", reply.error)
                return False
        return True

    def _button(self, ctx: _Ctx, kind: str, data: Any, *, user: str, ttl: float = _TTL) -> str:
        nonce, now = secrets.token_urlsafe(9), time.monotonic()
        with self._lock:
            if self._alive(ctx.epoch):
                for old in [n for n, b in self._buttons.items() if b.expires < now]:
                    del self._buttons[old]
                while len(self._buttons) >= _BUTTONS_MAX:
                    del self._buttons[next(iter(self._buttons))]
                self._buttons[nonce] = _Button(kind, data, user, ctx.chat, ctx.thread, now + ttl)
        return nonce

    def _ask(self, ctx: _Ctx, text: str, label: str, kind: str, data: Any) -> None:
        """发一个「确认 / 取消」，两个按钮共用一次性编号；发不出去就作废。"""
        nonce = self._button(ctx, kind, data, user=ctx.user)
        if not self._send(ctx, text, [[(label, f"y:{nonce}"), ("取消", f"n:{nonce}")]]):
            with self._lock:
                self._buttons.pop(nonce, None)

    def _chats(self, tg: TelegramCfg) -> set[str]:
        """允许发命令的会话：发送目标里的数字 ID，以及它们升级后的新 ID。"""
        moved = self._app.telegram._known_chats()
        ids = {t.partition(":")[0] for t in tg.targets if not t.startswith("@")}
        return ids | {moved[c] for c in ids if c in moved}

    # ------------------------------------------------------------ 轮询
    def _loop(self) -> None:
        offset, epoch, delay, registered = 0, 0, 0.0, False
        last_ok: float | None = None
        while not self._stop.is_set():
            with self._lock:  # 与 sync() 同一把锁里决定退出，免得关了又开时没人接手
                current, tg = self._snapshot()
                if not tg.commands:
                    self._thread, self._state = None, "off"
                    return
            if current != epoch:
                epoch, last_ok, delay, registered = current, None, 0.0, False
            if self._state == "conflict":  # 不抢：停到改设置、重新保存或重启
                last_ok, registered = None, False
                self._wake.wait(1.0)
                self._wake.clear()
                continue
            from ..core.locks import is_maintenance

            if is_maintenance():
                self._wake.wait(1.0)
                self._wake.clear()
                continue
            drain = last_ok is None or time.monotonic() - last_ok > _GAP
            poll = _WATCH_POLL if self._watch else _POLL  # 任务结果只在轮询返回后检查
            query = {"offset": -1, "limit": 1, "timeout": 0} if drain else {"offset": offset, "limit": 10, "timeout": poll}
            reply = self._call(tg, "getUpdates", {**query, "allowed_updates": ["message", "callback_query"]},
                               timeout=_POLL + 10.0, limit=4 << 20)
            if not self._alive(epoch):
                continue  # 轮询期间关了或改了设置：整批丢弃
            if drain and reply.ok:
                me = self._call(tg, "getMe", {})
                if me.ok:
                    self._me = str((me.result or {}).get("username") or "")
                else:
                    reply = me
            if not reply.ok:
                delay = self._failed(reply, delay)
                self._pause(delay, epoch)
                continue
            updates = [u for u in reply.result or [] if isinstance(u, dict) and isinstance(u.get("update_id"), int)]
            delay = 0.0
            with self._lock:
                self._state = "ok"
            if drain:
                offset = updates[-1]["update_id"] + 1 if updates else 0
            else:
                if not registered:  # 第一次长轮询没冲突，才改这个机器人的命令菜单
                    menu = [{"command": c, "description": d} for c, d in _MENU]
                    registered = self._call(tg, "setMyCommands", {"commands": menu}).ok
                for update in updates:
                    offset = update["update_id"] + 1  # 先记后做：处理出错也不重来
                    if not self._alive(epoch):
                        break
                    self._guarded(self._handle, update, epoch, tg)
                self._guarded(self._after_poll, epoch, tg)
            last_ok = time.monotonic()  # 处理耗时不算断线

    def _guarded(self, fn: Any, *args: Any) -> None:
        try:
            fn(*args)
        except Exception as exc:  # 异常文本可能带链接，只记类型
            self._log.warning("[hub115-tgbot] 处理失败: %s", type(exc).__name__)

    def _failed(self, reply: tgapi.Reply, delay: float) -> float:
        with self._lock:
            if reply.status == 409:
                self._state = "conflict"
                self._log.warning("[hub115-tgbot] %s，已停止接收命令", _CONFLICT)
                return 0.0
            if (self._state, self._error) != ("error", reply.error):
                self._log.warning("[hub115-tgbot] 接收命令失败: %s", reply.error)
            self._state, self._error = "error", reply.error
        return reply.retry_after or min(60.0, max(5.0, delay * 2))

    def _pause(self, seconds: float, epoch: int) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and self._alive(epoch):
            self._wake.wait(0.5)
            self._wake.clear()

    # ------------------------------------------------------------ 身份核对
    def _handle(self, update: dict, epoch: int, tg: TelegramCfg) -> None:
        if query := update.get("callback_query"):
            return self._callback(query, epoch, tg)
        msg = update.get("message")
        if not msg:
            return  # 编辑过的消息、频道消息等一律不处理
        chat, user = msg.get("chat") or {}, msg.get("from") or {}
        chat_id, user_id = str(chat.get("id")), str(user.get("id"))
        if chat_id not in self._chats(tg):
            return
        if new := msg.get("migrate_to_chat_id"):  # Telegram 的服务消息：群升级
            notify = self._app.telegram
            with notify._chats_lock:
                notify._known_chats()[chat_id] = str(new)
            notify._save_chats()
            return
        if (chat.get("type") not in ("private", "group", "supergroup") or user.get("is_bot") or user_id not in tg.users
                or any(msg.get(k) for k in _INDIRECT)):
            return
        text = msg.get("text")
        if not isinstance(text, str):
            return
        thread = int(msg.get("message_thread_id") or 0) if msg.get("is_topic_message") else 0
        ctx = _Ctx(epoch, tg, chat_id, thread, user_id)
        private = chat.get("type") == "private"
        if text.startswith("/"):
            head, *rest = text.split(maxsplit=1)
            name, _, at = head[1:].partition("@")
            if at and at.casefold() != self._me.casefold():
                return
            command = {"help": self._help, "start": self._help, "id": self._id, "status": self._status,
                       "tasks": self._tasks, "sync": self._sync}.get(name.lower())
            if command:
                command(ctx, rest[0].strip() if rest else "")
            elif private or at:
                self._help(ctx, "")
        elif _LINKISH.search(text):
            self._links(ctx, text)
        elif private:
            self._help(ctx, "")

    def _callback(self, query: dict, epoch: int, tg: TelegramCfg) -> None:
        user, msg = query.get("from") or {}, query.get("message") or {}
        user_id, chat_id = str(user.get("id")), str((msg.get("chat") or {}).get("id"))
        verb, _, nonce = str(query.get("data") or "").partition(":")
        button = None
        if user.get("is_bot") or user_id not in tg.users or chat_id not in self._chats(tg):
            note = "无权操作"
        else:
            with self._lock:  # 一次性：在锁里取走
                found = self._buttons.get(nonce)
                here = found and chat_id in (found.chat, self._app.telegram._known_chats().get(found.chat))  # 含升级后的群
                if not self._alive(epoch) or not here or found.expires < time.monotonic():
                    note = "按钮已失效，请重新发命令"
                elif found.user and found.user != user_id:
                    note = "只有发起人能操作"
                else:
                    button = self._buttons.pop(nonce)
                    note = "已取消" if verb == "n" else "收到"
        answer = {"callback_query_id": str(query.get("id")), "text": note}
        reply = self._call(tg, "answerCallbackQuery", answer)
        if not reply.ok and not reply.status:  # 网络失败就再应答一次，重复应答没有副作用
            self._stop.wait(_RETRY_PAUSE)
            self._call(tg, "answerCallbackQuery", answer, allowed=lambda: self._alive(epoch))
        if button and verb == "y":
            ctx = _Ctx(epoch, tg, button.chat, button.thread, user_id)
            {"links": self._submit, "view": self._detail, "reconcile": self._confirm,
             "run": self._reconcile}[button.kind](ctx, button.data)

    # ------------------------------------------------------------ 命令
    def _help(self, ctx: _Ctx, _arg: str) -> None:
        self._send(ctx, _HELP)

    def _id(self, ctx: _Ctx, _arg: str) -> None:
        self._send(ctx, f"用户 ID：{ctx.user}\n会话 ID：{ctx.chat}\n话题 ID：{ctx.thread or '无'}")

    def _db(self) -> tuple[dict[str, Any], dict[str, str]] | None:
        """(life 状态, 映射旗标)；还没有数据库按空处理，读不出返回 None。"""
        cfg: HubConfig = self._app.cfg
        if not cfg.db_path.is_file():
            return {}, {}
        try:
            return health._read_db(cfg, timeout=2.0)  # 不像 /health 要立刻返回，等写入让开
        except Exception as exc:
            self._log.warning("[hub115-tgbot] 库状态暂时读不出: %s", type(exc).__name__)
            return None

    def _frozen(self) -> dict[str, str] | None:
        """启用中且已冻结的库 -> 原因摘要。"""
        db = self._db()
        if db is None:
            return None
        state, flags = db
        try:
            why = json.loads(state.get("stats_json") or "{}").get("held", {})
        except ValueError:
            why = {}
        return {m.name: "；".join(_REASONS.findall(str(why.get(m.name) or ""))) or "其他原因，详情请看面板"
                for m in self._app.cfg.mappings if m.enabled and flags.get(m.name) == "held"}

    def _label(self, name: str) -> str:
        return _clean(next((m.display_name for m in self._app.cfg.mappings if m.name == name), name))

    def _status(self, ctx: _Ctx, _arg: str) -> None:
        cfg, tasks = self._app.cfg, self._app.tasks
        lines = ["hub115 状态"]
        for name, value in health.components(cfg, tasks.history_path).items():
            title, values = telegram._COMPONENTS[name]
            lines.append(f"{title}：{_STATE_ZH.get(value) or values.get(value, value)}")
        run = self._app.life_runner.status_view()
        if run["last_run_at"]:
            report = run["last_report"] or {}
            lines.append(f"最近一次实时增量：{max(0, int(time.time() - run['last_run_at'])) // 60} 分钟前，"
                         f"{_LIFE_RUN_ZH.get(str(report.get('status')), '已运行')}，应用 {telegram._num(report.get('applied_events'))} 条变动")
        if current := tasks.current():
            lines.append(f"当前任务：{_clean(current['label'])}（已运行 {int(current.get('elapsed') or 0)} 秒）")
        else:
            lines.append("当前任务：无")
        recent = tasks.history(3)
        if recent:
            lines.append("最近任务")
        for rec in recent:
            ago = max(0, int(time.time() - (rec.get("finished_at") or 0))) // 60
            lines.append(f"· {_clean(rec.get('label'))}：{telegram._RESULTS.get(rec.get('status'), '❌ 失败')}（{ago} 分钟前）")
        frozen = self._frozen() or {}
        buttons = []
        for name in list(frozen)[:10]:  # 一库一个按钮，没有「全部处理」
            lines.append(f"已冻结：{self._label(name)}")
            buttons.append([(f"查看明细：{self._label(name)}", f"y:{self._button(ctx, 'view', name, user=ctx.user)}")])
        self._send(ctx, "\n".join(lines), buttons)

    def _tasks(self, ctx: _Ctx, _arg: str) -> None:
        try:
            rows = self._app.links.handle("offline/list", {}, lambda: self._alive(ctx.epoch))["tasks"]
        except DriveError as exc:
            self._send(ctx, f"读不到离线任务：{_safe(exc)}")
            return
        lines = [f"离线任务（前 {min(len(rows), 10)} 条）" if rows else "没有离线任务"]
        for number, task in enumerate(rows[:10], 1):
            name = "（未命名任务）" if _LINKISH.search(task["name"]) else _clean(task["name"])
            lines.append(f"{number}. {name} · {telegram._num(task['percent'])}% · {_OFFLINE_ZH.get(task['status'], '未知')}")
        self._send(ctx, "\n".join(lines))

    def _sync(self, ctx: _Ctx, arg: str) -> None:
        cfg = self._app.cfg
        enabled = [m for m in cfg.mappings if m.enabled]
        picked = enabled
        if arg:
            key = arg.casefold()
            picked = ([m for m in enabled if m.name.casefold() == key]
                      or [m for m in enabled if m.display_name.casefold() == key])
            if len(picked) != 1:
                names = "\n".join(f"· {m.name}（{_clean(m.display_name)}）" for m in enabled)
                self._send(ctx, f"没有唯一匹配的库，请用下面的名称：\n{names}")
                return
        frozen, db = self._frozen(), self._db()
        if frozen is None or db is None:
            self._send(ctx, "读不到库状态，这次没有启动，稍后再试")
            return
        if not arg and cfg.life.enabled:  # 与面板「立即检查」同一入口
            if db[0].get("paused") or db[0].get("status") == "tripped":
                self._send(ctx, "实时增量已熔断或暂停，请到面板处理")
            elif self._alive(ctx.epoch):
                self._app.life_runner.kick(force=True)
                self._send(ctx, "已触发一次实时增量检查，有任务在跑时排在其后；用 /status 看结果")
            return
        names = [m.name for m in picked if m.name not in frozen]
        if not names:  # 空列表在任务入口里等于「全部库」，绝不能传下去
            if arg:
                nonce = self._button(ctx, "view", picked[0].name, user=ctx.user)
                self._send(ctx, f"「{self._label(picked[0].name)}」已冻结，先看明细", [[("查看明细", f"y:{nonce}")]])
            else:
                self._send(ctx, "没有可同步的库（未启用或全部冻结）")
            return
        label = f"映射: {self._label(names[0])}" if arg else f"Telegram 同步 ({len(names)})"
        note = "" if arg else "实时增量未开启，"
        skipped = "" if arg or not frozen else f"\n跳过已冻结：{'、'.join(map(self._label, frozen))}"
        self._start(ctx, names, label, f"{note}将拉取云端目录树，只写入有变化的部分{skipped}")

    def _start(self, ctx: _Ctx, names: list[str], label: str, note: str, frozen: str = "") -> None:
        """面板同一个任务入口；force_delete 恒为假，删除熔断照常。"""
        with self._lock:  # 复核版本号、启动、登记回复位置一气做完
            if not names or not self._alive(ctx.epoch):
                return
            spec = TaskSpec(label=label, trigger="telegram", mappings=names, apply=True, force_refresh=True,
                            force_delete=False)
            try:
                task = self._app.tasks.start(spec)
            except TaskBusyError:
                task, error = None, "已有任务在运行，稍后再试"
            except Exception as exc:
                self._log.warning("[hub115-tgbot] 任务启动失败: %s", type(exc).__name__)
                task, error = None, "任务启动失败，请看面板"
            if task:
                self._watch[task["id"]] = (ctx.chat, ctx.thread, frozen)
        self._send(ctx, f"已启动任务 #{task['id']}：{label}\n{note}" if task else error)

    # ------------------------------------------------------------ 冻结的库
    def _detail(self, ctx: _Ctx, name: str) -> None:
        frozen = self._frozen() or {}
        if name not in frozen:
            self._send(ctx, "这个库已不在冻结状态")
            return
        safety = self._app.cfg.safety
        self._ask(ctx, f"库「{self._label(name)}」已冻结\n原因：{frozen[name]}\n"
                       f"当前删除上限：单次 {safety.max_delete_count} 项，比例 {safety.max_delete_ratio:.0%}\n"
                       "超过上限的删除只能到面板放行。", "重新对账", "reconcile", name)

    def _confirm(self, ctx: _Ctx, name: str) -> None:
        if name not in (self._frozen() or {}):
            self._send(ctx, "这个库已不在冻结状态")
            return
        self._ask(ctx, f"再次确认：只对库「{self._label(name)}」强制拉取云端并重新对账。\n"
                       "未超过上限的删除会照常执行；超过上限则保持冻结。", "确认执行", "run", name)

    def _reconcile(self, ctx: _Ctx, name: str) -> None:
        if name not in (self._frozen() or {}):
            self._send(ctx, "这个库已不在冻结状态")
            return
        self._start(ctx, [name], f"重新对账解冻：{self._label(name)}", "完成后回结果", frozen=name)

    def _after_poll(self, epoch: int, tg: TelegramCfg) -> None:
        with self._lock:
            waiting = dict(self._watch)
        if waiting:
            records = self._app.tasks.history(300)
            for rec in records:
                with self._lock:
                    place = self._watch.pop(rec.get("id"), None)
                if not place:
                    continue
                chat, thread, name = place
                ctx = _Ctx(epoch, tg, chat, thread)
                now = self._app.cfg.telegram
                # 本来就收任务摘要的会话只回一行。开关可能刚改过，所以只决定详略，结果一定回
                if now.enabled and now.tasks and ctx.target in now.targets:
                    result = telegram._RESULTS.get(rec.get("status"), "❌ 失败")
                    text = f"任务 #{rec.get('id')}（{_clean(rec.get('label'))}）结束：{result}"
                else:
                    text = telegram.task_text(rec)
                if name:
                    frozen = self._frozen()
                    if frozen is None:
                        text += "\n冻结状态暂时读不到，请看面板"
                    elif name in frozen:
                        text += f"\n库仍处于冻结状态（{frozen[name]}），请到面板处理"
                    else:
                        text += "\n库已解冻"
                self._send(ctx, text)
            if len(records) >= 300:  # 记录已被历史淘汰的任务不会再出现，不能让它一直占着短轮询
                oldest = min(int(r.get("id") or 0) for r in records)
                with self._lock:
                    for gone in [i for i in self._watch if i < oldest]:
                        del self._watch[gone]

        def notices_on() -> bool:
            now = self._app.cfg.telegram
            return now.enabled and now.alerts

        if not notices_on():
            return
        frozen = self._frozen()
        if frozen is None:
            return
        fresh, self._held = [n for n in frozen if n not in self._held], set(frozen)
        for name in fresh:
            for target in tg.targets:
                if target.startswith("@"):
                    continue
                chat, _, thread = target.partition(":")
                ctx = _Ctx(epoch, tg, chat, int(thread or 0))
                nonce = self._button(ctx, "view", name, user="", ttl=_VIEW_TTL)
                self._send(ctx, f"⚠️ hub115 库「{self._label(name)}」已冻结（删除保护）", [[("查看明细", f"y:{nonce}")]],
                           allowed=notices_on)
            if not notices_on():
                self._held.discard(name)  # 没发完告警就被关了：重新打开后再提醒

    # ------------------------------------------------------------ 链接
    def _links(self, ctx: _Ctx, text: str) -> None:
        cid, links = ctx.tg.link_dir, self._app.links
        if not cid:
            self._send(ctx, "还没设置链接保存目录：在面板「系统设置」的 Telegram 卡片里填写")
            return

        def ask(sub: str, body: dict) -> dict:
            return links.handle(sub, body, lambda: self._alive(ctx.epoch))

        try:
            items = ask("parse", {"text": text})["items"]
            offline = [x["url"] for x in items if x["kind"] == "offline"]
            shared = [x for x in items if x["kind"] == "share"]
            ignored = [f"第 {x['line']} 行：{x['reason']}" for x in items if x["kind"] == "invalid"]
            if len(offline) > links_api.MAX_OFFLINE or len(shared) > _MAX_SHARES:
                self._send(ctx, f"一次最多 {links_api.MAX_OFFLINE} 条离线链接、{_MAX_SHARES} 个分享，请分批发送")
                return
            if not offline and not shared:
                self._send(ctx, "\n".join(["没认出可提交的链接", *ignored[:10]]))
                return
            target = ask("target", {"cid": cid})
        except DriveError as exc:
            self._send(ctx, f"没有提交：{_safe(exc)}")
            return
        lines = ["识别结果："]
        lines += [f"{n}. {describe_link(url)}" for n, url in enumerate(offline, 1)]
        shares, total = [], 0
        for share in shared:
            code, receive = share["share_code"], share["receive_code"]
            head = f"115 分享（分享码末 4 位 {code[-4:]}）"
            try:
                rows: list[dict] = []
                offset = 0
                while True:
                    page = ask("share/list", {"share_code": code, "receive_code": receive, "offset": offset})
                    rows += page["items"]
                    offset = page["next_offset"]
                    if page["own"] or not page["has_more"] or page["count"] > links_api.MAX_RECEIVE:
                        break
            except DriveError as exc:
                lines.append(f"{head}：{_safe(exc)}")
                continue
            if page["own"]:
                lines.append(f"{head}：是你自己账号的分享，无需转存")
            elif page["has_more"] or total + len(rows) > links_api.MAX_RECEIVE:
                self._send(ctx, f"分享内容合计超过一次 {links_api.MAX_RECEIVE} 项，整批没有提交；请分批发送，或到面板分批勾选")
                return
            elif not rows:
                lines.append(f"{head}：没有内容")
            else:
                total += len(rows)
                names = "、".join(_clean(r["name"], 40) for r in rows[:5]) + (" 等" if len(rows) > 5 else "")
                title = _clean(page["title"])
                lines.append(f"115 分享「{title}」（分享码末 4 位 {code[-4:]}）全部 {len(rows)} 项：{names}")
                shares.append((code, receive, [r["id"] for r in rows], title))
        if ignored:
            lines.append(f"忽略 {len(ignored)} 行（{'；'.join(ignored[:5])}）")
        if not offline and not shares:
            self._send(ctx, "\n".join(lines))
            return
        strm = target["strm"]
        lines.append(f"保存到：{_clean(target['path'], 300)}")
        lines.append(f"位于映射「{_clean(strm['mapping'])}」，入库后由现有同步生成 STRM" if strm["generates"]
                     else "该目录不在任何映射内，不会生成 STRM")
        self._ask(ctx, "\n".join(lines), "确认提交", "links", (cid, target["path"], offline, shares))

    def _submit(self, ctx: _Ctx, data: tuple) -> None:
        cid, path, offline, shares = data
        lines = ["提交结果："]

        def add(sub: str, body: dict, names: list[str]) -> None:
            try:
                results = self._app.links.handle(sub, {"cid": cid, "path": path, **body},
                                                 lambda: self._alive(ctx.epoch))["results"]
            except DriveError as exc:  # 一定没有提交
                lines.extend(f"❌ {n}：{_safe(exc)}" for n in names)
                return
            except Exception as exc:
                self._log.warning("[hub115-tgbot] 提交异常: %s", type(exc).__name__)
                lines.extend(f"❓ {n}：结果不明，没有自动重发，请查看任务列表或目标目录" for n in names)
                return
            for name, res in zip(names, results):
                repeat = "（此前已提交，这次没有重发）" if res.get("repeat") else ""
                lines.append(f"{_RESULT_ZH[res['status']]} {name}：{_safe(res['message'])}{repeat}")

        if offline:
            add("offline/add", {"urls": offline}, [describe_link(u) for u in offline])
        for code, receive, ids, title in shares:
            if not self._alive(ctx.epoch):
                break
            add("share/receive", {"share_code": code, "receive_code": receive, "ids": ids}, [f"分享「{title}」"])
        self._send(ctx, "\n".join(lines))
