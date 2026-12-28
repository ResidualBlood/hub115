# -*- coding: utf-8 -*-
"""
云盘「文件筛选」分类与扩展名唯一真源（filetypes.py）：
  - 与 115 官方 7 大分类编号（type=1..7）完全一致，并按 115 真机实测校准（如 .iso 归入 video/type=4）；
  - 7 个分类扩展名集合严格互斥，供 115 子树快照、Google Drive 与挂载存储统一使用；
  - 提供后缀名 NFKC 规范化与严格校验、GD 原生文档/文件夹快捷方式 MIME 语义判定。
"""

from __future__ import annotations

import os
import re
import unicodedata
from dataclasses import dataclass
from typing import Optional

GD_FOLDER_MIME = "application/vnd.google-apps.folder"
GD_SHORTCUT_MIME = "application/vnd.google-apps.shortcut"
GD_NATIVE_DOC_MIMES: frozenset[str] = frozenset(
    {
        "application/vnd.google-apps.document",
        "application/vnd.google-apps.spreadsheet",
        "application/vnd.google-apps.presentation",
    }
)

_SUFFIX_RE = re.compile(r'^[^\s./\\:*?"<>|,;\x00-\x1f]{1,20}$')


@dataclass(frozen=True, slots=True)
class FileCategory:
    id: str
    label: str
    type_id: int
    extensions: frozenset[str]


# 按 115 官方视图设置 3×3 顺序定义；各集合严格互斥；iso 经 115 真机实测归属 video (type=4)
CATEGORIES: tuple[FileCategory, ...] = (
    FileCategory(
        id="video",
        label="视频",
        type_id=4,
        extensions=frozenset(
            {
                "mkv", "mp4", "ts", "m2ts", "mts", "avi", "mov", "wmv", "flv", "f4v",
                "webm", "rmvb", "rm", "m4v", "mpg", "mpeg", "vob", "3gp", "asf", "ogv",
                "iso",
            }
        ),
    ),
    FileCategory(
        id="audio",
        label="音频",
        type_id=3,
        extensions=frozenset(
            {
                "mp3", "flac", "wav", "ape", "aac", "m4a", "ogg", "opus", "wma",
                "aiff", "aif", "alac", "dsf", "dff", "dts", "ac3", "eac3", "mka",
                "amr", "mid",
            }
        ),
    ),
    FileCategory(
        id="image",
        label="图片",
        type_id=2,
        extensions=frozenset(
            {
                "jpg", "jpeg", "jfif", "png", "gif", "bmp", "webp", "tif", "tiff",
                "heic", "heif", "avif", "svg", "ico", "psd", "raw", "cr2", "nef",
                "arw", "dng",
            }
        ),
    ),
    FileCategory(
        id="doc",
        label="文档",
        type_id=1,
        extensions=frozenset(
            {
                "doc", "docx", "xls", "xlsx", "ppt", "pptx", "pdf", "txt", "md",
                "rtf", "csv", "wps", "et", "dps", "odt", "ods", "odp", "pages",
                "numbers",
            }
        ),
    ),
    FileCategory(
        id="software",
        label="软件",
        type_id=6,
        extensions=frozenset(
            {
                "exe", "msi", "apk", "xapk", "apks", "ipa", "dmg", "pkg", "deb",
                "rpm", "appimage",
            }
        ),
    ),
    FileCategory(
        id="archive",
        label="压缩包",
        type_id=5,
        extensions=frozenset(
            {
                "zip", "rar", "7z", "tar", "gz", "bz2", "xz", "tgz", "tbz2",
                "zst", "lzma", "cab",
            }
        ),
    ),
    FileCategory(
        id="book",
        label="书籍",
        type_id=7,
        extensions=frozenset(
            {
                "epub", "mobi", "azw", "azw3", "fb2", "djvu", "cbz", "cbr", "chm", "umd",
            }
        ),
    ),
)

CATEGORY_BY_ID: dict[str, FileCategory] = {c.id: c for c in CATEGORIES}
CATEGORY_BY_TYPE_ID: dict[int, FileCategory] = {c.type_id: c for c in CATEGORIES}

EXT_TO_CATEGORY: dict[str, str] = {}
for _cat in CATEGORIES:
    for _ext in _cat.extensions:
        if _ext in EXT_TO_CATEGORY:
            raise AssertionError(f"Duplicate extension {_ext!r} across categories")
        EXT_TO_CATEGORY[_ext] = _cat.id

_OTHER_CATEGORY_EXTS: dict[str, frozenset[str]] = {
    c.id: frozenset(ext for other in CATEGORIES if other.id != c.id for ext in other.extensions)
    for c in CATEGORIES
}


def extract_ext_nodot(name: str) -> str:
    """提取小写无前导点扩展名；无扩展名或仅前导点隐藏文件返回空串。"""
    s = str(name or "")
    if not s:
        return ""
    _, ext = os.path.splitext(s)
    if not ext or ext == ".":
        return ""
    return ext[1:].lower()


