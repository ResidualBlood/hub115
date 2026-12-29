# -*- coding: utf-8 -*-
"""
hub115 — 基于 api115 的开源零依赖 115 多云管理、备份与 Emby 302 播放中枢。

分层结构：
  - hub115.core    : 共享底座（配置、SQLite WAL v8、跨进程锁、无 ? STRM 编解码、跨平台文件操作）
  - hub115.sync    : STRM 差量同步、115 生活事件实时增量引擎、外挂字幕按需拉取与 Emby 去抖局部刷新
  - hub115.drive   : 115 云盘文件面板、Emby 本地 SQLite 零 API 浏览、非根目录子树内存/永久磁盘缓存与原地增量同步
  - hub115.tidy    : 115 云端媒体智能整理、离线元数据库管理、已整理目录跨库合并洗版与 0-API 缓存树复用
  - hub115.clouds  : 多云存储注册表、独立代理隧道（HTTP/SOCKS5）与 Google Drive 浏览/Resumable 上传引擎
  - hub115.media   : 官方 MediaInfo CLI 回环 Range 探测引擎、跨云 SHA-1 缓存与快捷入口存储
  - hub115.rapid   : GD → 115 多线程 4.0 秒传、阿里云 OSS 流式分片兜底与滚动 24h 非秒传配额硬熔断
  - hub115.backup  : 全能多存储互备引擎（GD ↔ 115 ↔ 本机）、文件过滤引擎、Cron/间隔调度与孤儿分片回收
  - hub115.gateway : MediaInfo 302 直链网关（含无索引分片 fMP4 1.5s 秒扫加速）
  - hub115.proxy   : Emby 反代 302 播放中枢、小号池负载均衡与 /hub/ 零知识用户中心
  - hub115.web     : 零构建 Web 管理面板、Emby 海报墙、多标签云盘文件浏览器与备份/任务中心
  - hub115.cli     : 统一命令行入口（python -m hub115）
"""

from __future__ import annotations

__version__ = "0.12.12"

__all__ = ["__version__"]
