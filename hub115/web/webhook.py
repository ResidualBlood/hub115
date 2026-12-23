# -*- coding: utf-8 -*-
"""外发 Webhook：轮询 /health 同一套组件状态，变为异常或恢复时各 POST 一次（默认关闭）。"""

from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import datetime
from logging import Logger
from pathlib import Path

from ..core.config import HubConfig, WebhookCfg, webhook_problem
from .health import components

_POLL_SECONDS = 20.0
_RETRY_DELAYS = (0.0, 5.0, 30.0)
_TIMEOUT = 5.0
# 组件: (正常值, 视为“本次没观察到”的值)；其余取值都算异常
_RULES = {
    "life": ("ok", {"unknown", "disabled"}),
    "master_cookie": ("ok", {"unknown"}),
    "last_task": ("ok", {"unknown", "none", "stopped"}),
    "risk_pause": ("none", {"unknown"}),
}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):  # 不跟随，避免密钥请求头被带到别处
        return None


def _payload(event: str, component: str, old: str, new: str) -> bytes:
    return json.dumps({
        "event": event, "component": component, "old_state": old, "new_state": new,
        "time": datetime.now().astimezone().isoformat(timespec="seconds"),
        "message": f"{component}: {old} -> {new}",
    }).encode("utf-8")


def _post(wh: WebhookCfg, body: bytes) -> str:
    """投递一次；成功返回空串，否则返回不含地址与密钥的错误说明。"""
    try:
        req = urllib.request.Request(wh.url, data=body, method="POST", headers={
            "Content-Type": "application/json; charset=utf-8", "User-Agent": "hub115-webhook",
        })
        if wh.header_value:
            req.add_header(wh.header_name, wh.header_value)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        with opener.open(req, timeout=_TIMEOUT):
            return ""
    except urllib.error.HTTPError as exc:
        exc.close()
        return f"HTTP {exc.code}"
    except Exception as exc:  # 异常文本可能带地址或请求头，只报类型
        return type(exc).__name__


def send_test(wh: WebhookCfg) -> str:
    problem = webhook_problem(wh) or ("" if wh.url else "请先填写并保存 webhook 地址")
    return problem or _post(wh, _payload("test", "webhook", "ok", "ok"))


class WebhookNotifier:
    """轮询、去抖、记录只此一份；Telegram 通知继承本类，改写下面三项。"""

    _tag = "hub115-webhook"

    def _enabled(self, cfg: HubConfig) -> bool:
        return cfg.webhook.enabled

    def _on_change(self, cfg: HubConfig, event: str, name: str, old: str, new: str) -> bool:
        return self._deliver(cfg.webhook, event, name, old, new)

    def __init__(self, cfg_getter: Callable[[], HubConfig], history_path: Path, logger: Logger):
        self._cfg_getter = cfg_getter
        self._history_path = history_path
        self._state_path = history_path.with_name("webhook_state.json")
        self._log = logger
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._state: dict[str, str] = {}
        self._pending: dict[str, str] = {}

    def sync(self) -> None:
        """启用时确保线程在跑；面板启动与配置热更新时调用。"""
        with self._lock:
            if self._thread is None and not self._stop.is_set() and self._enabled(self._cfg_getter()):
                self._thread = threading.Thread(target=self._loop, name=self._tag, daemon=True)
                self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        self._load()
        while not self._stop.wait(_POLL_SECONDS):
            with self._lock:
                if not self._enabled(self._cfg_getter()):
                    self._thread = None
                    self._pending.clear()
                    return
            try:
                self._tick()
            except Exception as exc:
                self._log.warning("[%s] 检查异常: %s", self._tag, type(exc).__name__)

    def _tick(self) -> None:
        cfg = self._cfg_getter()
        if not self._enabled(cfg):  # 可能在本轮开始前刚被关闭
            return
        for name, value in components(cfg, self._history_path).items():
            good, ignored = _RULES[name]
            if value in ignored:
                continue
            old = self._state.get(name)
            if value == old:
                self._pending.pop(name, None)
            elif self._pending.get(name) != value:
                self._pending[name] = value  # 连续两次观察到才算变化，过滤瞬时抖动
            else:
                del self._pending[name]
                if value != good or old is not None:
                    event = "recovery" if value == good else "alert"
                    if not self._on_change(cfg, event, name, old or "unknown", value):
                        return
                # 投递结束后才记录：途中退出的话，重启后会重发
                self._state[name] = value
                self._save()

    def _deliver(self, wh: WebhookCfg, event: str, name: str, old: str, new: str) -> bool:
        """返回 False 表示面板退出或配置已变，本次作废、不更新记录。"""
        body = _payload(event, name, old, new)
        for attempt, delay in enumerate(_RETRY_DELAYS, 1):
            if self._stop.wait(delay) or self._cfg_getter().webhook != wh:
                return False
            error = _post(wh, body)
            if not error:
                break
            self._log.warning(
                "[hub115-webhook] %s %s 投递失败 (%d/%d): %s", name, event, attempt, len(_RETRY_DELAYS), error
            )
        return True  # 重试耗尽也算处理过，不无限补发

    def _load(self) -> None:
        self._state = {}
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            self._state = {k: v for k, v in data.items() if k in _RULES and isinstance(v, str)}
        except FileNotFoundError:
            pass
        except Exception as exc:
            self._log.warning("[%s] 状态记录无法读取，按首次运行处理: %s", self._tag, type(exc).__name__)

    def _save(self) -> None:
        self._write_json(self._state_path, self._state)

    def _write_json(self, path: Path, data: dict) -> bool:
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, path)
            return True
        except OSError as exc:
            self._log.warning("[%s] 保存状态记录失败: %s", self._tag, type(exc).__name__)
            return False
