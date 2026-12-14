# -*- coding: utf-8 -*-
"""
hub115 — 基于 api115 的去 CD2 115 STRM 同步与播放中枢。

分层结构：
  - hub115.core    : 共享底座（配置、SQLite WAL v3、三把跨进程锁、无 ? STRM 编解码、跨平台文件操作）
  - hub115.sync    : STRM 差量同步、115 生活事件实时增量引擎、外挂字幕按需拉取与 Emby 去抖局部刷新
  - hub115.gateway : MediaInfo 302 直链网关（含无索引分片 fMP4 秒扫加速）
  - hub115.proxy   : Emby 反代 302 播放中枢、小号池负载均衡与 /hub/ 零知识用户中心
  - hub115.web     : 零构建 Web 管理面板、Emby 海报墙、定时调度与生活事件实时调度
  - hub115.cli     : 统一命令行入口（python -m hub115）
"""

from __future__ import annotations

__version__ = "0.2.0"

__all__ = ["__version__"]
