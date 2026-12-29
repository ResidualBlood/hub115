# -*- coding: utf-8 -*-
"""管理面板内置定时调度器（每 10 秒检查一次，分钟级触发，同一分钟只触发一次；已有任务运行时自动跳过）。"""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import datetime
from typing import Any, Optional

from ..core.config import HubConfig, ScheduleCfg
from ..core.cronexpr import CronError, parse_cron
from .tasks import TaskBusyError, TaskManager, TaskSpec


def resolve_schedule_mappings(cfg: HubConfig, sched: ScheduleCfg) -> list[str]:
    """mappings 与 groups 均为空表示全部启用映射（返回空列表交给 CLI 默认选择）；否则返回并集。"""
    if not sched.mappings and not sched.groups:
        return []
    names: list[str] = []
    for m in cfg.mappings:
        if m.name in sched.mappings or (m.enabled and m.effective_group in sched.groups):
            names.append(m.name)
    return names


def schedule_next_runs(cfg: HubConfig, now: Optional[datetime] = None) -> list[dict[str, Any]]:
    ref = now or datetime.now()
    out: list[dict[str, Any]] = []
    for s in cfg.web.schedules:
        nxt = None
        try:
            n = parse_cron(s.cron).next_after(ref)
            nxt = n.strftime("%Y-%m-%d %H:%M") if n else None
        except CronError:
            nxt = None
        out.append(
            {
                "name": s.name,
                "cron": s.cron,
                "enabled": s.enabled,
                "mappings": list(s.mappings),
                "groups": list(s.groups),
                "subs": s.subs,
                "emby": s.emby,
                "next_run": nxt if s.enabled else None,
            }
        )
    return out


class Scheduler:
    def __init__(
        self,
        cfg_getter: Callable[[], HubConfig],
        tasks: TaskManager,
        *,
        logger: Optional[Callable[[str], None]] = None,
    ):
        self._cfg_getter = cfg_getter
        self._tasks = tasks
        self._logger = logger
        self._stop = threading.Event()
        self._fired: dict[str, str] = {}
        self._thread = threading.Thread(target=self._loop, name="hub115-scheduler", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _log(self, msg: str) -> None:
        if self._logger:
            self._logger(msg)

    def _loop(self) -> None:
        while not self._stop.wait(10.0):
            try:
                self._tick(datetime.now())
            except Exception as exc:  # pragma: no cover - 防御
                self._log(f"[hub115-web] 定时调度异常: {type(exc).__name__}: {exc}")

    def _tick(self, now: datetime) -> None:
        from ..core.locks import is_maintenance

        if is_maintenance():
            return
        cfg = self._cfg_getter()
        minute_key = now.strftime("%Y%m%d%H%M")
        for s in cfg.web.schedules:
            if not s.enabled:
                continue
            try:
                expr = parse_cron(s.cron)
            except CronError:
                continue
            if not expr.matches(now) or self._fired.get(s.name) == minute_key:
                continue
            self._fired[s.name] = minute_key
            names = resolve_schedule_mappings(cfg, s)
            if (s.mappings or s.groups) and not names:
                self._log(f"[hub115-web] 定时计划 '{s.name}' 未匹配到任何启用映射，跳过")
                continue
            spec = TaskSpec(
                label=f"定时: {s.name}",
                trigger=f"cron:{s.name}",
                mappings=names,
                apply=True,
                subs=s.subs,
                emby=s.emby,
                force_refresh=True,
            )
            try:
                self._tasks.start(spec)
                self._log(f"[hub115-web] 定时计划 '{s.name}' ({s.cron}) 已触发")
            except TaskBusyError as exc:
                msg = f"[面板] 定时计划 '{s.name}' 触发时已有任务运行，本次跳过: {exc}"
                self._tasks.push_line(msg)
                self._log(msg)
            except Exception as exc:
                self._log(f"[hub115-web] 定时计划 '{s.name}' 启动失败: {exc}")


__all__ = ["Scheduler", "resolve_schedule_mappings", "schedule_next_runs"]
