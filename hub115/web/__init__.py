# -*- coding: utf-8 -*-
"""hub115 Web 管理面板（Phase 1 同步控制 + Phase 2 播放网关 / 小号池监控预留）。"""

from __future__ import annotations

from .server import WebApp, reset_admin_password, serve_web

__all__ = ["WebApp", "reset_admin_password", "serve_web"]
