# -*- coding: utf-8 -*-
"""
元数据与外挂字幕下载统一进度汇报器（progress.py）：
  - 严格单调进度口径：清晰区分共缺（need）、单次上限（limit）与本次计划（planned = done + min(剩余额度, 剩余候选)）；
    自然完成必达 100%，预算耗尽 / 致命错误 / 中断时冻结在真实进度；
  - 日志防刷屏节流（满 20s 或跨 10% 且距上次 >=5s）+ 避开异常日志关键词（使用「未成功」而非「失败」）；
  - 独立 1s 心跳线程从 api.gate.pause.until 感知 115 风控暂停并实时刷新倒计时；
  - 仅在 HUB115_PROGRESS=1（由 Web TaskManager 注入）时输出单行 stdout 结构化标记 @@HUB115_PROGRESS@@，
    零临时文件、零 SQLite Schema 变更。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Optional

PROGRESS_MARKER = "@@HUB115_PROGRESS@@ "
PROGRESS_ENV = "HUB115_PROGRESS"

_MAX_FILE_CHARS = 160
_MAX_MAPS_IN_PAYLOAD = 20
_MAX_LINE_BYTES = 4096
_RATE_WINDOW_SEC = 30.0
_LOG_INTERVAL_SEC = 20.0
_LOG_PCT_STEP = 10
_LOG_PCT_MIN_GAP_SEC = 5.0
_EMIT_MIN_GAP_SEC = 1.0
_ETA_MIN_SAMPLES = 5
_ETA_MIN_ELAPSED_SEC = 5.0


def progress_enabled() -> bool:
    return os.environ.get(PROGRESS_ENV, "").strip() == "1"


def _clean_single_line(raw: str, max_chars: int = _MAX_FILE_CHARS) -> str:
    s = str(raw or "").replace("\r", " ").replace("\n", " ").strip()
    if len(s) <= max_chars:
        return s
    return "…" + s[-(max_chars - 1) :]


def _fmt_bytes(n: int | float) -> str:
    v = max(0.0, float(n or 0))
    if v < 1024:
        return f"{int(v)} B"
    for unit in ("KB", "MB", "GB", "TB"):
        v /= 1024.0
        if v < 1024.0 or unit == "TB":
            return f"{v:.1f} {unit}" if v < 100 else f"{v:.0f} {unit}"
    return f"{v:.1f} TB"


def _fmt_dur(sec: float | int) -> str:
    total = max(0, int(round(float(sec or 0))))
    if total < 60:
        return f"{total}s"
    m, s = divmod(total, 60)
    if m < 60:
        return f"{m}m{s}s"
    h, m = divmod(m, 60)
    return f"{h}h{m}m"


def encode_progress_line(payload: Mapping[str, Any]) -> str:
    """将进度字典编码为保证单行且 <4096 字节的 @@HUB115_PROGRESS@@ 标记行（含换行符）。"""
    clean = dict(payload)
    clean["file"] = _clean_single_line(str(clean.get("file") or ""), _MAX_FILE_CHARS)
    clean["mapping"] = _clean_single_line(str(clean.get("mapping") or ""), 80)
    maps_raw = clean.get("maps")
    if isinstance(maps_raw, list):
        clean["maps"] = [
            {
                "name": _clean_single_line(str(m.get("name") or ""), 64),
                "done": int(m.get("done") or 0),
                "need": int(m.get("need") or 0),
                "ok": int(m.get("ok") or 0),
                "failed": int(m.get("failed") or 0),
            }
            for m in maps_raw[:_MAX_MAPS_IN_PAYLOAD]
            if isinstance(m, Mapping)
        ]
    line = PROGRESS_MARKER + json.dumps(clean, ensure_ascii=True, separators=(",", ":")) + "\n"
    if len(line.encode("utf-8")) <= _MAX_LINE_BYTES:
        return line
    # 极端超长兜底：先缩减 maps 数量，再缩短 file，保证单次 os.write 不超 PIPE_BUF (4096)
    if isinstance(clean.get("maps"), list):
        while clean["maps"] and len(line.encode("utf-8")) > _MAX_LINE_BYTES:
            clean["maps"].pop()
            line = PROGRESS_MARKER + json.dumps(clean, ensure_ascii=True, separators=(",", ":")) + "\n"
    if len(line.encode("utf-8")) > _MAX_LINE_BYTES:
        clean["file"] = _clean_single_line(clean.get("file", ""), 48)
        line = PROGRESS_MARKER + json.dumps(clean, ensure_ascii=True, separators=(",", ":")) + "\n"
    return line


def parse_progress_line(line: str) -> Optional[dict[str, Any]]:
    """解析 stdout 标记行；不是合法标记行返回 None。"""
    if not isinstance(line, str) or not line.startswith(PROGRESS_MARKER):
        return None
    body = line[len(PROGRESS_MARKER) :].strip()
    if not body:
        return None
    try:
        obj = json.loads(body)
    except (ValueError, TypeError):
        return None
    return obj if isinstance(obj, dict) else None


def emit_stdout_progress(payload: Mapping[str, Any]) -> None:
    """仅当 HUB115_PROGRESS=1 时以单次原子写输出至 stdout，静默吞掉写管道异常。"""
    if not progress_enabled():
        return
    try:
        line = encode_progress_line(payload)
        raw = line.encode("utf-8")
        try:
            fd = sys.stdout.fileno()
        except Exception:
            fd = -1
        if fd >= 0:
            os.write(fd, raw)
        else:
            sys.stdout.write(line)
            sys.stdout.flush()
    except Exception:
        pass


def make_pause_left_fn(api: Any) -> Callable[[], float]:
    """安全读取 api.gate.pause.until 剩余暂停秒数（兼容无 gate 属性的测试桩）。"""

    def _pause_left() -> float:
        try:
            gate = getattr(api, "gate", None)
            pause = getattr(gate, "pause", None)
            until = float(getattr(pause, "until", 0.0) or 0.0)
            if until <= 0.0:
                return 0.0
            return max(0.0, until - time.monotonic())
        except Exception:
            return 0.0

    return _pause_left


@dataclass
class _MapStat:
    name: str
    need: int
    remaining_cand: int
    done: int = 0
    ok: int = 0
    failed: int = 0
    kept: int = 0
    skipped: int = 0
    deferred: int = 0
    dropped: bool = False


class StageProgress:
    """元数据 / 字幕下载阶段统一进度追踪、日志节流与结构化 SSE 标记发射器。"""

    def __init__(
        self,
        phase: str,
        per_map: Sequence[tuple[str, int]],
        *,
        limit: Optional[int] = None,
        logger: Optional[Callable[[str], None]] = None,
        emit: Optional[Callable[[dict[str, Any]], None]] = None,
        pause_left: Optional[Callable[[], float]] = None,
        clock: Callable[[], float] = time.monotonic,
        threaded: bool = True,
        log: bool = True,
    ):
        self._phase = str(phase or "metadata")
        self._prefix = "[hub115-meta]" if self._phase == "metadata" else "[hub115-sub]"
        self._maps: list[_MapStat] = [
            _MapStat(name=str(nm), need=max(0, int(cnt)), remaining_cand=max(0, int(cnt)))
            for nm, cnt in per_map
        ]
        self._need = sum(m.need for m in self._maps)
        self._limit: Optional[int] = int(limit) if (limit is not None and int(limit) > 0) else None
        self._logger = logger
        self._emit_fn = emit if emit is not None else emit_stdout_progress
        self._pause_left_fn = pause_left
        self._clock = clock
        self._threaded = bool(threaded)
        self._log_enabled = bool(log)

        self._lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._hb_thread: Optional[threading.Thread] = None

        now = self._clock()
        self._started_at = now
        self._window_start = now
        self._last_log_at = now
        self._last_log_pct = -1
        self._last_log_done = 0
        self._last_emit_at = 0.0
        self._last_emit_sig: tuple[Any, ...] = ()

        self._done = 0
        self._ok = 0
        self._failed = 0
        self._kept = 0
        self._skipped = 0
        self._skipped_exists = 0
        self._deferred = 0
        self._bytes = 0
        self._cur_map = self._maps[0].name if self._maps else ""
        self._cur_file = ""

        self._samples: deque[tuple[float, int]] = deque()
        self._paused = False
        self._pause_logged = False
        self._last_pause_left = 0

        self._frozen = False
        self._frozen_state = ""
        self._frozen_detail = ""
        self._frozen_planned = 0
        self._initial_planned = self._compute_planned_locked()

    def _remaining_cand_locked(self) -> int:
        return sum(m.remaining_cand for m in self._maps)

    def _compute_planned_locked(self) -> int:
        if self._frozen:
            return max(self._done, self._frozen_planned)
        rem_cand = self._remaining_cand_locked()
        if self._limit is None:
            return self._done + rem_cand
        rem_quota = max(0, self._limit - self._done)
        return self._done + min(rem_quota, rem_cand)

    def _safe_log(self, msg: str) -> None:
        if not self._log_enabled or self._logger is None or not msg:
            return
        try:
            self._logger(msg)
        except Exception:
            pass

    def _safe_emit(self, payload: dict[str, Any]) -> None:
        if self._emit_fn is None:
            return
        try:
            self._emit_fn(payload)
        except Exception:
            pass

    def _read_pause_left(self) -> float:
        if self._pause_left_fn is None:
            return 0.0
        try:
            return max(0.0, float(self._pause_left_fn() or 0.0))
        except Exception:
            return 0.0

    def _rates_locked(self, now: float, planned: int, *, paused: bool) -> tuple[float, int, Optional[int]]:
        if paused:
            return 0.0, 0, None
        cutoff = now - _RATE_WINDOW_SEC
        while self._samples and self._samples[0][0] < cutoff:
            self._samples.popleft()
        n = len(self._samples)
        if n == 0:
            return 0.0, 0, None
        win_start = max(self._window_start, cutoff)
        dt = max(0.5, now - win_start)
        raw_fps = n / dt
        fps = round(raw_fps, 1)
        bps = int(sum(b for _, b in self._samples) / dt)
        eta: Optional[int] = None
        if n >= _ETA_MIN_SAMPLES and (now - self._window_start) >= _ETA_MIN_ELAPSED_SEC and raw_fps > 0.0 and planned > self._done:
            eta = max(1, int(round((planned - self._done) / raw_fps)))
        return fps, bps, eta

    def _snapshot_locked(self, now: float, *, state: str, pause_sec: int = 0) -> dict[str, Any]:
        planned = self._compute_planned_locked()
        paused = state == "paused"
        fps, bps, eta = self._rates_locked(now, planned, paused=paused)
        if state in ("done", "limit"):
            eta = 0
        elif state in ("budget", "failed", "stopped"):
            eta = None
        non_empty_maps = [m for m in self._maps if m.need > 0]
        dropped_maps = sum(1 for m in self._maps if m.dropped)
        return {
            "v": 1,
            "phase": self._phase,
            "state": state,
            "done": self._done,
            "planned": planned,
            "need": self._need,
            "limit": self._limit or 0,
            "ok": self._ok,
            "failed": self._failed,
            "kept": self._kept,
            "skipped": self._skipped,
            "dropped_maps": dropped_maps,
            "bytes": self._bytes,
            "fps": fps,
            "bps": bps,
            "eta": eta,
            "pause_left": pause_sec if paused else 0,
            "mapping": self._cur_map,
            "file": self._cur_file,
            "maps_total": len(non_empty_maps),
            "maps": [
                {"name": m.name, "done": m.done, "need": m.need, "ok": m.ok, "failed": m.failed}
                for m in non_empty_maps
            ],
        }

    def snapshot(self, *, state: Optional[str] = None) -> dict[str, Any]:
        now = self._clock()
        pause_f = self._read_pause_left()
        with self._lock:
            eff_state = state or (self._frozen_state if self._frozen else ("paused" if pause_f > 0.5 else "running"))
            return self._snapshot_locked(now, state=eff_state, pause_sec=int(round(pause_f)))

    def __enter__(self) -> "StageProgress":
        try:
            now = self._clock()
            with self._lock:
                self._started_at = now
                self._window_start = now
                self._last_log_at = now
                planned = self._compute_planned_locked()
                self._initial_planned = planned
                init_snap = self._snapshot_locked(now, state="running", pause_sec=0)
                self._last_emit_at = now
                self._last_emit_sig = (init_snap["state"], init_snap["done"], init_snap["planned"], init_snap["pause_left"], init_snap["file"])
            if self._log_enabled and self._logger and self._limit is not None and self._need > planned and planned > 0:
                rest = self._need - planned
                self._safe_log(
                    f"{self._prefix} 本次计划下载 {planned:,} 个 / 共缺 {self._need:,} 个"
                    f"（单次上限 {self._limit:,}，其余 {rest:,} 个留到下次同步）"
                )
            if planned > 0 or self._need > 0:
                self._safe_emit(init_snap)
            if self._threaded:
                self._stop_evt.clear()
                self._hb_thread = threading.Thread(
                    target=self._heartbeat_loop,
                    name=f"hub115-prog-{self._phase}",
                    daemon=True,
                )
                self._hb_thread.start()
        except Exception:
            pass
        return self

    def _heartbeat_loop(self) -> None:
        while not self._stop_evt.wait(1.0):
            try:
                self.tick()
            except Exception:
                pass

    def begin(self, map_idx: int, name: str) -> None:
        try:
            with self._lock:
                if 0 <= map_idx < len(self._maps):
                    self._cur_map = self._maps[map_idx].name
                self._cur_file = _clean_single_line(name, _MAX_FILE_CHARS)
        except Exception:
            pass

    def settle(self, map_idx: int, outcome: str, nbytes: int = 0) -> None:
        try:
            now = self._clock()
            with self._lock:
                if 0 <= map_idx < len(self._maps):
                    m = self._maps[map_idx]
                    m.remaining_cand = max(0, m.remaining_cand - 1)
                    m.done += 1
                    if outcome == "ok":
                        m.ok += 1
                    elif outcome == "failed":
                        m.failed += 1
                    else:
                        m.kept += 1
                    self._cur_map = m.name
                self._done += 1
                if outcome == "ok":
                    self._ok += 1
                elif outcome == "failed":
                    self._failed += 1
                else:
                    self._kept += 1
                nb = max(0, int(nbytes or 0))
                self._bytes += nb
                self._samples.append((now, nb))
            self.tick(now)
        except Exception:
            pass

    def skip(self, map_idx: int, reason: str = "") -> None:
        try:
            with self._lock:
                if 0 <= map_idx < len(self._maps):
                    m = self._maps[map_idx]
                    m.remaining_cand = max(0, m.remaining_cand - 1)
                    m.skipped += 1
                self._skipped += 1
                if reason == "exists":
                    self._skipped_exists += 1
        except Exception:
            pass

    def defer(self, map_idx: int) -> None:
        try:
            with self._lock:
                if 0 <= map_idx < len(self._maps):
                    m = self._maps[map_idx]
                    if m.remaining_cand > 0:
                        m.remaining_cand -= 1
                    m.deferred += 1
                self._deferred += 1
        except Exception:
            pass

    def drop_map(self, map_idx: int) -> None:
        """不支持硬链接等原因导致整映射无法写入时，将其剩余未处理项移出分母。"""
        try:
            with self._lock:
                if 0 <= map_idx < len(self._maps):
                    m = self._maps[map_idx]
                    m.remaining_cand = 0
                    m.dropped = True
        except Exception:
            pass

    def freeze(self, state: str, detail: str = "") -> None:
        try:
            with self._lock:
                if not self._frozen:
                    self._frozen_planned = self._compute_planned_locked()
                    self._frozen = True
                    self._frozen_state = str(state or "budget")
                    self._frozen_detail = str(detail or "")
        except Exception:
            pass

    def tick(self, now: Optional[float] = None) -> None:
        """检查是否需要输出节流日志与结构化进度标记（线程安全，可供单测直接调用）。"""
        try:
            t = self._clock() if now is None else float(now)
            pause_f = self._read_pause_left()
            pause_sec = int(round(pause_f))
            is_paused = pause_f > 0.5

            log_msg = ""
            emit_snap: Optional[dict[str, Any]] = None

            with self._lock:
                if is_paused:
                    if not self._paused:
                        self._paused = True
                        self._pause_logged = False
                    if not self._pause_logged and self._log_enabled and self._logger:
                        planned_p = self._compute_planned_locked()
                        log_msg = (
                            f"{self._prefix} 115 风控暂停，约 {max(1, pause_sec)} 秒后自动继续"
                            f"（进度停在 {self._done}/{planned_p}）"
                        )
                        self._pause_logged = True
                        self._last_log_at = t
                else:
                    if self._paused:
                        # 暂停刚结束：清空滑窗防止暂停时间拉低后续速率
                        self._paused = False
                        self._pause_logged = False
                        self._samples.clear()
                        self._window_start = t

                    if self._log_enabled and self._logger and self._done > 0:
                        planned = self._compute_planned_locked()
                        # L3：小批量（计划 <10 且总耗时 <20s）免打过程进度行，避免实时增量日志变吵
                        small_quiet_now = self._initial_planned < 10 and (t - self._started_at) < _LOG_INTERVAL_SEC
                        if planned > 0 and not small_quiet_now:
                            pct = min(100, int((self._done * 100) // planned))
                            since_log = t - self._last_log_at
                            crossed_10 = (pct // _LOG_PCT_STEP) > (self._last_log_pct // _LOG_PCT_STEP) and since_log >= _LOG_PCT_MIN_GAP_SEC
                            time_due = since_log >= _LOG_INTERVAL_SEC and self._done != self._last_log_done
                            if crossed_10 or time_due:
                                fps, bps, eta = self._rates_locked(t, planned, paused=False)
                                parts = [
                                    f"{self._prefix} 下载进度 {self._done}/{planned} ({pct}%)",
                                    f"成功 {self._ok} 未成功 {self._failed}" + (f" 保留本地 {self._kept}" if self._kept else ""),
                                    f"已下 {_fmt_bytes(self._bytes)}",
                                    f"{fps:.1f} 个/秒 {_fmt_bytes(bps)}/s",
                                ]
                                if eta is not None:
                                    parts.append(f"预计剩余 {_fmt_dur(eta)}")
                                if self._cur_file:
                                    parts.append(f"{self._cur_map}: {self._cur_file}" if self._cur_map else self._cur_file)
                                log_msg = " | ".join(parts)
                                self._last_log_at = t
                                self._last_log_pct = pct
                                self._last_log_done = self._done

                eff_state = self._frozen_state if self._frozen else ("paused" if is_paused else "running")
                snap = self._snapshot_locked(t, state=eff_state, pause_sec=pause_sec)
                sig = (snap["state"], snap["done"], snap["planned"], snap["pause_left"], snap["file"])
                if (t - self._last_emit_at) >= _EMIT_MIN_GAP_SEC and sig != self._last_emit_sig:
                    self._last_emit_at = t
                    self._last_emit_sig = sig
                    emit_snap = snap

            if log_msg:
                self._safe_log(log_msg)
            if emit_snap is not None:
                self._safe_emit(emit_snap)
        except Exception:
            pass

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        try:
            self._stop_evt.set()
            if self._hb_thread is not None and self._hb_thread.is_alive():
                self._hb_thread.join(timeout=2.0)
            now = self._clock()
            with self._lock:
                elapsed = max(0.0, now - self._started_at)
                if exc_type is KeyboardInterrupt:
                    if not self._frozen:
                        self._frozen_planned = self._compute_planned_locked()
                        self._frozen = True
                        self._frozen_state = "stopped"
                    final_state = "stopped"
                elif exc_type is not None:
                    # M1：已提前 freeze（如字幕阶段预算耗尽 freeze("budget") 后再抛 BudgetExceededError）时保留冻结状态
                    if not self._frozen:
                        self._frozen_planned = self._compute_planned_locked()
                        self._frozen = True
                        self._frozen_state = "failed"
                    final_state = self._frozen_state
                elif self._frozen:
                    final_state = self._frozen_state
                elif self._limit is not None and self._done >= self._limit and self._deferred > 0:
                    # L1：仅在真正触发上限导致剩余条目延后（_deferred > 0）时标为 limit
                    final_state = "limit"
                else:
                    final_state = "done"

                final_snap = self._snapshot_locked(now, state=final_state, pause_sec=0)
                planned = final_snap["planned"]
                need = self._need
                done = self._done
                ok = self._ok
                failed = self._failed
                kept = self._kept
                skipped = self._skipped
                skipped_exists = self._skipped_exists
                dropped_maps = sum(1 for m in self._maps if m.dropped)
                nbytes = self._bytes
                init_planned = self._initial_planned
                active_maps = [m for m in self._maps if m.done > 0 or m.skipped > 0]
                multi_map = len(self._maps) > 1 and len(active_maps) > 0

            if planned > 0 or need > 0:
                self._safe_emit(final_snap)

            # 小批量（计划 <10 且耗时 <20s 且正常全成）静默不刷屏
            quiet_small = (
                final_state == "done"
                and init_planned < 10
                and elapsed < _LOG_INTERVAL_SEC
                and failed == 0
                and dropped_maps == 0
            )
            if self._log_enabled and self._logger and not quiet_small and (planned > 0 or need > 0):
                tag_map = {
                    "done": "",
                    "limit": "（已达单次上限）",
                    "budget": "（API 预算用尽）",
                    "stopped": "（已停下）",
                    "failed": "（提前结束）",
                }
                tag = tag_map.get(final_state, "")
                # L2：仅已写入 / 保留本地 / 本地已存在的文件不再算仍缺；目录改名、越界或硬链接停用仍计入仍缺
                still_missing = max(0, need - ok - kept - skipped_exists)
                summary = (
                    f"{self._prefix} 下载结束{tag}: 处理 {done}/{planned} | "
                    f"成功 {ok} 未成功 {failed} 保留本地 {kept} 跳过 {skipped} | "
                    f"{_fmt_bytes(nbytes)} | 耗时 {_fmt_dur(elapsed)}"
                )
                if dropped_maps > 0:
                    summary += f" | {dropped_maps} 个映射因不支持硬链接已跳过"
                if still_missing > 0:
                    summary += f" | 仍缺约 {still_missing:,} 个，下次同步继续"
                self._safe_log(summary)
                if multi_map:
                    per_txt = " | ".join(f"{m.name}: 成功 {m.ok} 未成功 {m.failed}" for m in active_maps)
                    self._safe_log(f"{self._prefix}   {per_txt}")
        except Exception:
            pass
        return False


__all__ = [
    "PROGRESS_ENV",
    "PROGRESS_MARKER",
    "StageProgress",
    "emit_stdout_progress",
    "encode_progress_line",
    "make_pause_left_fn",
    "parse_progress_line",
    "progress_enabled",
]
