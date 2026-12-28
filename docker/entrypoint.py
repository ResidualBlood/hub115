#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
hub115 Docker 容器统一启动入口（100% 纯 Python 标准库多进程看护，零第三方进程管理工具）。

设计理念：一套统一部署，无需区分模式，按需自动拉起：
  1. 首次启动自动从 config.example.json 生成 /config/config.json（默认 mappings=[]，无需 Emby 或 /strm 即可零报错启动）；
  2. 管理面板 hub115 web (:8115) 始终立即启动（~25 MiB 内存），开箱即可使用「云盘文件」与「备份计划」；
  3. 播放反代 hub115 proxy (:8097) 与 MediaInfo 网关 hub115 serve (:8098) 默认按需自动拉起（auto）：
       - 未配置 Emby 且无 STRM 映射时静默待命（0 内存、0 报错日志）；
       - 日后用户在网页「系统设置」填入 Emby 地址/API Key 或新增 STRM 映射后，2 秒内自动热拉起，无需重装容器！
       - 也可通过 ENABLE_PROXY / ENABLE_GATEWAY=true|false 显式覆盖。
  4. 捕获 SIGTERM / SIGINT 优雅停止全部子进程，确保 SQLite WAL 干净落盘。
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional

APP_ROOT = Path("/app")
CONFIG_DIR = Path(os.environ.get("HUB115_CONFIG_DIR") or "/config")
CONFIG_PATH = Path(os.environ.get("HUB115_CONFIG", str(CONFIG_DIR / "config.json")))
EXAMPLE_PATH = APP_ROOT / "hub115" / "config.example.json"


def _env_bool(name: str, default: bool = True) -> bool:
    v = os.environ.get(name)
    if v is None or not v.strip():
        return default
    return v.strip().lower() not in ("0", "false", "no", "off")


def _env_tri(name: str, default: str = "auto") -> str:
    """解析 true / false / auto 三态开关（兼容历史 true/false 环境变量）。"""
    v = (os.environ.get(name) or "").strip().lower()
    if not v:
        return default
    if v in ("1", "true", "yes", "on", "always"):
        return "true"
    if v in ("0", "false", "no", "off", "never"):
        return "false"
    return "auto"


def _init_config() -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    for sub in ("data", "logs", "secrets"):
        (CONFIG_DIR / sub).mkdir(parents=True, exist_ok=True)
    if CONFIG_PATH.is_file():
        return

    raw = json.loads(EXAMPLE_PATH.read_text(encoding="utf-8"))
    raw["db_path"] = str(CONFIG_DIR / "data" / "hub115.db")
    raw["log_dir"] = str(CONFIG_DIR / "logs")
    # 首次自动生成时默认空映射，避免无 Emby 的多云/备份机器出现虚假 /strm 占位目录
    raw["mappings"] = []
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

    web_port = os.environ.get("WEB_PORT", "").strip()
    if web_port.isdigit() and 1 <= int(web_port) <= 65535:
        raw.setdefault("web", {})["port"] = int(web_port)

    CONFIG_PATH.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[entrypoint] 已初始化默认配置 -> {CONFIG_PATH}", flush=True)


def _read_config_raw() -> dict[str, Any]:
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _master_cookie_ready(raw_cfg: dict[str, Any]) -> bool:
    cp = str((raw_cfg.get("account") or {}).get("cookie_path") or "").strip()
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


def _emby_stack_configured(raw_cfg: dict[str, Any], *, env_emby_url: bool) -> bool:
    """判断用户是否已启用或配置 Emby / STRM 媒体中枢（满足任一条件即自动拉起 proxy / gateway）。"""
    if env_emby_url:
        return True
    emby = raw_cfg.get("emby") or {}
    proxy = raw_cfg.get("proxy") or {}
    mappings = raw_cfg.get("mappings") or []
    if bool(emby.get("enabled")):
        return True
    if str(emby.get("api_key") or "").strip():
        return True
    if str(proxy.get("emby_api_key") or "").strip():
        return True
    if isinstance(mappings, list) and len(mappings) > 0:
        return True
    return False


