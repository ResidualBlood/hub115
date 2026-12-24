# -*- coding: utf-8 -*-
"""
115 全局频控闸门（P115Gate）、限速器、风控暂停器与账号级进程锁（P115AccountLock）。

硬约束：
  - P115Gate 严格 <= 3.0 次/秒（硬钳制，传更大值也会被压回 3.0；官方限制 5 次/秒）；
  - OpenAPI 与 Cookie 接口共用同一个 P115Gate（同一账号统一限速、统一风控暂停、统一可重入串行锁）；
  - 可选记录每次调用的审计日志（JSONL）与 max_calls 调用预算闸门。
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from .errors import BudgetExceededError, CallAbortedError
from .utils import RISK_PAT, resp_error_text

HARD_MAX_RATE = 3.0


class RateLimiter:
    """全局等间隔限速：任意 1 秒窗口内调用数 <= rate。线程安全（来自 gdrive-115-rapid/gd115.py）。"""

    def __init__(self, rate: float, clock=time.monotonic, sleep=time.sleep):
        self.interval = 1.0 / rate
        self.lock = threading.Lock()
        self.next_at = 0.0
        self.clock, self.sleep = clock, sleep

    def wait(self) -> None:
        with self.lock:
            now = self.clock()
            if self.next_at > now:
                self.sleep(self.next_at - now)
                now = self.next_at
            self.next_at = now + self.interval


class PacedLimiter:
    """兼容 RateLimiter 接口（wait()）的增强限速器，额外支持 start/end 两种间隔模式与可选跨进程共享限速文件。

    - start：两次请求“开始时刻”间隔 >= interval；
    - end  ：上一次请求“结束”后再等 interval（慢接口时更保守）；
    - shared_path：可选跨进程共享时间戳文件，确保多进程共用同一 115 账号时全局仍严格 <= rate。
    """

    def __init__(self, rate: float = 3.0, gap_mode: str = "start", shared_path: str | Path | None = None):
        self.rate = max(0.05, float(rate))
        self.interval = 1.0 / self.rate
        self.gap_mode = "end" if str(gap_mode).lower() == "end" else "start"
        self._lock = threading.Lock()
        self._next_at = 0.0
        self._shared_path: Optional[Path] = Path(shared_path).expanduser() if shared_path else None

    def _reserve_shared_delay(self) -> float:
        """在微秒级文件锁内预占下一个跨进程发送时间槽，绝不在锁内 sleep。"""
        sp = self._shared_path
        if sp is None:
            return 0.0
        try:
            sp.parent.mkdir(parents=True, exist_ok=True)
            with open(sp, "a+b") as fp:
                locked = False
                try:
                    import fcntl  # type: ignore[import-not-found]
                    fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
                    locked = True
                except ImportError:
                    try:
                        import msvcrt  # type: ignore[import-not-found]
                        fp.seek(0)
                        if fp.seek(0, os.SEEK_END) == 0:
                            fp.write(b"0" * 32)
                            fp.flush()
                        fp.seek(0)
                        msvcrt.locking(fp.fileno(), msvcrt.LK_LOCK, 1)
                        locked = True
                    except Exception:
                        pass
                try:
                    fp.seek(0)
                    raw = fp.read(64).decode("ascii", errors="ignore").strip().strip("\x00")
                    prev_next = 0.0
                    try:
                        prev_next = float(raw) if raw else 0.0
                    except ValueError:
                        prev_next = 0.0
                    now_wall = time.time()
                    # 防系统时钟大幅回拨导致异常长等待
                    if prev_next > now_wall + 120.0:
                        prev_next = now_wall
                    slot = now_wall if prev_next <= now_wall else prev_next
                    new_next = slot + self.interval
                    fp.seek(0)
                    fp.truncate()
                    fp.write(f"{new_next:.6f}".encode("ascii"))
                    fp.flush()
                    return max(0.0, slot - now_wall)
                finally:
                    if locked:
                        try:
                            import fcntl as _f  # type: ignore[import-not-found]
                            _f.flock(fp.fileno(), _f.LOCK_UN)
                        except ImportError:
                            try:
                                import msvcrt as _m  # type: ignore[import-not-found]
                                fp.seek(0)
                                _m.locking(fp.fileno(), _m.LK_UNLCK, 1)
                            except Exception:
                                pass
        except OSError:
            return 0.0

    def wait(self) -> None:
        if self._shared_path is not None:
            with self._lock:
                delay = self._reserve_shared_delay()
                now = time.monotonic()
                local_delay = max(0.0, self._next_at - now)
                wait_s = max(delay, local_delay)
                if wait_s > 0.0:
                    time.sleep(wait_s)
                    now = time.monotonic()
                self._next_at = now + self.interval
            return
        with self._lock:
            now = time.monotonic()
            if self._next_at > now:
                time.sleep(self._next_at - now)
                now = time.monotonic()
            # 无论 start 还是 end 模式，wait() 均立即预占至少一个 interval，
            # 确保外部仅调用 wait() 的 P115BatchOps / CookieReloginManager 同样严格受限速保护
            self._next_at = now + self.interval

    def mark_finished(self) -> None:
        if self.gap_mode == "end":
            with self._lock:
                self._next_at = max(self._next_at, time.monotonic() + self.interval)


def risk_pause_path() -> Path:
    """跨进程风控停顿记录：内容为停顿到期的 unix 时间。"""
    return default_lock_dir() / "p115_risk_pause.ts"


def _record_risk_pause(seconds: float) -> None:
    """供其他进程（如面板 /health）查看；到期自然失效，记录失败不影响 115 调用。"""
    try:
        path = risk_pause_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path.with_suffix(".lock"), "a") as lock:
            try:
                import fcntl  # type: ignore[import-not-found]

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            except ImportError:
                pass  # Windows 无 fcntl：并发写最坏使记录提前到期
            until = time.time() + seconds
            try:
                old = float(path.read_text(encoding="ascii"))
                if old <= time.time() + 86400:  # 异常大的旧值直接覆盖
                    until = max(until, old)
            except (OSError, ValueError):
                pass
            tmp = path.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(f"{until:.3f}", encoding="ascii")
            os.replace(tmp, path)
    except OSError:
        pass


class Pause:
    """命中风控后暂停，所有线程在发起 115 调用前等待；仅 record_global=True（主账号）写入跨进程冷却文件。"""

    def __init__(self, *, record_global: bool = True):
        self.until = 0.0
        self.lock = threading.Lock()
        self._record_global = bool(record_global)
        self.hits = 0
        self.reason = ""
        # 返回 True 时不再放行任何请求（批量接口与 Cookie 内部步骤也走 wait）
        self.should_abort: Optional[Callable[[], bool]] = None

    def hit(self, seconds: float) -> None:
        with self.lock:
            self.until = max(self.until, time.monotonic() + float(seconds))
            self.hits += 1
        if self._record_global:
            _record_risk_pause(float(seconds))

    def wait(self) -> None:
        while True:
            if self.should_abort is not None and self.should_abort():
                raise CallAbortedError("已停止请求（暂停/终止或风控），本次 115 请求未发出")
            d = self.until - time.monotonic()
            if d <= 0:
                return
            time.sleep(min(d, 5.0 if self.should_abort is None else 1.0))


class NoopLimiter:
    def wait(self) -> None:
        return None


class NoopPause:
    def wait(self) -> None:
        return None

    def hit(self, _seconds: float) -> None:
        return None


class P115Gate:
    """所有 115 API 调用的唯一频控、暂停、串行锁与审计入口。"""

    def __init__(
        self,
        *,
        rate: float = 3.0,
        interval: float = 0.0,
        gap_mode: str = "start",
        risk_pause_seconds: float = 60.0,
        max_calls: int = 0,
        call_log_path: str = "",
        pause_obj: Any = None,
        shared_rate_key: str = "",
    ):
        eff_rate = (1.0 / float(interval)) if (interval and float(interval) > 0) else float(rate or HARD_MAX_RATE)
        # 硬上限钳制：严格不超过每秒 3.0 次（官方限制 5 次/秒）
        self.rate = min(HARD_MAX_RATE, max(0.05, eff_rate))
        self.interval = 1.0 / self.rate
        self.gap_mode = "end" if str(gap_mode).lower() == "end" else "start"
        self.risk_pause_seconds = max(5.0, float(risk_pause_seconds))
        self.max_calls = max(0, int(max_calls or 0))

        shared_path: Optional[Path] = None
        srk = "".join(c for c in str(shared_rate_key or "").strip() if c.isalnum() or c in ("_", "-"))
        if srk:
            shared_path = default_lock_dir() / f"p115_rate_{srk}.ts"
        self.limiter = PacedLimiter(rate=self.rate, gap_mode=self.gap_mode, shared_path=shared_path)
        self.pause = pause_obj if pause_obj is not None else Pause()

        # 可重入锁：既满足 P115BatchOps serial_lock 的互斥要求，又避免外层包裹 batch_rename/batch_move 时死锁
        self.lock = threading.RLock()
        self._stats_lock = threading.Lock()
        self.call_count = 0
        self.open_call_count = 0
        self.cookie_call_count = 0
        self.by_api: dict[str, int] = {}
        self.call_log_path = (call_log_path or "").strip()
        self._log_fp: Any = None
        if self.call_log_path:
            Path(self.call_log_path).parent.mkdir(parents=True, exist_ok=True)
            self._log_fp = open(self.call_log_path, "a", encoding="utf-8")

    def check_budget(self, need: int = 1) -> None:
        if self.max_calls > 0:
            with self._stats_lock:
                if self.call_count + need > self.max_calls:
                    raise BudgetExceededError(
                        f"已达 115 API 调用预算上限 ({self.call_count}/{self.max_calls})，已在安全边界停止，可续跑。"
                    )

    def record_call(self, channel: str, api_name: str, elapsed_ms: int, ok: bool, detail: str = "") -> None:
        with self._stats_lock:
            self.call_count += 1
            if channel == "open":
                self.open_call_count += 1
            else:
                self.cookie_call_count += 1
            key = f"{channel}:{api_name}"
            self.by_api[key] = self.by_api.get(key, 0) + 1
            if self._log_fp is not None:
                rec = {
                    "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "seq": self.call_count,
                    "ch": channel,
                    "api": api_name,
                    "ms": elapsed_ms,
                    "ok": ok,
                }
                if detail:
                    rec["detail"] = detail[:200]
                try:
                    self._log_fp.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    self._log_fp.flush()
                except OSError:
                    # 审计写盘失败绝不掩盖已成功的 115 API 调用结果
                    pass

    def call(
        self,
        api_name: str,
        fn: Callable[..., Any],
        *args,
        channel: str = "open",
        **kwargs,
    ) -> Any:
        """在串行锁 + 预算校验 + 全局暂停 + 限速器保护下执行单次 115 API 调用。"""
        with self.lock:
            self.check_budget(1)
            self.pause.wait()
            self.limiter.wait()
            t0 = time.monotonic()
            ok = False
            detail = ""
            try:
                resp = fn(*args, **kwargs)
                ok = True
                self._note_risk(resp_error_text(resp))
                return resp
            except Exception as exc:
                detail = f"{type(exc).__name__}: {exc}"
                self._note_risk(detail, limited=bool(getattr(exc, "is_rate_limited", False)))
                raise
            finally:
                self.limiter.mark_finished()
                elapsed_ms = int((time.monotonic() - t0) * 1000)
                self.record_call(channel, api_name, elapsed_ms, ok, detail)

    def _note_risk(self, text: str, *, limited: bool = False) -> None:
        """要停机的调用方：释放串行锁前就记下风控，排队中的线程不会再抢发一次。"""
        if getattr(self.pause, "should_abort", None) is None or not (limited or RISK_PAT.search(text)):
            return
        self.pause.reason = text[:200]
        self.pause.hit(self.risk_pause_seconds)

    def summary_line(self) -> str:
        return (
            f"115 API 总计 {self.call_count} 次 "
            f"(OpenAPI {self.open_call_count} / Cookie {self.cookie_call_count} | "
            f"限速 <= {self.rate:.2f} 次/秒)"
        )

    def close(self) -> None:
        with self._stats_lock:
            if self._log_fp is not None:
                try:
                    self._log_fp.close()
                except Exception:
                    pass
                self._log_fp = None

    def __enter__(self) -> "P115Gate":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
        return False


def _is_pid_alive_windows(pid: int) -> bool:
    """Windows 下检测指定 PID 进程是否仍存活（用于清理意外被 kill 遗留的过期锁文件）。"""
    if pid <= 0:
        return False
    try:
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            err = kernel32.GetLastError()
            # ERROR_ACCESS_DENIED (5) 表示进程存在但无权打开；其他（如 87）表示进程不存在
            return err == 5
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return True


def default_lock_dir() -> Path:
    env_dir = os.environ.get("P115_LOCK_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".p115_api"


class P115AccountLock:
    """账号级进程锁（默认 ~/.p115_api/p115_<user_id>.lock），防止同机多个 115 脚本并发导致频控翻倍。

    所有基于 api115 的脚本共用同一锁目录（可用环境变量 P115_LOCK_DIR 或 lock_dir 参数覆盖），
    同一 115 账号同一时刻只允许一个写操作进程。
    """

    def __init__(self, user_id: str, enabled: bool = True, lock_dir: str | Path | None = None):
        uid = str(user_id or "default").strip() or "default"
        safe_uid = "".join(c for c in uid if c.isalnum() or c in ("_", "-")) or "default"
        base = Path(lock_dir).expanduser() if lock_dir else default_lock_dir()
        self.lock_path = base / f"p115_{safe_uid}.lock"
        self.enabled = bool(enabled)
        self._fd: Optional[int] = None
        self._fp: Any = None

    def __enter__(self) -> "P115AccountLock":
        if not self.enabled:
            return self
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"pid": os.getpid(), "started_at": datetime.now().isoformat(timespec="seconds")},
            ensure_ascii=False,
        )
        try:
            import fcntl  # type: ignore[import-not-found]
        except ImportError:
            fcntl = None  # type: ignore[assignment]

        if fcntl is not None:
            fp = open(self.lock_path, "a+", encoding="utf-8")
            try:
                fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                fp.close()
                raise RuntimeError(
                    f"115 账号进程锁已被另一实例占用 ({self.lock_path})，为防止 QPS 翻倍已拒绝并发启动。"
                ) from exc
            fp.seek(0)
            fp.truncate()
            fp.write(payload)
            fp.flush()
            self._fp = fp
        else:
            # Windows 内核级字节锁（msvcrt.locking）：无竞态、进程意外退出后由内核自动释放
            try:
                import msvcrt  # type: ignore[import-not-found]
            except ImportError as exc:
                raise RuntimeError(f"当前平台既不支持 fcntl 也不支持 msvcrt，无法加账号锁 ({self.lock_path})") from exc
            fp = open(self.lock_path, "a+b")
            try:
                fp.seek(0, os.SEEK_END)
                if fp.tell() == 0:
                    fp.write(b" ")
                    fp.flush()
                fp.seek(0)
                msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                fp.close()
                raise RuntimeError(
                    f"115 账号进程锁已被另一实例占用 ({self.lock_path})，为防止 QPS 翻倍已拒绝并发启动。"
                ) from exc
            try:
                fp.seek(0)
                data = payload.encode("utf-8")
                fp.write(data)
                fp.truncate(max(1, len(data)))
                fp.flush()
            except OSError:
                pass
            self._fp = fp
            self._fd = 1
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._fp is not None:
            try:
                import fcntl  # type: ignore[import-not-found]

                fcntl.flock(self._fp.fileno(), fcntl.LOCK_UN)
            except ImportError:
                try:
                    import msvcrt  # type: ignore[import-not-found]

                    self._fp.seek(0)
                    msvcrt.locking(self._fp.fileno(), msvcrt.LK_UNLCK, 1)
                except Exception:
                    pass
            except Exception:
                pass
            try:
                self._fp.close()
            except Exception:
                pass
            self._fp = None
        self._fd = None
        return False


__all__ = [
    "HARD_MAX_RATE",
    "RateLimiter",
    "PacedLimiter",
    "Pause",
    "NoopLimiter",
    "NoopPause",
    "P115Gate",
    "P115AccountLock",
    "default_lock_dir",
    "BudgetExceededError",
]
