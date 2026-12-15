# -*- coding: utf-8 -*-
"""外部云盘专用隔离网络与代理传输层（永不读写环境变量代理，与 115 / Emby 流量完全隔离）。"""

from __future__ import annotations

from .pool import DEFAULT_GOOGLE_ALLOWED_HOSTS, HostBlockedError, PoolResponse, ProxiedPool, StreamResponse, is_host_allowed
from .proxy import ProxyError, ProxySpec, open_https_connection

__all__ = [
    "ProxyError",
    "ProxySpec",
    "open_https_connection",
    "DEFAULT_GOOGLE_ALLOWED_HOSTS",
    "HostBlockedError",
    "PoolResponse",
    "StreamResponse",
    "ProxiedPool",
    "is_host_allowed",
]
