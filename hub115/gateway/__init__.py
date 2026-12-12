# -*- coding: utf-8 -*-
"""
hub115 轻量 302 直链播放与 MediaInfo 扫描网关子包。

当前已实现：
  - cache.py  : 进程内存 LRU 直链缓存 + 单飞去重，按 (account_key, pickcode, ua_fp) 透传 User-Agent
  - server.py : 纯标准库 ThreadingHTTPServer 302 网关（/d/{pickcode}/{sha1}/{encoded_filename} 与 /health）

Phase 2 播放隔离演进（小号池，仅播放流量走小号）：
  - pool.py     : 小号池（独立凭证 / Gate / AccountLock）、权重负载均衡、健康检查与空间水位管理
  - transfer.py : 大号 0 直链分享转存（share_send -> share_receive -> share_cancel）与小号间秒传兜底
"""

from __future__ import annotations

from .cache import DirectLinkCache, ua_fingerprint
from .server import GatewayRuntime, serve_gateway

__all__ = [
    "ua_fingerprint",
    "DirectLinkCache",
    "GatewayRuntime",
    "serve_gateway",
]