def classify_ext(ext_nodot: str) -> str:
    """返回小写无点扩展名对应的分类 ID；未归类返回空串。"""
    key = str(ext_nodot or "").strip().lower().lstrip(".")
    return EXT_TO_CATEGORY.get(key, "")


def normalize_suffix(raw: str) -> str:
    """
    后缀名规范化：
      1) NFKC 归一 + 去首尾空白；
      2) 最多去掉 1 个前导点号 + 转小写；
      3) 严格校验仅含 1~20 个非空白/非分隔/非非法路径字符（拒绝多后缀、通配符与双扩展名）。
    """
    s = unicodedata.normalize("NFKC", str(raw or "")).strip()
    if not s:
        return ""
    if s.startswith("."):
        s = s[1:]
    s = s.lower()
    if not _SUFFIX_RE.fullmatch(s):
        raise ValueError("后缀名格式不合法：请输入单个 1~20 位不含点号、空格或特殊符号的文件后缀")
    return s


@dataclass(frozen=True, slots=True)
class FileFilter:
    """不可变文件筛选条件：file_type（7 类之一）与 suffix（规范化单个无点小写后缀）严格二选一。"""

    file_type: str = ""
    suffix: str = ""

    def __post_init__(self) -> None:
        ft = str(self.file_type or "").strip().lower()
        sf = str(self.suffix or "").strip().lower()
        if bool(ft) == bool(sf):
            raise ValueError("FileFilter 必须在 file_type 与 suffix 中二选一")
        if ft and ft not in CATEGORY_BY_ID:
            raise ValueError(f"不支持的文件分类: {ft}")
        if sf and not _SUFFIX_RE.fullmatch(sf):
            raise ValueError(f"不合法的文件后缀名: {sf}")
        object.__setattr__(self, "file_type", ft)
        object.__setattr__(self, "suffix", sf)

    @property
    def type_id(self) -> int:
        return CATEGORY_BY_ID[self.file_type].type_id if self.file_type else 0

    @property
    def label(self) -> str:
        return CATEGORY_BY_ID[self.file_type].label if self.file_type else f".{self.suffix}"

    @property
    def cache_key(self) -> tuple[str, str]:
        return (self.file_type, self.suffix)

    @property
    def other_category_exts(self) -> frozenset[str]:
        return _OTHER_CATEGORY_EXTS.get(self.file_type, frozenset())

    def to_dict(self) -> dict[str, str]:
        return {
            "file_type": self.file_type,
            "suffix": self.suffix,
            "label": self.label,
        }

    def matches(
        self,
        name: str,
        *,
        is_dir: bool = False,
        mime: str = "",
        shortcut_target_mime: str = "",
    ) -> bool:
        if is_dir:
            return False
        m = str(mime or "").strip().lower()
        tm = str(shortcut_target_mime or "").strip().lower()
        if m == GD_FOLDER_MIME:
            return False
        if m == GD_SHORTCUT_MIME and tm == GD_FOLDER_MIME:
            return False
        ext = extract_ext_nodot(name)
        if self.suffix:
            return ext == self.suffix
        if self.file_type == "doc":
            if m in GD_NATIVE_DOC_MIMES or (m == GD_SHORTCUT_MIME and tm in GD_NATIVE_DOC_MIMES):
                return True
        return ext in CATEGORY_BY_ID[self.file_type].extensions


def parse_file_filter(file_type: str = "", suffix: str = "") -> Optional[FileFilter]:
    """解析请求中的 file_type / suffix；均为空或 file_type=all 返回 None；冲突或非法抛 ValueError。"""
    ft = str(file_type or "").strip().lower()
    if ft == "all":
        ft = ""
    sf_raw = str(suffix or "").strip()
    if ft and sf_raw:
        raise ValueError("不能同时指定文件分类（file_type）与后缀名（suffix）")
    if not ft and not sf_raw:
        return None
    if ft:
        if ft not in CATEGORY_BY_ID:
            raise ValueError(f"不支持的文件分类: {ft}")
        return FileFilter(file_type=ft, suffix="")
    sf = normalize_suffix(sf_raw)
    if not sf:
        raise ValueError("请输入有效的文件后缀名")
    return FileFilter(file_type="", suffix=sf)


__all__ = [
    "CATEGORIES",
    "CATEGORY_BY_ID",
    "CATEGORY_BY_TYPE_ID",
    "EXT_TO_CATEGORY",
    "FileCategory",
    "FileFilter",
    "GD_FOLDER_MIME",
    "GD_NATIVE_DOC_MIMES",
    "GD_SHORTCUT_MIME",
    "classify_ext",
    "extract_ext_nodot",
    "normalize_suffix",
    "parse_file_filter",
]
