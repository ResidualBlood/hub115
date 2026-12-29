# -*- coding: utf-8 -*-
"""面板内的元数据回传调度：按间隔拉起 `hub115 meta-upload` 子进程；未开启时什么都不做。"""

from __future__ import annotations

import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Optional

from ..core.config import HubConfig


class MetaUploadRunner:
    def __init__(
        self,
        cfg_getter: Callable[[], HubConfig],
        repo_root: Path,
        *,
        busy_fn: Callable[[], bool],
        logger: Callable[[str], None],
    ):
        self._cfg_getter = cfg_getter
        self._repo_root = Path(repo_root)
        self._busy_fn = busy_fn
        self._log = logger
        self._stop = threading.Event()
        self._proc: Optional[subprocess.Popen] = None
        self._last_run = 0.0
        self._thread = threading.Thread(target=self._loop, name="hub115-meta-upload", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            proc.terminate()  # 中断的上传下次先核对云端，不会重复提交
            try:
                proc.wait(timeout=6.0)
            except subprocess.TimeoutExpired:
                proc.kill()

    def _loop(self) -> None:
        while not self._stop.wait(15.0):
            try:
                self._tick()
            except Exception as exc:
                self._log(f"[hub115-upload] 调度异常: {type(exc).__name__}: {exc}")

    def _tick(self) -> None:
        from ..core.locks import is_maintenance

        if is_maintenance():
            return
        cfg = self._cfg_getter()
        if not any(cfg.metadata_upload_exts(m) for m in cfg.mappings):
            return
        if time.time() - self._last_run < cfg.metadata.upload_interval_minutes * 60 or self._busy_fn():
            return
        self._proc = subprocess.Popen(
            [sys.executable, "-m", "hub115", "-c", str(cfg.config_path), "meta-upload"],
            cwd=str(self._repo_root),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        assert self._proc.stdout is not None
        with self._proc.stdout as out:
            for raw in iter(out.readline, b""):
                line = raw.decode("utf-8", errors="replace").rstrip()
                line = re.sub(r"^\d{4}-\d\d-\d\d [\d:]{8} \[\w+\] ", "", line)  # 子进程已带时间戳
                if line:
                    self._log(line)
        self._proc.wait()
        self._last_run = time.time()


__all__ = ["MetaUploadRunner"]
