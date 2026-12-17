# -*- coding: utf-8 -*-
"""统一只读文件系统协议（115 虚拟目录树专用）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Iterator, Optional, Protocol


@dataclass(frozen=True)
class VirtualFile:
    """统一文件节点表示（附带 115 云端 fid / parent_cid / SHA-1 / pickcode）。"""

    path: str
    name: str
    size: int
    mtime: int = 0
    fid: str = ""
    parent_cid: str = ""
    sha1: str = ""
    pickcode: str = ""


class MediaFS(Protocol):
    """通用只读文件树协议（供 organizer.py 与 plan_io.py 规划阶段调用）。"""

    kind: str  # "p115"

    def walk(self, root: str) -> Iterator[tuple[str, list[str], list[str]]]:
        ...

    def getsize(self, path: str) -> int:
        ...

    def exists(self, path: str) -> bool:
        ...

    def stat_sig(self, path: str) -> tuple[int, int]:
        ...

    def node(self, path: str) -> Optional[VirtualFile]:
        ...

    def read_nfo_ids(
        self, nfo_paths: list[str]
    ) -> tuple[Optional[str], Optional[int], Optional[int], Optional[int]]:
        ...

    def prepare_destinations(self, dest_dirs: Iterable[str]) -> None:
        ...


class Sha1Provider(Protocol):
    """零下载 SHA-1 提供器协议。"""

    enabled: bool
    source_desc: str

    def get_sha1(self, filepath: str, file_size: int = 0) -> Optional[str]:
        ...
