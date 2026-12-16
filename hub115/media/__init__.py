# -*- coding: utf-8 -*-
"""
hub115 官方 MediaInfo CLI 洗版探测子包：
  - binary.py   : 官方 mediainfo CLI 路径查找、版本检测与安装引导
  - sources.py  : 115（固定内部 UA + 有界 Range）与 Google Drive（代理池 + OAuth）统一 RangeSource
  - loopback.py : 独立 127.0.0.1:0 一次性回环 Range 代理（1 MiB 分块缓存 + 自适应预读 + 字节硬上限）
  - summary.py  : MediaInfo --Output=JSON 洗版核心摘要与音轨/字幕归一化
  - store.py    : media_probes（SQLite + LRU）与 drive_pins 持久化存储
  - probe.py    : MediaProbeService 协调器（并发闸门 + single-flight + 3 次 CLI 零冗余流量）
"""

from .binary import detect_mediainfo_binary
from .probe import MediaProbeError, MediaProbeService
from .store import MediaProbeStore, PinStore
from .summary import summarize_mediainfo_json

__all__ = [
    "MediaProbeError",
    "MediaProbeService",
    "MediaProbeStore",
    "PinStore",
    "detect_mediainfo_binary",
    "summarize_mediainfo_json",
]
