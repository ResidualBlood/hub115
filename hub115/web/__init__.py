# -*- coding: utf-8 -*-
"""hub115 Web 管理面板（延迟导出 server，避免 configpack -> config_store -> server 循环导入）。"""

from __future__ import annotations

from typing import Any

__all__ = ["WebApp", "reset_admin_password", "serve_web"]


def __getattr__(name: str) -> Any:
    if name in ("WebApp", "reset_admin_password", "serve_web"):
        from . import server

        return getattr(server, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
