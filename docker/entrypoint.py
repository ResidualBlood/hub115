#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
hub115 Docker 容器统一启动入口（100% 纯 Python 标准库多进程看护，零第三方进程管理工具）。

职责：
  1. 首次启动自动从 config.example.json 生成 /config/config.json 并适配容器路径；
  2. 并行托管三项服务：
       - hub115 web   (:8115) Web 管理面板与定时调度
       - hub115 proxy (:8097) Emby 302 播放反代与 /hub/ 用户中心
       - hub115 serve (:8098) MediaInfo 扫描网关（检测到主账号 Cookie 后自动拉起，无 Cookie 时静默待命不刷崩）
  3. 捕获 SIGTERM / SIGINT 优雅停止全部子进程，确保 SQLite WAL 干净落盘。
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

APP_ROOT = Path("/app")
CONFIG_DIR = Path(os.environ.get("HUB115_CONFIG_DIR", "/config"))
CONFIG_PATH = Path(os.environ.get("HUB115_CONFIG", str(CONFIG_DIR / "config.json")))
EXAMPLE_PATH = APP_ROOT / "hub115" / "config.example.json"


def _env_bool(name: str, default: bool = True) -> bool:
    v = os.environ.get(name)
    if v is None or not v.strip():
        return default
    return v.strip().lower() not in ("0", "false", "no", "off")


def _init_config() -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    for sub in ("data", "logs", "secrets"):
        (CONFIG_DIR / sub).mkdir(parents=True, exist_ok=True)
    if CONFIG_PATH.is_file():
        return

    raw = json.loads(EXAMPLE_PATH.read_text(encoding="utf-8"))
    raw["db_path"] = str(CONFIG_DIR / "data" / "hub115.db")
    raw["log_dir"] = str(CONFIG_DIR / "logs")
    raw.setdefault("account", {})
    raw["account"]["cookie_path"] = str(CONFIG_DIR / "cookies-115.txt")
    raw["account"]["open_token_path"] = str(CONFIG_DIR / "open-token-115.json")
    raw.setdefault("proxy", {})
    raw["proxy"]["vault_key_path"] = str(CONFIG_DIR / "secrets" / "vault.key")

    emby_url = os.environ.get("EMBY_URL", "").strip()
    if emby_url:
        raw.setdefault("emby", {})["url"] = emby_url
        raw["proxy"]["emby_url"] = emby_url

    gw_host = os.environ.get("GATEWAY_HOST", "").strip()
    if gw_host:
        raw.setdefault("gateway", {})["host"] = gw_host

    CONFIG_PATH.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[entrypoint] 已初始化默认配置 -> {CONFIG_PATH}", flush=True)


def _master_cookie_ready() -> bool:
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        cp = str((raw.get("account") or {}).get("cookie_path") or "").strip()
    except Exception:
        cp = ""
    candidates = [Path(cp)] if cp else []
    env_cp = os.environ.get("P115_COOKIE", "").strip()
    if env_cp:
        candidates.append(Path(env_cp))
    candidates.append(CONFIG_DIR / "cookies-115.txt")
    for p in candidates:
        try:
            if p.is_file() and p.stat().st_size > 10:
                return True
        except OSError:
            pass
    return False


def main() -> int:
    _init_config()
    cfg_arg = str(CONFIG_PATH)

    services: list[tuple[str, list[str], bool]] = []
    web_on = _env_bool("ENABLE_WEB", True)
    if web_on:
        services.append(("web", [sys.executable, "-m", "hub115", "-c", cfg_arg, "web"], False))
    elif _env_bool("ENABLE_LIFE", False):
        services.append(("life", [sys.executable, "-m", "hub115", "-c", cfg_arg, "life", "run"], True))
    if _env_bool("ENABLE_PROXY", True):
        services.append(("proxy", [sys.executable, "-m", "hub115", "-c", cfg_arg, "proxy"], False))
    if _env_bool("ENABLE_GATEWAY", True):
        services.append(("gateway", [sys.executable, "-m", "hub115", "-c", cfg_arg, "serve", "--allow-master-temp"], True))

    procs: dict[str, Optional[subprocess.Popen]] = {name: None for name, _, _ in services}
    last_start: dict[str, float] = {name: 0.0 for name, _, _ in services}
    next_retry: dict[str, float] = {name: 0.0 for name, _, _ in services}
    fail_streak: dict[str, int] = {name: 0 for name, _, _ in services}
    gw_wait_logged = False
    stopping = False

    def _on_signal(signum, _frame):
        nonlocal stopping
        if not stopping:
            stopping = True
            print(f"[entrypoint] 收到退出信号 ({signum})，正在优雅停止全部服务...", flush=True)

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    print("[entrypoint] hub115 容器启动中（管理面板 :8115 | 播放反代 :8097 | MediaInfo 网关 :8098）", flush=True)

    try:
        while not stopping:
            now = time.monotonic()
            # PID 1 回收可能遗留的孤儿孙进程，防僵尸进程累积
            if hasattr(os, "waitpid") and hasattr(os, "WNOHANG"):
                try:
                    tracked = {p.pid for p in procs.values() if p is not None and p.poll() is None}
                    while True:
                        pid_r, _st = os.waitpid(-1, os.WNOHANG)
                        if pid_r <= 0 or pid_r in tracked:
                            break
                except ChildProcessError:
                    pass
                except OSError:
                    pass
            for name, cmd, need_cookie in services:
                proc = procs[name]
                if proc is not None and proc.poll() is None:
                    if (now - last_start[name]) >= 60.0 and fail_streak[name] > 0:
                        fail_streak[name] = 0
                    continue
                if proc is not None:
                    rc = proc.returncode
                    uptime = now - last_start[name]
                    fail_streak[name] = 1 if uptime >= 60.0 else (fail_streak[name] + 1)
                    backoff = min(300.0, 5.0 * (2 ** min(fail_streak[name] - 1, 6)))
                    next_retry[name] = now + backoff
                    print(f"[entrypoint] 服务 {name} 已退出 (code={rc})，{int(backoff)} 秒后自动拉起...", flush=True)
                    procs[name] = None
                if need_cookie and not _master_cookie_ready():
                    if not gw_wait_logged:
                        print(
                            f"[entrypoint] 尚未检测到主账号 Cookie ({CONFIG_DIR / 'cookies-115.txt'})，"
                            f"gateway(:8098) 待命等待中（放入 Cookie 后自动启动）",
                            flush=True,
                        )
                        gw_wait_logged = True
                    continue
                if now < next_retry[name]:
                    continue
                gw_wait_logged = False if name == "gateway" else gw_wait_logged
                last_start[name] = now
                procs[name] = subprocess.Popen(cmd, cwd=str(APP_ROOT))
                print(f"[entrypoint] 已启动服务 {name} (pid={procs[name].pid})", flush=True)
            time.sleep(1.0)
    finally:
        for name, proc in procs.items():
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
        deadline = time.monotonic() + 10.0
        for name, proc in procs.items():
            if proc is None:
                continue
            rem = max(0.1, deadline - time.monotonic())
            try:
                proc.wait(timeout=rem)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
        print("[entrypoint] 全部服务已安全停止", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