def _reap_children(procs: dict[str, Optional[subprocess.Popen]]) -> None:
    """PID 1 非阻塞回收已退出子进程（孤儿与受管子进程均处理，受管子进程保留真实退出码）。"""
    if not (hasattr(os, "waitpid") and hasattr(os, "WNOHANG")):
        return
    tracked_by_pid = {p.pid: p for p in procs.values() if p is not None and p.returncode is None}
    try:
        while True:
            pid_r, st_r = os.waitpid(-1, os.WNOHANG)
            if pid_r <= 0:
                break
            proc_r = tracked_by_pid.pop(pid_r, None)
            if proc_r is not None:
                proc_r.returncode = os.waitstatus_to_exitcode(st_r)
    except (ChildProcessError, OSError):
        pass


def _restart_flag_path() -> Path:
    """面板重启哨兵路径，必须与 hub115/web/updater.py 的 _docker_restart_flag() 保持一致。"""
    return CONFIG_DIR / "data" / ".restart_all"


def _consume_restart_flag(flag: Path, handled: Optional[tuple[int, int]]) -> tuple[bool, Optional[tuple[int, int]]]:
    """读取并清除重启哨兵，返回 (是否需要重启, 已处理但删不掉的哨兵标识)。

    哨兵删除失败（只读挂载、权限异常等）时记录其 mtime 与 inode，同一个哨兵只处理一次，避免无限重启。
    """
    try:
        st = flag.stat()
    except FileNotFoundError:
        return False, None
    except OSError:
        return False, handled
    sig = (st.st_mtime_ns, st.st_ino)
    fresh = sig != handled
    try:
        flag.unlink(missing_ok=True)
        return fresh, None
    except OSError as exc:
        if fresh:
            print(f"[entrypoint] 重启信号文件无法删除 ({flag}): {exc}，已记录为已处理", flush=True)
        return fresh, sig


