# -*- coding: utf-8 -*-
"""
hub115 — 基于 api115 的去 CD2 115 STRM 同步与播放中枢。

分层结构：
  - hub115.core    : 共享底座（配置、SQLite WAL、无 ? STRM 编解码、跨平台文件操作、Phase 2 契约）
  - hub115.sync    : Phase 1 STRM 差量同步、外挂字幕按需拉取与 Emby 精准局部刷新
  - hub115.gateway : Phase 2 预留（302 直链播放网关 + 大号冷库与小号池隔离）
  - hub115.cli     : 统一命令行入口（python -m hub115）
"""

from __future__ import annotations

__version__ = "0.1.0"

__all__ = ["__version__"]
