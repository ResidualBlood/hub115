# -*- coding: utf-8 -*-
"""
纯标准库轻量主机实时监控（零外部依赖，Linux /proc 精确采集 + Windows 磁盘降级）：
  - CPU 使用率（%）；
  - 内存占用（MB 与总量）；
  - 实时下行 / 上行网速（MB/s）；
  - 磁盘已用 / 总容量（GB）；
  - 按小时记录内存趋势点供控制台活跃时间线叠加展示。
"""

from __future__ import annotations

import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any


def _read_linux_cpu() -> tuple[int, int] | None:
    try:
        with open("/proc/stat", "r", encoding="ascii") as fp:
            line = fp.readline()
        if not line.startswith("cpu "):
            return None
        parts = [int(x) for x in line.split()[1:9]]
        idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
        total = sum(parts)
        return idle, total
    except OSError:
        return None


def _read_linux_mem() -> tuple[float, float]:
    """返回 (used_mb, total_mb)。"""
    try:
        info: dict[str, int] = {}
        with open("/proc/meminfo", "r", encoding="ascii") as fp:
            for ln in fp:
                k, _, rest = ln.partition(":")
                if k in ("MemTotal", "MemAvailable", "MemFree", "Buffers", "Cached"):
                    info[k] = int(rest.strip().split()[0])
        total_kb = info.get("MemTotal", 0)
        avail_kb = info.get("MemAvailable")
        if avail_kb is None:
            avail_kb = info.get("MemFree", 0) + info.get("Buffers", 0) + info.get("Cached", 0)
        used_kb = max(0, total_kb - avail_kb)
        return round(used_kb / 1024.0, 1), round(total_kb / 1024.0, 1)
    except OSError:
        return 0.0, 0.0


def _read_proc_rss_mb() -> float:
    try:
        with open("/proc/self/status", "r", encoding="ascii") as fp:
            for ln in fp:
                if ln.startswith("VmRSS:"):
                    kb = int(ln.split()[1])
                    return round(kb / 1024.0, 1)
    except OSError:
        pass
    return 0.0


def _read_linux_net() -> tuple[int, int] | None:
    try:
        rx = 0
        tx = 0
        with open("/proc/net/dev", "r", encoding="ascii") as fp:
            for ln in fp:
                if ":" not in ln:
                    continue
                iface, data = ln.split(":", 1)
                iface = iface.strip()
                if not iface or iface == "lo":
                    continue
                cols = data.split()
                if len(cols) >= 9:
                    rx += int(cols[0])
                    tx += int(cols[8])
        return rx, tx
    except OSError:
        return None


class SysMonitor:
    """线程安全主机实时指标采样器（最低 2 秒刷新间隔，几乎零开销）。"""

    def __init__(self, disk_path: Path):
        self._disk_path = disk_path
        self._lock = threading.Lock()
        self._last_ts = 0.0
        self._prev_cpu = _read_linux_cpu()
        self._prev_net = _read_linux_net()
        self._prev_sample_ts = time.monotonic()
        self._cached: dict[str, Any] = {
            "cpu_pct": 0.0,
            "mem_used_mb": 0.0,
            "mem_total_mb": 0.0,
            "mem_pct": 0.0,
            "proc_mb": 0.0,
            "rx_mb_s": 0.0,
            "tx_mb_s": 0.0,
            "disk_used_gb": 0.0,
            "disk_total_gb": 0.0,
            "disk_pct": 0.0,
        }
        # hour_epoch -> mem_used_mb（供时间线蓝虚线展示）
        self._mem_hours: dict[int, float] = {}
        self.sample(force=True)

    def sample(self, *, force: bool = False) -> dict[str, Any]:
        now_m = time.monotonic()
        with self._lock:
            if not force and (now_m - self._last_ts) < 2.0:
                return dict(self._cached)
            dt = max(0.2, now_m - self._prev_sample_ts)

            cpu_pct = self._cached["cpu_pct"]
            cur_cpu = _read_linux_cpu()
            if cur_cpu is not None and self._prev_cpu is not None:
                d_idle = cur_cpu[0] - self._prev_cpu[0]
                d_tot = cur_cpu[1] - self._prev_cpu[1]
                if d_tot > 0:
                    cpu_pct = round(max(0.0, min(100.0, (1.0 - d_idle / d_tot) * 100.0)), 1)
            if cur_cpu is not None:
                self._prev_cpu = cur_cpu

            rx_mb_s = 0.0
            tx_mb_s = 0.0
            cur_net = _read_linux_net()
            if cur_net is not None and self._prev_net is not None and (now_m - self._prev_sample_ts) >= 0.2:
                rx_mb_s = round(max(0.0, (cur_net[0] - self._prev_net[0]) / dt / (1024 * 1024)), 2)
                tx_mb_s = round(max(0.0, (cur_net[1] - self._prev_net[1]) / dt / (1024 * 1024)), 2)
            if cur_net is not None:
                self._prev_net = cur_net

            mem_used, mem_total = _read_linux_mem()
            mem_pct = round((mem_used / mem_total) * 100.0, 1) if mem_total > 0 else 0.0
            proc_mb = _read_proc_rss_mb()

            disk_used_gb = 0.0
            disk_total_gb = 0.0
            disk_pct = 0.0
            try:
                target = self._disk_path if self._disk_path.exists() else Path(os.path.abspath(os.sep))
                du = shutil.disk_usage(target)
                disk_used_gb = round(du.used / (1024**3), 1)
                disk_total_gb = round(du.total / (1024**3), 1)
                disk_pct = round((du.used / du.total) * 100.0, 1) if du.total > 0 else 0.0
            except OSError:
                pass

            self._prev_sample_ts = now_m
            self._last_ts = now_m
            self._cached = {
                "cpu_pct": cpu_pct,
                "mem_used_mb": mem_used,
                "mem_total_mb": mem_total,
                "mem_pct": mem_pct,
                "proc_mb": proc_mb,
                "rx_mb_s": rx_mb_s,
                "tx_mb_s": tx_mb_s,
                "disk_used_gb": disk_used_gb,
                "disk_total_gb": disk_total_gb,
                "disk_pct": disk_pct,
            }
            hour = int(time.time() // 3600) * 3600
            self._mem_hours[hour] = mem_used if mem_used > 0 else proc_mb
            if len(self._mem_hours) > 744:
                cutoff = hour - 744 * 3600
                self._mem_hours = {h: v for h, v in self._mem_hours.items() if h >= cutoff}
            return dict(self._cached)

    def mem_for_hour(self, hour_epoch: int) -> float:
        with self._lock:
            return float(self._mem_hours.get(hour_epoch, self._cached.get("mem_used_mb") or 0.0))


__all__ = ["SysMonitor"]
