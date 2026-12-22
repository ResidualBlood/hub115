# -*- coding: utf-8 -*-
"""Telegram 通知（默认关闭，只发不收）：组件告警与恢复、面板任务摘要、入库汇总。

状态检测和去抖沿用 WebhookNotifier，线程和状态文件各自独立；去重状态都在数据目录里。
消息只用固定字段拼成：状态枚举、任务名、映射名、数量、耗时、片名季集（认不出时只用文件名末段）。
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from collections.abc import Callable
from logging import Logger
from pathlib import Path
from typing import Any

from ..core.config import HubConfig, TelegramCfg, telegram_problem
from ..sync import ingest
from . import tgapi, webhook

_STEP = 1.0
_QUIET_MIN, _MAX_WAIT = 90.0, 600.0  # 入库合并：安静期下限与最长等待
_KEEP = 86400.0  # 超过一天的暂存、待发和抵消记录丢弃
_PENDING_MAX, _LINES_MAX, _TOKENS_MAX = 2000, 20, 20000

_COMPONENTS = {
    "life": ("实时增量同步 (Life)", {"ok": "正常", "partial": "部分映射已冻结", "stopped": "已停止（熔断或暂停）", "error": "出错"}),
    "master_cookie": ("115 Cookie", {"ok": "正常", "missing": "缺失", "invalid": "已失效"}),
    "last_task": ("最近的同步任务", {"ok": "成功", "partial": "部分失败", "tripped": "熔断或中止", "failed": "失败"}),
    "risk_pause": ("115 风控停顿", {"none": "已结束", "active": "进行中"}),
}
_RESULTS = {"ok": "✅ 成功", "partial": "⚠️ 部分失败", "tripped": "⛔ 熔断或中止", "failed": "❌ 失败",
            "lock_busy": "❌ 账号锁占用", "config_error": "❌ 配置错误", "stopped": "⏹ 已终止"}
def _spans(eps: list[int]) -> str:
    out: list[list[int]] = []
    for ep in sorted(set(eps)):
        if out and ep == out[-1][1] + 1:
            out[-1][1] = ep
        else:
            out.append([ep, ep])
    return ", ".join(f"E{a:02d}" if a == b else f"E{a:02d}–E{b:02d}" for a, b in out)


def ingest_text(pending: list[list], bulk: dict[str, int], deleted: int, label: Callable[[str], str]) -> str:
    """pending: [[映射, 身份标记, 相对路径, 是否属大批量, 现存份数]]。大批量和超过 200 项只报各映射的数量。"""
    listed: dict[str, dict] = {}  # 映射 -> {(名称, 季, 区分同名文件): [集号]}
    counts = dict(bulk)
    big = sum(counts.values()) + len(pending) > ingest.BULK_OVER
    for mapping, _, rel, many, copies in pending:
        if copies <= 0:
            continue
        if big or many or mapping in bulk:
            counts[mapping] = counts.get(mapping, 0) + 1
            continue
        media = ingest.describe(rel)
        groups = listed.setdefault(mapping, {})
        if media.eps and media.title:
            groups.setdefault((media.display, media.season, ""), []).extend(media.eps)
        else:  # 电影，或认不出的只报文件名
            name = media.display if media.title and not media.eps else media.stem
            groups.setdefault((name, None, "" if media.title else rel), [])
    lines: list[str] = []
    total, shown, hidden = sum(counts.values()), 0, 0
    for mapping in dict.fromkeys([*listed, *counts]):
        lines.append(f"【{label(mapping)}】")
        for (name, season, _), eps in sorted(listed.get(mapping, {}).items(), key=lambda kv: (kv[0][0], kv[0][1] or 0)):
            n = len(set(eps)) or 1
            total += n
            if shown < _LINES_MAX:
                shown += 1
                lines.append(name if season is None else f"{name} S{season:02d}{_spans(eps)}")
            else:
                hidden += n
        if mapping in counts:
            lines.append(f"另有 {counts[mapping]} 项（大批量不逐条列出）" if mapping in listed else f"{counts[mapping]} 项")
    head = f"📥 入库 {total} 项" + ("（数量较多，不逐条列出）" if big else "")
    if hidden:
        lines.append(f"另有 {hidden} 项未列出")
    if deleted:
        lines.append(f"删除 {deleted} 项")
    return "\n".join([head, *lines])


def _num(value: Any) -> int:
    """数量与耗时只认数字，历史记录里混进的文字（报错原文等）进不了消息。"""
    return int(value) if isinstance(value, (int, float)) else 0


def task_text(rec: dict) -> str:
    totals = rec.get("totals") or {}
    count = {k: _num(totals.get(k)) for k in ("create", "rewrite", "move", "move_dir", "delete")}
    seconds = _num(rec.get("duration"))
    spent = f"{seconds // 3600} 小时 {seconds % 3600 // 60} 分" if seconds >= 3600 else (
        f"{seconds // 60} 分 {seconds % 60} 秒" if seconds >= 60 else f"{seconds} 秒")
    text = (
        f"任务完成：{rec.get('label') or '同步'}\n"
        f"结果：{_RESULTS.get(rec.get('status'), '❌ 失败')} · 耗时 {spent}\n"
        f"新建 {count['create']} · 改写 {count['rewrite']} · 移动 {count['move'] + count['move_dir']} · 删除 {count['delete']}"
    )
    errors = sum(_num(r.get("errors")) for r in rec.get("results") or [] if isinstance(r, dict))
    return text + (f"\n错误 {errors} 项（以上数量含未成功项）" if errors else "")


def _empty() -> dict[str, Any]:
    return {"pending": [], "bulk": {}, "deleted": [], "extra": 0, "gone": {}, "swapped": {}, "seen": [], "first": 0.0,
            "last": 0.0, "to": []}


def merge(st: dict, batch: dict, now: float) -> None:
    """把一批暂存并进待发。删除与新增只要有一个身份标记相同，就是移动或替换，两边都不算。"""
    mapping, ts = str(batch["mapping"]), float(batch["ts"])
    arrived = 0
    if "added" not in batch:  # 超大批量只有数量
        arrived = int(batch.get("n_added") or 0)
        if arrived:
            st["bulk"][mapping] = st["bulk"].get(mapping, 0) + arrived
        st["extra"] += int(batch.get("n_removed") or 0)
    pending = st["pending"]
    index = {token: item for item in pending for token in item[1]}
    for tokens in batch.get("removed") or []:
        keys = set(tokens)
        item = next((index[t] for t in tokens if t in index and index[t][4] > 0), None)
        if item:  # 待发里的文件少一份：还有别的版本就照报，删光了就不报，都不算删除
            item[4] -= 1
        elif keys.intersection(st["swapped"]):
            for k in keys:
                st["swapped"].pop(k, None)
        else:
            st["gone"].update(dict.fromkeys(keys, now))
            st["deleted"].append(tokens)
    for tokens, rel, replaced in batch.get("added") or []:
        keys = set(tokens)
        item = next((index[t] for t in tokens if t in index), None)
        if item:  # 还没发出去的同一项又来了一份（多版本、洗版、删了重传）
            item[1], item[4] = sorted(keys.union(item[1])), max(item[4], 0) + 1
            index.update(dict.fromkeys(tokens, item))
        elif keys.intersection(st["gone"]):  # 删除那一半先到
            st["deleted"] = [t for t in st["deleted"] if not keys.intersection(t)]
            for k in keys:
                st["gone"].pop(k, None)
        elif replaced:
            st["swapped"].update(dict.fromkeys(keys, now))
        else:
            item = [mapping, tokens, rel, bool(batch.get("bulk")), 1]
            pending.append(item)
            index.update(dict.fromkeys(tokens, item))
            arrived += 1
    for item in pending[_PENDING_MAX:]:
        if item[4] > 0:
            st["bulk"][item[0]] = st["bulk"].get(item[0], 0) + 1
    del pending[_PENDING_MAX:]
    del st["deleted"][:-_TOKENS_MAX]
    if arrived:
        st["first"] = min(st["first"] or ts, ts)
        st["last"] = max(st["last"], ts)
    elif not st["first"] and (st["deleted"] or st["extra"]):
        st["first"] = st["last"] = ts


class TelegramNotifier(webhook.WebhookNotifier):
    _tag = "hub115-telegram"

    def __init__(self, cfg_getter: Callable[[], HubConfig], history_path: Path, logger: Logger):
        super().__init__(cfg_getter, history_path, logger)
        self._state_path = history_path.with_name("telegram_state.json")
        self._ingest_path = history_path.with_name("telegram_ingest.json")
        self._chats_path = history_path.with_name("telegram_chats.json")
        self._spool = history_path.with_name(ingest.SPOOL_DIR)
        self._ingest: dict[str, Any] | None = None
        self._chats, self._chats_loaded, self._chats_lock = {}, False, threading.RLock()  # 升级过的群
        self._since = time.time()  # 只报这之后结束的任务：重启、重新启用都不补发
        self._history_mtime = 0
        tg = cfg_getter().telegram
        self._key, self._epoch, self._epoch_lock = (tg.enabled, tg.targets), 0, threading.RLock()
        self._ingest_epoch = self._round = 0
        self._unread = False

    def _enabled(self, cfg: HubConfig) -> bool:
        return cfg.telegram.enabled

    def _snapshot(self) -> tuple[int, TelegramCfg]:
        """(版本号, 当前配置)。启停或目标一变版本号加一：之前开始的一轮作废，任务水位移到现在。"""
        with self._epoch_lock:
            tg = self._cfg_getter().telegram
            if (tg.enabled, tg.targets) != self._key:
                self._key, self._epoch, self._since = (tg.enabled, tg.targets), self._epoch + 1, time.time()
            return self._epoch, tg

    def sync(self) -> None:
        self._snapshot()  # 只记变化；清理由消费线程做，这里不碰文件，不会打断设置热更新
        super().sync()

    def _load(self) -> None:  # 暂时读不出不当成首次运行，下次检查再读
        try:
            self._state_path.read_bytes()
        except FileNotFoundError:
            pass
        except OSError as exc:
            self._unread = True
            self._log.warning("[hub115-telegram] 状态记录暂时读不出: %s", type(exc).__name__)
            return
        self._unread = False
        super()._load()

    # ------------------------------------------------------------ 线程
    def _loop(self) -> None:
        self._load()
        self._since, self._history_mtime, self._ingest = time.time(), 0, None
        next_poll = time.monotonic() + webhook._POLL_SECONDS
        while not self._stop.wait(_STEP):
            with self._lock:
                if not self._cfg_getter().telegram.enabled:
                    self._thread = None
                    self._pending.clear()
                    with contextlib.suppress(OSError):  # 删不掉也没关系：重新启用时版本号已变，会再清
                        self._drop_ingest()
                    return
            try:
                if time.monotonic() >= next_poll:
                    next_poll = time.monotonic() + webhook._POLL_SECONDS
                    self._tick()
                self._tasks_tick()
                self._ingest_tick(time.time())
            except Exception as exc:
                self._log.warning("[hub115-telegram] 检查异常: %s", type(exc).__name__)

    # ------------------------------------------------------------ 发送
    def _known_chats(self) -> dict[str, str]:
        with self._chats_lock:
            if not self._chats_loaded:
                try:
                    for old, new in self._read_json(self._chats_path).items():
                        self._chats.setdefault(str(old), str(new))
                    self._chats_loaded = True
                except OSError as exc:
                    self._log.warning("[hub115-telegram] 群升级记录暂时读不出: %s", type(exc).__name__)
            return self._chats

    def migrated(self) -> dict[str, str]:
        """配置里仍在用、但群已升级的会话 ID -> 新 ID。"""
        chats = self._known_chats()
        used = (t.partition(":")[0] for t in self._cfg_getter().telegram.targets)
        return {c: chats[c] for c in used if c in chats}

    def _save_chats(self) -> None:
        self._log.warning("[hub115-telegram] 有群已升级为超级群组，已改投新 ID；请到设置里更新目标")
        with self._chats_lock:
            self._known_chats()
            if self._chats_loaded:  # 旧记录还没读出来时不覆盖
                self._write_json(self._chats_path, dict(self._chats))

    def _wait(self, seconds: float, tg: TelegramCfg, epoch: int) -> bool:
        deadline = time.monotonic() + seconds
        while (left := deadline - time.monotonic()) > 0:
            if self._stop.wait(min(left, 0.5)) or self._snapshot() != (epoch, tg):
                return False
        return not self._stop.is_set() and self._snapshot() == (epoch, tg)

    def _broadcast(self, text: str, kind: str, epoch: int) -> bool:
        """逐个目标发送。epoch 是本轮开始时的版本号；返回 False 表示面板退出、开关已关或配置已变。"""
        current, tg = self._snapshot()
        if current != epoch or not (tg.enabled and getattr(tg, kind)):
            return False
        proxy, chats = self._cfg_getter().tidy.proxy, self._known_chats()  # 先读盘，核对之后直接发
        deadline = time.monotonic() + _MAX_WAIT / 2  # 超过后剩下的目标只发一次不重试，不让一条消息长期占住线程
        for number, target in enumerate(tg.targets, 1):
            reply = tgapi.send(
                tg, target, text, chats=chats, on_migrate=self._save_chats,
                proxy=proxy, wait=lambda s: self._wait(s, tg, epoch), retry=time.monotonic() < deadline,
            )
            if reply.aborted:
                return False
            if not reply.ok:
                self._log.warning("[hub115-telegram] 第 %d 个目标投递失败: %s", number, reply.error)
        return True

    def test(self) -> dict[str, Any]:
        cfg = self._cfg_getter()
        tg = cfg.telegram
        if problem := telegram_problem(tg) or ("" if tg.bot_token and tg.targets else "请先填写并保存 Bot Token 和目标"):
            return {"ok": False, "error": problem, "results": []}
        text, chats = "hub115 测试消息：Telegram 通知可用。", self._known_chats()
        replies = [(t, tgapi.send(tg, t, text, chats=chats, on_migrate=self._save_chats, proxy=cfg.tidy.proxy))
                   for t in tg.targets]
        results = [{"target": t, "ok": r.ok, "error": r.error} for t, r in replies]
        failed = [f"{r['target']}：{r['error']}" for r in results if not r["ok"]]
        return {"ok": not failed, "error": "；".join(failed), "results": results, "migrated": self.migrated()}

    # ------------------------------------------------------------ 三类事件
    def _tick(self) -> None:
        if self._unread:
            return self._load()  # 读出来之后下一轮再判断
        self._round, tg = self._snapshot()
        if tg.enabled and not tg.alerts:  # 关掉告警就忘掉旧状态，重开后只报当前异常
            self._pending.clear()
            if self._state:
                self._state = {}
                self._save()
            return
        super()._tick()

    def _on_change(self, cfg: HubConfig, event: str, name: str, old: str, new: str) -> bool:
        title, values = _COMPONENTS[name]
        head = "✅ hub115 恢复" if event == "recovery" else "⚠️ hub115 告警"
        return self._broadcast(f"{head}\n{title}：{values.get(new, '状态异常')}", "alerts", self._round)

    def _tasks_tick(self) -> None:
        epoch = self._snapshot()[0]
        try:
            mtime = self._history_path.stat().st_mtime_ns
            if mtime == self._history_mtime:
                return
            records = json.loads(self._history_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        self._history_mtime = mtime
        done = [r for r in records if isinstance(r, dict) and r.get("apply")
                and isinstance(r.get("finished_at"), (int, float)) and r["finished_at"] > self._since]
        for rec in sorted(done, key=lambda r: r["finished_at"]):
            with self._epoch_lock:
                if self._snapshot()[0] != epoch:  # 启停或目标变了：这一轮剩下的作废
                    return
                self._since = rec["finished_at"]  # 先记后发：宁可少发，不重发
            self._broadcast(task_text(rec), "tasks", epoch)

    def _drop_ingest(self) -> None:
        for path in [self._ingest_path, *self._spool.glob("*.json")]:
            path.unlink(missing_ok=True)
        self._ingest = None

    def _ingest_tick(self, now: float) -> None:
        cfg = self._cfg_getter()
        epoch, tg = self._snapshot()
        if epoch != self._ingest_epoch or not tg.ingest:  # 启停、目标变过或汇总关着：丢掉攒下的
            self._drop_ingest()
            self._ingest_epoch = epoch
            if not tg.ingest:
                return
        if self._ingest is None:
            data = self._read_json(self._ingest_path)  # 暂时读不出会抛错，下一轮再读
            if data.get("to") != list(tg.targets):  # 停机期间改过目标：旧待发不给新目标
                data = {}
            self._ingest = {k: data[k] if isinstance(data.get(k), type(v)) else v for k, v in _empty().items()}
        st = self._ingest
        st["to"] = list(tg.targets)
        if now - st["last"] > _KEEP:  # 停机太久的旧待发先丢掉，不能连累刚到的新批次
            st.update(pending=[], bulk={}, deleted=[], extra=0, first=0.0, last=0.0)
        for name in ("gone", "swapped"):
            st[name] = {k: t for k, t in list(st[name].items())[-_TOKENS_MAX:] if now - t <= _KEEP}
        files = sorted(self._spool.glob("*.json")) if self._spool.is_dir() else []
        for path in files:
            if path.name in st["seen"]:  # 上次合入后没来得及删
                continue
            try:
                batch = json.loads(path.read_text(encoding="ascii"))
                if batch.get("to") == list(tg.targets) and now - float(batch["ts"]) <= _KEEP:  # 写下后换过目标的丢弃
                    merge(st, batch, now)
            except OSError:
                return  # 暂时读不到：留到下一轮
            except Exception as exc:
                self._log.warning("[hub115-telegram] 丢弃无法读取的入库记录: %s", type(exc).__name__)
            st["seen"].append(path.name)
        if files:
            if not self._write_json(self._ingest_path, st):
                return  # 记不下来就不删不发，避免重启后重复
            for path in files:
                path.unlink(missing_ok=True)
            st["seen"] = [p.name for p in files if p.exists()]
        if not st["first"]:
            return
        quiet = min(_MAX_WAIT, max(_QUIET_MIN, 1.5 * cfg.life.interval))
        if now - st["last"] < quiet and now - st["first"] < _MAX_WAIT:
            return
        sent = {**st, "pending": [], "bulk": {}, "deleted": [], "extra": 0, "first": 0.0, "last": 0.0}
        if self._snapshot()[0] != epoch or not self._write_json(self._ingest_path, sent):  # 先记后发
            return
        self._ingest = sent
        if st["bulk"] or any(item[4] > 0 for item in st["pending"]):
            labels = {m.name: m.display_name for m in cfg.mappings}
            deleted = len(st["deleted"]) + st["extra"]
            self._broadcast(ingest_text(st["pending"], st["bulk"], deleted, lambda n: labels.get(n, n)), "ingest", epoch)

    # ------------------------------------------------------------ 状态文件
    def _read_json(self, path: Path) -> dict:
        """不存在或内容损坏按空处理；暂时读不出抛 OSError，由调用方留到下次。"""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except ValueError as exc:
            self._log.warning("[hub115-telegram] 状态记录内容损坏，按空处理: %s", type(exc).__name__)
            return {}
