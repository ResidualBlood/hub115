# -*- coding: utf-8 -*-
"""
GD -> 115 流式传输实时双向遥测（telemetry.py）：
  - 在上传子进程内用 4 秒滑动时间窗分别统计每个活跃文件的 Google Drive 实时下载速度（dl_bps）
    与 115 阿里云 OSS 实时上传速度（up_bps），并实时累加已下载字节与已发字节（含分片内飞行字节）；
  - 独立后台线程每 0.75s 原子写盘（tmp + os.replace）到 <data_dir>/transfer_live.json，
    完全不碰 SQLite 写锁，进程结束时清空快照；
  - Web 进程通过 read_transfer_live() 无锁读取；超过 15 秒未更新自动视作过期，杜绝僵尸速率。
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Optional

_WINDOW_SEC = 4.0
_FLUSH_INTERVAL_SEC = 0.75
_DEFAULT_MAX_AGE_SEC = 15.0


class _RateWindow:
    """轻量线程不安全滑动时间窗速率统计器（由外层 Telemetry 锁保护）。"""

    __slots__ = ("_samples", "_total")

    def __init__(self) -> None:
        self._samples: deque[tuple[float, int]] = deque()
        self._total = 0

    def add(self, nbytes: int, now: float) -> None:
        if nbytes <= 0:
            return
        if self._samples and (now - self._samples[-1][0]) < 0.1:
            t_last, v_last = self._samples[-1]
            self._samples[-1] = (t_last, v_last + nbytes)
        else:
            self._samples.append((now, nbytes))
        self._total += nbytes
        self._prune(now)

    def _prune(self, now: float) -> None:
        cutoff = now - _WINDOW_SEC
        while self._samples and self._samples[0][0] < cutoff:
            _, old = self._samples.popleft()
            self._total -= old
        if self._total < 0:
            self._total = 0

    def bps(self, now: float) -> int:
        self._prune(now)
        if self._total <= 0 or not self._samples:
            return 0
        span = max(0.8, min(_WINDOW_SEC, now - self._samples[0][0] + 0.15))
        return int(self._total / span)


class _LiveItem:
    __slots__ = (
        "job_id",
        "item_id",
        "name",
        "rel_dir",
        "drive_name",
        "dst_path",
        "src_kind",
        "dst_kind",
        "size",
        "part_size",
        "total_parts",
        "done_parts",
        "phase",
        "lanes",
        "started_at",
        "resume_bytes",
        "dl_bytes",
        "up_committed",
        "in_flight_parts",
        "dl_rate",
        "up_rate",
        "last_dl_mono",
        "last_up_mono",
    )

    def __init__(
        self,
        *,
        job_id: int,
        item_id: int,
        name: str,
        rel_dir: str,
        drive_name: str,
        dst_path: str,
        src_kind: str = "gdrive",
        dst_kind: str = "115",
        size: int,
        part_size: int,
        resume_bytes: int,
        done_parts: int,
        lanes: int,
    ) -> None:
        sz = max(0, int(size))
        ps = max(1, int(part_size or 1))
        self.job_id = int(job_id)
        self.item_id = int(item_id)
        self.name = str(name or "")
        self.rel_dir = str(rel_dir or "")
        self.drive_name = str(drive_name or "")
        self.dst_path = str(dst_path or "")
        self.src_kind = str(src_kind or "gdrive")
        self.dst_kind = str(dst_kind or "115")
        self.size = sz
        self.part_size = ps
        self.total_parts = max(1, (sz + ps - 1) // ps) if sz > 0 else 1
        self.done_parts = max(0, int(done_parts))
        self.phase = "init"
        self.lanes = max(1, int(lanes or 1))
        self.started_at = time.time()
        self.resume_bytes = min(sz, max(0, int(resume_bytes)))
        self.dl_bytes = self.resume_bytes
        self.up_committed = self.resume_bytes
        self.in_flight_parts: dict[int, int] = {}
        self.dl_rate = _RateWindow()
        self.up_rate = _RateWindow()
        self.last_dl_mono = 0.0
        self.last_up_mono = 0.0


def live_file_path(db_path: Path) -> Path:
    return Path(db_path).parent / "transfer_live.json"


class TransferTelemetry:
    """单子进程内实时传输状态收集器，后台周期性原子落盘供 Web 实时面板消费。"""

    def __init__(self, db_path: Path, *, job_id: int) -> None:
        self._path = live_file_path(db_path)
        self._job_id = int(job_id)
        self._pid = os.getpid()
        self._lock = threading.Lock()
        self._items: dict[int, _LiveItem] = {}
        self._stop = threading.Event()
        self._buf_stats_fn: Optional[Any] = None
        self._thread = threading.Thread(
            target=self._flush_loop,
            name=f"hub115-telem-{self._job_id}",
            daemon=True,
        )
        self._thread.start()

    def set_buffer_stats_fn(self, fn: Any) -> None:
        with self._lock:
            self._buf_stats_fn = fn

    def start_item(
        self,
        *,
        item_id: int,
        name: str,
        rel_dir: str = "",
        drive_name: str = "",
        dst_path: str = "",
        src_kind: str = "gdrive",
        dst_kind: str = "115",
        size: int,
        part_size: int,
        resume_bytes: int = 0,
        done_parts: int = 0,
        lanes: int = 1,
    ) -> None:
        with self._lock:
            self._items[int(item_id)] = _LiveItem(
                job_id=self._job_id,
                item_id=int(item_id),
                name=name,
                rel_dir=rel_dir,
                drive_name=drive_name,
                dst_path=dst_path,
                src_kind=src_kind,
                dst_kind=dst_kind,
                size=size,
                part_size=part_size,
                resume_bytes=resume_bytes,
                done_parts=done_parts,
                lanes=lanes,
            )

    def set_phase(self, item_id: int, phase: str) -> None:
        with self._lock:
            it = self._items.get(int(item_id))
            if it is not None:
                it.phase = str(phase or "transferring")

    def set_lanes(self, item_id: int, lanes: int) -> None:
        with self._lock:
            it = self._items.get(int(item_id))
            if it is not None:
                it.lanes = max(1, int(lanes or 1))

    def set_resume_progress(self, item_id: int, *, part_size: int, resume_bytes: int, done_parts: int) -> None:
        with self._lock:
            it = self._items.get(int(item_id))
            if it is None:
                return
            ps = max(1, int(part_size or it.part_size or 1))
            it.part_size = ps
            it.total_parts = max(1, (it.size + ps - 1) // ps) if it.size > 0 else 1
            it.done_parts = max(0, int(done_parts))
            it.resume_bytes = min(it.size, max(0, int(resume_bytes)))
            it.up_committed = it.resume_bytes
            it.dl_bytes = max(it.dl_bytes, it.up_committed)

    def on_dl_bytes(self, item_id: int, nbytes: int, *, advance_pos: bool = True) -> None:
        if nbytes <= 0:
            return
        now = time.monotonic()
        with self._lock:
            it = self._items.get(int(item_id))
            if it is None:
                return
            it.dl_rate.add(int(nbytes), now)
            it.last_dl_mono = now
            if advance_pos:
                it.dl_bytes = min(it.size, it.dl_bytes + int(nbytes))

    def on_part_attempt_start(self, item_id: int, part_no: int) -> None:
        with self._lock:
            it = self._items.get(int(item_id))
            if it is not None:
                it.in_flight_parts[int(part_no)] = 0

    def on_up_bytes(self, item_id: int, part_no: int, nbytes: int) -> None:
        if nbytes <= 0:
            return
        now = time.monotonic()
        with self._lock:
            it = self._items.get(int(item_id))
            if it is None:
                return
            pno = int(part_no)
            it.in_flight_parts[pno] = it.in_flight_parts.get(pno, 0) + int(nbytes)
            it.up_rate.add(int(nbytes), now)
            it.last_up_mono = now

    def on_part_committed(self, item_id: int, part_no: int, length: int) -> None:
        with self._lock:
            it = self._items.get(int(item_id))
            if it is None:
                return
            it.in_flight_parts.pop(int(part_no), None)
            it.done_parts += 1
            it.up_committed = min(it.size, it.up_committed + max(0, int(length)))

    def finish_item(self, item_id: int) -> None:
        with self._lock:
            self._items.pop(int(item_id), None)

    def build_snapshot(self) -> dict[str, Any]:
        now_m = time.monotonic()
        now_w = time.time()
        items_out: dict[str, dict[str, Any]] = {}
        tot_dl = 0
        tot_up = 0
        dl_cnt = 0
        up_cnt = 0
        tot_lanes = 0
        buf_fn = None

        with self._lock:
            buf_fn = self._buf_stats_fn
            snap_items = list(self._items.values())
            for it in snap_items:
                sz = max(1, it.size)
                dl_bps = it.dl_rate.bps(now_m)
                up_bps = it.up_rate.bps(now_m)
                in_flight_sum = sum(it.in_flight_parts.values())
                up_live = min(it.size, it.up_committed + in_flight_sum)
                dl_live = min(it.size, max(it.dl_bytes, up_live))
                dl_active = dl_bps > 0 or (it.last_dl_mono > 0 and (now_m - it.last_dl_mono) <= 4.0 and dl_live < it.size)
                dl_buffered = (dl_bps == 0 and it.phase == "transferring" and dl_live > up_live)
                up_active = up_bps > 0 or it.phase in ("transferring", "completing")
                tot_dl += dl_bps
                tot_up += up_bps
                if dl_active or dl_buffered:
                    dl_cnt += 1
                if up_active:
                    up_cnt += 1
                    tot_lanes += it.lanes

                rem = max(0, it.size - up_live)
                eta = int(rem / up_bps) if up_bps >= 4096 else 0
                if eta == 0 and rem > 0 and it.phase == "transferring":
                    delta_up = max(0, up_live - it.resume_bytes)
                    if delta_up > 0:
                        el = max(1.0, now_w - it.started_at)
                        avg_bps = delta_up / el
                        if avg_bps >= 4096:
                            eta = int(rem / avg_bps)

                items_out[str(it.item_id)] = {
                    "job_id": it.job_id,
                    "item_id": it.item_id,
                    "name": it.name,
                    "rel_dir": it.rel_dir,
                    "drive_name": it.drive_name,
                    "dst_path": it.dst_path,
                    "src_kind": it.src_kind,
                    "dst_kind": it.dst_kind,
                    "size": it.size,
                    "part_size": it.part_size,
                    "total_parts": it.total_parts,
                    "done_parts": min(it.total_parts, it.done_parts),
                    "phase": it.phase,
                    "lanes": it.lanes,
                    "dl_bytes": dl_live,
                    "dl_bps": dl_bps,
                    "dl_pct": round((dl_live / sz) * 100.0, 1) if it.size > 0 else 100.0,
                    "dl_active": dl_active,
                    "dl_buffered": dl_buffered,
                    "up_bytes": up_live,
                    "up_committed_bytes": it.up_committed,
                    "up_bps": up_bps,
                    "up_pct": round((up_live / sz) * 100.0, 1) if it.size > 0 else 100.0,
                    "up_active": up_active,
                    "eta_sec": eta,
                    "started_at": int(it.started_at),
                }

        buf_used = 0
        buf_max = 0
        if callable(buf_fn):
            try:
                buf_used, buf_max = buf_fn()
            except Exception:
                pass

        return {
            "pid": self._pid,
            "job_id": self._job_id,
            "updated_at": round(now_w, 2),
            "summary": {
                "total_dl_bps": tot_dl,
                "total_up_bps": tot_up,
                "active_dl_count": dl_cnt,
                "active_up_count": up_cnt,
                "active_lanes": tot_lanes,
                "buffer_used_slots": int(buf_used),
                "buffer_max_slots": int(buf_max),
                "updated_at": round(now_w, 2),
            },
            "items": items_out,
        }

    def _write_atomic(self, payload: dict[str, Any]) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_name(f"{self._path.name}.{self._pid}.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, self._path)
        except Exception:
            pass

    def _flush_loop(self) -> None:
        while not self._stop.wait(_FLUSH_INTERVAL_SEC):
            self._write_atomic(self.build_snapshot())

    def close(self) -> None:
        self._stop.set()
        try:
            self._thread.join(timeout=1.5)
        except Exception:
            pass
        with self._lock:
            self._items.clear()
        self._write_atomic(self.build_snapshot())


def read_transfer_live(db_path: Path, *, max_age_sec: float = _DEFAULT_MAX_AGE_SEC) -> dict[str, Any]:
    """Web 进程无锁读取实时传输遥测；缺失或过期自动返回空结构。"""
    empty = {
        "updated_at": 0.0,
        "summary": {
            "total_dl_bps": 0,
            "total_up_bps": 0,
            "active_dl_count": 0,
            "active_up_count": 0,
            "active_lanes": 0,
            "buffer_used_slots": 0,
            "buffer_max_slots": 0,
            "updated_at": 0.0,
        },
        "items": {},
    }
    p = live_file_path(db_path)
    if not p.is_file():
        return empty
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return empty
        ts = float(raw.get("updated_at") or 0.0)
        if ts <= 0 or (time.time() - ts) > max_age_sec:
            return empty
        if not isinstance(raw.get("summary"), dict) or not isinstance(raw.get("items"), dict):
            return empty
        return raw
    except Exception:
        return empty


__all__ = ["TransferTelemetry", "read_transfer_live", "live_file_path"]
