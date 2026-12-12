# -*- coding: utf-8 -*-
"""hub115 Phase 2 播放调度子系统（纯秒传 + 中转护盾 + 负载均衡 + 30 分钟滑动直链缓存）。"""

from __future__ import annotations

from .accounts import AccountInfo, AccountManager, QRLoginManager, mask_uid, normalize_cache_dir
from .links import NegativeCache, SlidingLinkCache, ua_fingerprint
from .router import EmbyUserPolicy, PlaybackRouter, RouteDecision
from .scheduler import ActiveSession, PoolScheduler, SessionTracker
from .transfer import RapidTransferEngine, TransferError

__all__ = [
    "AccountInfo",
    "AccountManager",
    "QRLoginManager",
    "mask_uid",
    "normalize_cache_dir",
    "SlidingLinkCache",
    "NegativeCache",
    "ua_fingerprint",
    "ActiveSession",
    "SessionTracker",
    "PoolScheduler",
    "RapidTransferEngine",
    "TransferError",
    "EmbyUserPolicy",
    "RouteDecision",
    "PlaybackRouter",
]
