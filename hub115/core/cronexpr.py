# -*- coding: utf-8 -*-
"""
极简 5 段 Cron 表达式解析与下次触发计算（100% 纯标准库）。

支持：`*`、`*/n`、`a`、`a-b`、`a-b/n`、`a,b,c`，星期 0-7（0 与 7 均为周日）。
语义与 Vixie cron 一致：日(dom) 与 星期(dow) 同时被限定时为 OR 关系。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

_FIELD_RANGES: tuple[tuple[int, int], ...] = (
    (0, 59),  # minute
    (0, 23),  # hour
    (1, 31),  # day of month
    (1, 12),  # month
    (0, 7),  # day of week
)
_FIELD_NAMES = ("分钟", "小时", "日", "月", "星期")


class CronError(ValueError):
    """Cron 表达式格式非法。"""


@dataclass(frozen=True, slots=True)
class CronExpr:
    expr: str
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]
    dom_star: bool
    dow_star: bool

    def matches(self, dt: datetime) -> bool:
        if dt.minute not in self.minutes or dt.hour not in self.hours or dt.month not in self.months:
            return False
        return self._day_ok(dt)

    def _day_ok(self, dt: datetime) -> bool:
        dow = (dt.weekday() + 1) % 7  # Python 周一=0 -> cron 周日=0
        dom_ok = dt.day in self.days
        dow_ok = dow in self.weekdays
        if self.dom_star and self.dow_star:
            return True
        if self.dom_star:
            return dow_ok
        if self.dow_star:
            return dom_ok
        return dom_ok or dow_ok

    def next_after(self, after: datetime, *, max_days: int = 400) -> Optional[datetime]:
        """返回严格晚于 after 的下一次触发时间（分钟精度，本地朴素时间）。"""
        cur = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
        limit = after + timedelta(days=max_days)
        while cur <= limit:
            if cur.month not in self.months or not self._day_ok(cur):
                cur = (cur + timedelta(days=1)).replace(hour=0, minute=0)
                continue
            if cur.hour not in self.hours:
                cur = (cur + timedelta(hours=1)).replace(minute=0)
                continue
            if cur.minute not in self.minutes:
                cur += timedelta(minutes=1)
                continue
            return cur
        return None


def _parse_field(raw: str, idx: int) -> tuple[frozenset[int], bool]:
    lo, hi = _FIELD_RANGES[idx]
    name = _FIELD_NAMES[idx]
    out: set[int] = set()
    is_star = raw.strip().startswith(("*", "?"))
    for part in raw.split(","):
        part = part.strip()
        if not part:
            raise CronError(f"{name}字段存在空项: {raw!r}")
        step = 1
        if "/" in part:
            base, _, step_s = part.partition("/")
            if not step_s.isdigit() or int(step_s) <= 0:
                raise CronError(f"{name}字段步长非法: {part!r}")
            step = int(step_s)
        else:
            base = part
        if base in ("*", "?"):
            a, b = lo, hi
        elif "-" in base:
            a_s, _, b_s = base.partition("-")
            if not (a_s.isdigit() and b_s.isdigit()):
                raise CronError(f"{name}字段范围非法: {part!r}")
            a, b = int(a_s), int(b_s)
        elif base.isdigit():
            a = int(base)
            b = hi if "/" in part else a
        else:
            raise CronError(f"{name}字段无法识别: {part!r}")
        if a < lo or b > hi or a > b:
            raise CronError(f"{name}字段超出范围 {lo}-{hi}: {part!r}")
        out.update(range(a, b + 1, step))
    if idx == 4 and 7 in out:
        out.discard(7)
        out.add(0)
    return frozenset(out), is_star


def parse_cron(expr: str) -> CronExpr:
    s = " ".join(str(expr or "").split())
    parts = s.split(" ")
    if len(parts) != 5 or not s:
        raise CronError(f"Cron 表达式必须为 5 段（分 时 日 月 周）: {expr!r}")
    fields = [_parse_field(p, i) for i, p in enumerate(parts)]
    return CronExpr(
        expr=s,
        minutes=fields[0][0],
        hours=fields[1][0],
        days=fields[2][0],
        months=fields[3][0],
        weekdays=fields[4][0],
        dom_star=fields[2][1],
        dow_star=fields[4][1],
    )


__all__ = ["CronError", "CronExpr", "parse_cron"]