def _stop_all(procs: dict[str, Optional[subprocess.Popen]], timeout: float) -> None:
    """优雅停止全部受管子进程；超时则强杀，并务必回收，避免残留僵尸进程或旧进程占用端口。"""
    alive = [p for p in procs.values() if p is not None and p.poll() is None]
    for p in alive:
        try:
            p.terminate()
        except OSError:
            pass
    deadline = time.monotonic() + timeout
    for p in alive:
        try:
            p.wait(timeout=max(0.1, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            try:
                p.kill()
            except OSError:
                pass
            try:
                p.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                print(f"[entrypoint] 子进程 pid={p.pid} 强制结束后仍未退出", flush=True)


def main() -> int:
    _init_config()
    cfg_arg = str(CONFIG_PATH)
    env_emby_url = bool(os.environ.get("EMBY_URL", "").strip())

    web_on = _env_bool("ENABLE_WEB", True)
    proxy_mode = _env_tri("ENABLE_PROXY", "auto")
    gw_mode = _env_tri("ENABLE_GATEWAY", "auto")

    # (name, cmd, mode: "always" | "auto_proxy" | "auto_gateway" | "always_cookie")
    services: list[tuple[str, list[str], str]] = []
    if web_on:
        services.append(("web", [sys.executable, "-m", "hub115", "-c", cfg_arg, "web"], "always"))
    elif _env_bool("ENABLE_LIFE", False):
        services.append(("life", [sys.executable, "-m", "hub115", "-c", cfg_arg, "life", "run"], "always_cookie"))

    if proxy_mode == "true":
        services.append(("proxy", [sys.executable, "-m", "hub115", "-c", cfg_arg, "proxy"], "always"))
    elif proxy_mode == "auto":
        services.append(("proxy", [sys.executable, "-m", "hub115", "-c", cfg_arg, "proxy"], "auto_proxy"))

    if gw_mode == "true":
        services.append(
            ("gateway", [sys.executable, "-m", "hub115", "-c", cfg_arg, "serve", "--allow-master-temp"], "always_cookie")
        )
    elif gw_mode == "auto":
        services.append(
            ("gateway", [sys.executable, "-m", "hub115", "-c", cfg_arg, "serve", "--allow-master-temp"], "auto_gateway")
        )

    procs: dict[str, Optional[subprocess.Popen]] = {name: None for name, _, _ in services}
    last_start: dict[str, float] = {name: 0.0 for name, _, _ in services}
    next_retry: dict[str, float] = {name: 0.0 for name, _, _ in services}
    fail_streak: dict[str, int] = {name: 0 for name, _, _ in services}
    standby_logged: dict[str, bool] = {}
    restart_flag = _restart_flag_path()
    handled_flag: Optional[tuple[int, int]] = None
    # 告知子进程运行在本入口看护之下（部分容器运行时不提供 /.dockerenv）
    child_env = {**os.environ, "HUB115_IN_DOCKER": "1"}
    stopping = False

    def _on_signal(signum, _frame):
        nonlocal stopping
        if not stopping:
            stopping = True
            print(f"[entrypoint] 收到退出信号 ({signum})，正在优雅停止全部服务...", flush=True)

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    print(
        f"[entrypoint] hub115 容器启动中（管理面板 :8115 | 播放反代={proxy_mode} | MediaInfo 网关={gw_mode}）",
        flush=True,
    )

    try:
        while not stopping:
            now = time.monotonic()
            # PID 1 回收已退出孤儿与受管子进程，防僵尸进程累积并保留受管进程真实退出码
            _reap_children(procs)

            # 面板触发的在线更新/回退重启哨兵：优雅重启全部受管子服务且免退避立即拉起
            do_restart, handled_flag = _consume_restart_flag(restart_flag, handled_flag)
            if do_restart:
                print("[entrypoint] 收到面板重启信号，正在优雅重启全部服务...", flush=True)
                _stop_all(procs, 8.0)
                for _nm in procs:
                    procs[_nm] = None
                    fail_streak[_nm] = 0
                    next_retry[_nm] = 0.0
                    standby_logged[_nm] = False
                now = time.monotonic()

            raw_cfg = _read_config_raw()
            cookie_ok = _master_cookie_ready(raw_cfg)
            emby_ready = _emby_stack_configured(raw_cfg, env_emby_url=env_emby_url)

            for name, cmd, cond in services:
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

                # 按需待命守卫：未配置 Emby 时不启 proxy/gateway（0 内存占用），一旦在网页配置立刻热拉起
                if cond == "auto_proxy" and not emby_ready:
                    if not standby_logged.get(name):
                        print(
                            "[entrypoint] proxy(:8097) 按需待命中（当前无 Emby/映射配置，纯多云与备份模式零占用；"
                            "在面板填入 Emby API Key 或添加映射后自动启动）",
                            flush=True,
                        )
                        standby_logged[name] = True
                    continue
                if cond == "auto_gateway" and (not emby_ready or not cookie_ok):
                    if not standby_logged.get(name):
                        why = "未配置 Emby/映射" if not emby_ready else f"尚未检测到主账号 Cookie ({CONFIG_DIR / 'cookies-115.txt'})"
                        print(f"[entrypoint] gateway(:8098) 按需待命中（{why}，条件就绪后自动启动）", flush=True)
                        standby_logged[name] = True
                    continue
                if cond == "always_cookie" and not cookie_ok:
                    if not standby_logged.get(name):
                        print(
                            f"[entrypoint] 尚未检测到主账号 Cookie ({CONFIG_DIR / 'cookies-115.txt'})，"
                            f"{name} 待命等待中（扫码登录主账号后自动启动）",
                            flush=True,
                        )
                        standby_logged[name] = True
                    continue

                if now < next_retry[name]:
                    continue
                standby_logged[name] = False
                last_start[name] = now
                procs[name] = subprocess.Popen(cmd, cwd=str(APP_ROOT), env=child_env)
                print(f"[entrypoint] 已启动服务 {name} (pid={procs[name].pid})", flush=True)
            time.sleep(1.5)
    finally:
        _stop_all(procs, 10.0)
        print("[entrypoint] 全部服务已安全停止", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
