# -*- coding: utf-8 -*-
"""Telegram Bot API 最小客户端（纯标准库）：https://core.telegram.org/bots/api

Token 只出现在请求路径里。错误一律用固定文案、异常类型名或已抹掉 Token 的服务端说明，
绝不带请求地址和异常文本；不跟随重定向。
"""

from __future__ import annotations

import http.client
import json
import re
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..clouds.net.proxy import ProxyError, open_https_connection
from ..core.config import TelegramCfg
from ..tidy.net import _env_proxy_for_host, parse_proxy_url

_API_BASE = "https://api.telegram.org"
_TIMEOUT = 10.0
_RETRY_DELAYS = (5.0, 30.0)
_MAX_RETRY_AFTER = 60.0
TEXT_LIMIT = 4096

_EXPLAIN = (  # (匹配 description 的正则, 说明)，按顺序匹配
    ("chat not found", "找不到会话：检查 ID 或 @用户名；群里要先拉机器人进群，私聊要先给机器人发 /start"),
    ("can't initiate conversation", "对方还没给机器人发过 /start"),
    ("blocked by the user", "机器人已被对方屏蔽"),
    ("not a member|bot was kicked", "机器人不在群里（或已被移出）"),
    ("message thread not found|topic_deleted", "话题不存在或已删除"),
    ("topic_closed", "话题已关闭"),
    ("not enough rights|no rights to send|chat_write_forbidden|chat_restricted", "机器人没有发言权限"),
)


@dataclass
class Reply:
    ok: bool = False
    error: str = ""
    retryable: bool = False
    retry_after: float = 0.0
    migrate_to: str = ""
    aborted: bool = False  # 等待重试时通知被关闭或面板退出
    status: int = 0
    result: Any = None
    unsent: bool = False  # 失败在建连或握手阶段，请求一定没有发出


def _explain(status: int, desc: str, token: str) -> str:
    if status in (401, 404):
        return "Bot Token 不对（或 API 地址错误）"
    low = desc.lower()
    for key, text in _EXPLAIN:
        if re.search(key, low):
            return text
    if status == 429:
        return "发送太频繁，被 Telegram 限流"
    for secret in filter(None, (token, token.partition(":")[2])):
        desc = desc.replace(secret, "***")
    return f"HTTP {status} {desc[:120]}".strip()


def call(tg: TelegramCfg, method: str, payload: dict, *, proxy: str = "",
         allowed: Callable[[], bool] | None = None, timeout: float = _TIMEOUT, limit: int = 65536) -> Reply:
    """调用一次 Bot API。proxy 是项目里已有的代理设置，telegram.proxy 优先。"""
    conn = None
    via_proxy = sent = False
    try:
        base = urllib.parse.urlsplit(tg.api_base or _API_BASE)
        host = base.hostname or ""
        if base.scheme == "https":
            raw = tg.proxy or proxy
            spec = parse_proxy_url(raw) if raw else _env_proxy_for_host("https", host)
            via_proxy = spec.type != "direct"
            conn = open_https_connection(host, base.port or 443, spec, timeout=timeout)
        else:  # 明文只限本机/内网（配置校验），且绝不经代理：代理会看到带 Token 的地址
            conn = http.client.HTTPConnection(host, base.port or 80, timeout=timeout)
        if allowed and not allowed():  # 已停用就连都不连
            return Reply(aborted=True)
        conn.connect()  # 单独建连：分得清失败时请求有没有发出
        if allowed and not allowed():  # 进入请求前的最后核对
            return Reply(aborted=True)
        headers = {"Content-Type": "application/json", "User-Agent": "hub115-telegram"}
        sent = True
        conn.request("POST", f"{base.path}/bot{tg.bot_token}/{method}", json.dumps(payload).encode("ascii"), headers)
        resp = conn.getresponse()
        status, body = resp.status, resp.read(limit)
    except ProxyError as exc:
        error = "代理不通" if via_proxy and exc.stage == "proxy" else "连不上 Telegram（连接或 TLS 握手失败）"
        return Reply(error=error, retryable=True, unsent=not sent)
    except Exception as exc:  # 异常文本可能带请求地址，只报类型
        return Reply(error=f"网络请求失败（{type(exc).__name__}）", retryable=True, unsent=not sent)
    finally:
        if conn is not None:
            conn.close()
    try:
        data = json.loads(body)
        if status == 200 and data.get("ok") is True:
            return Reply(ok=True, result=data.get("result"))
        params = data.get("parameters") or {}
        error = _explain(status, str(data.get("description") or ""), tg.bot_token)
        return Reply(error=error, status=status, retryable=status == 429 or status >= 500,
                     retry_after=float(params.get("retry_after") or 0), migrate_to=str(params.get("migrate_to_chat_id") or ""))
    except (ValueError, TypeError, AttributeError):
        return Reply(error=f"HTTP {status}，返回内容无法识别", retryable=status >= 500)


def clip(text: str, limit: int = TEXT_LIMIT) -> str:
    """按 UTF-16 单元截断（比按字符数保守）；孤立代理字符换掉，否则 Telegram 会拒收。"""
    text = text.encode("utf-8", "replace").decode("utf-8")
    raw = text.encode("utf-16-le")
    if len(raw) <= limit * 2:
        return text
    return raw[: (limit - 1) * 2].decode("utf-16-le", "ignore") + "…"


def send(tg: TelegramCfg, target: str, text: str, *, chats: dict[str, str], on_migrate: Callable[[], None],
         proxy: str = "", wait: Callable[[float], bool] | None = None, retry: bool = True,
         markup: dict | None = None) -> Reply:
    """发一条纯文本。chats 是「配置里的会话 ID -> 升级后的超级群组 ID」；wait 返回 False 表示不该再发，None 不重试。"""
    chat, _, thread = target.partition(":")
    payload: dict = {"link_preview_options": {"is_disabled": True}}
    if thread:
        payload["message_thread_id"] = int(thread)
    if markup:
        payload["reply_markup"] = markup
    text = clip(text)
    attempts, migrated = 0, False
    allowed = (lambda: wait(0)) if wait else None
    while True:
        reply = call(tg, "sendMessage", {**payload, "chat_id": chats.get(chat, chat), "text": text}, proxy=proxy, allowed=allowed)
        if reply.migrate_to and not migrated:  # 普通群升级成超级群组：改投新 ID 并记住
            chats[chat], migrated = reply.migrate_to, True
            on_migrate()
            note = f"\n（提示：本群已升级为超级群组，请在设置里把会话 ID 改为 {reply.migrate_to}）"
            text = clip(text, TEXT_LIMIT - len(note)) + note
            continue
        attempts += 1
        if reply.ok or wait is None or not (retry and reply.retryable) or attempts > len(_RETRY_DELAYS):
            return reply
        if not wait(min(reply.retry_after, _MAX_RETRY_AFTER) or _RETRY_DELAYS[attempts - 1]):
            return Reply(aborted=True)
