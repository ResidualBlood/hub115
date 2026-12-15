# -*- coding: utf-8 -*-
"""多云存储适配层（Google Drive 等外部网盘的隔离网络代理、Vault 加密注册表与只读浏览）。"""

from __future__ import annotations

from .net import HostBlockedError, PoolResponse, ProxiedPool, ProxyError, ProxySpec, StreamResponse
from .registry import (
    CloudRegistry,
    CloudRegistryError,
    DriveRuntimeConfig,
    mask_client_id,
    parse_rclone_conf,
)

__all__ = [
    "ProxySpec",
    "ProxyError",
    "HostBlockedError",
    "ProxiedPool",
    "PoolResponse",
    "StreamResponse",
    "CloudRegistry",
    "CloudRegistryError",
    "DriveRuntimeConfig",
    "mask_client_id",
    "parse_rclone_conf",
]
