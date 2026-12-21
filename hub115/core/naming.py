# -*- coding: utf-8 -*-
"""
去路径化无 `?` STRM URL 编解码、跨平台 Portable 路径清洗与粘性冲突分配器（纯函数，无磁盘 IO）。

Phase 1（STRM 生成）与 Phase 2（302 播放网关路由解析）共用本模块，保证编解码契约永不漂移：
  - URL 模板：{base_url}/d/{pickcode}/{sha1}/{encoded_filename}
  - sha1 统一 40 位大写（与 api115.normalize_115_item / P115URL.sha1 一致），网关解析不区分大小写
  - 文件名先过 NFC + api115.escape_seg（'/'->'／'、'\\'->'＼'）再 quote(safe='')，杜绝 %2F/%5C 反代陷阱
"""

from __future__ import annotations

import re
import unicodedata
import urllib.parse
from collections.abc import Mapping
from typing import Any

from api115.pickcode import is_valid_pickcode
from api115.tree import escape_seg
from api115.utils import extract_file_ext

from .contracts import ParsedStrmPath

_SHA1_UPPER_RE = re.compile(r"^[0-9A-F]{40}$")
_STRM_PATH_RE = re.compile(r"^/d/([0-9a-z]{6,32})/([0-9A-Fa-f]{40})(?:/(.*))?$")

_CTRL_TRANS = str.maketrans({**{i: "_" for i in range(32)}, 127: "_"})

# POSIX 模式保留 Linux 合法字符（: ? * " < > |、首尾空格、尾点与 Windows 保留名）；
# '/' 与 '\' 均转全角以维持内部 POSIX 相对路径分隔符契约，杜绝路径切分与 '..\' 穿越。
_POSIX_TRANS = str.maketrans({**{i: "_" for i in range(32)}, 127: "_", "/": "／", "\\": "＼"})

NAMING_MODES: tuple[str, ...] = ("portable", "posix")

_PORTABLE_TRANS = str.maketrans(
    {
        **{i: "_" for i in range(32)},
        127: "_",
        "<": "＜",
        ">": "＞",
        ":": "：",
        '"': "＂",
        "|": "｜",
        "?": "？",
        "*": "＊",
        "/": "／",
        "\\": "＼",
    }
)

_VALIDATED_BASE_CACHE: dict[str, str] = {}

_WIN_RESERVED = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def normalize_sha1(sha1: str) -> str:
    """将 SHA-1 归一化为 40 位大写十六进制；缺失或非法返回空串。"""
    s = str(sha1 or "").strip().upper()
    if len(s) != 40:
        return ""
    return s if _SHA1_UPPER_RE.fullmatch(s) else ""


def is_valid_file_pickcode(pickcode: str) -> bool:
    """校验非空文件 pickcode（首字母必须为 a-e，规避 is_valid_pickcode('') == True）。"""
    pc = str(pickcode or "").strip()
    if not pc or pc[0] not in ("a", "b", "c", "d", "e"):
        return False
    return bool(is_valid_pickcode(pc))


def _validate_base_url(base_url: str) -> str:
    cached = _VALIDATED_BASE_CACHE.get(base_url)
    if cached is not None:
        return cached
    base = str(base_url or "").strip().rstrip("/")
    if not base or not base.startswith(("http://", "https://")):
        raise ValueError(f"非法 base_url: {base_url!r}")
    if not base.isascii():
        raise ValueError(f"base_url 必须为纯 ASCII: {base_url!r}")
    if "?" in base or "#" in base:
        raise ValueError(f"base_url 不能包含 '?' 或 '#': {base_url!r}")
    if len(_VALIDATED_BASE_CACHE) < 64:
        _VALIDATED_BASE_CACHE[base_url] = base
    return base


def build_strm_url(base_url: str, pickcode: str, sha1: str, filename: str) -> str:
    """构造无 `?` 路径式 STRM URL：{base_url}/d/{pickcode}/{sha1}/{encoded_filename}。"""
    base = _validate_base_url(base_url)

    pc = pickcode.strip() if isinstance(pickcode, str) else str(pickcode or "").strip()
    if not pc or pc[0] not in ("a", "b", "c", "d", "e") or not is_valid_pickcode(pc):
        raise ValueError(f"非法文件 pickcode: {pickcode!r}")

    s = sha1.strip().upper() if isinstance(sha1, str) else str(sha1 or "").strip().upper()
    if len(s) != 40 or not _SHA1_UPPER_RE.fullmatch(s):
        raise ValueError("sha1 缺失或非法")

    fn_str = filename if isinstance(filename, str) else str(filename or "")
    cleaned_name = fn_str.translate(_CTRL_TRANS)
    esc = escape_seg(cleaned_name)
    seg = esc if (esc.isascii() or unicodedata.is_normalized("NFC", esc)) else unicodedata.normalize("NFC", esc)
    enc = urllib.parse.quote(seg, safe="")
    if not enc:
        enc = "_"
    elif enc in (".", ".."):
        enc = enc.replace(".", "%2E")
    return f"{base}/d/{pc}/{s}/{enc}"


def encode_strm_bytes(url: str) -> bytes:
    """编码 STRM 单行内容：纯 ASCII + LF 换行，无 BOM。"""
    if "\n" in url or "\r" in url:
        raise ValueError(f"STRM URL 不得包含换行符: {url!r}")
    return (url + "\n").encode("ascii")


def parse_strm_request_path(raw_path: str) -> ParsedStrmPath | None:
    """
    Phase 2 网关共享解析器：直接对未解码的原始请求路径匹配前 3 段：
      /d/{pickcode}/{sha1}/{encoded_filename}
    只校验 pickcode 与 sha1（大小写无关归一化为大写），文件名段仅作展示，
    即使反代发生 %25 双重解码也不影响路由命中。
    """
    path_only = str(raw_path or "").split("?", 1)[0]
    m = _STRM_PATH_RE.match(path_only)
    if not m:
        return None
    pc, raw_sha1, raw_fn = m.group(1), m.group(2), m.group(3) or ""
    if not is_valid_file_pickcode(pc):
        return None
    norm_sha1 = normalize_sha1(raw_sha1)
    if not norm_sha1:
        return None
    decoded_fn = urllib.parse.unquote(raw_fn) if raw_fn else ""
    return ParsedStrmPath(
        pickcode=pc,
        sha1=norm_sha1,
        raw_filename=raw_fn,
        decoded_filename=decoded_fn,
    )


def split_stem_ext(name: str, *, preserve_leading: bool = False) -> tuple[str, str]:
    """拆分文件主名与小写扩展名（含点，如 '.mkv'）；先去尾空白再按最后一个点切分，避免尾空格错切。"""
    raw = str(name or "")
    trimmed = raw.rstrip() if preserve_leading else raw.strip()
    ext_raw = extract_file_ext(trimmed)
    if not ext_raw:
        return raw, ""
    stem = trimmed[: len(trimmed) - len(ext_raw)]
    return stem, ext_raw.lower()


def truncate_utf8(text: str, max_bytes: int) -> str:
    """按 UTF-8 字节长度安全截断字符串，绝不截断多字节字符。"""
    limit = max(1, int(max_bytes))
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    return raw[:limit].decode("utf-8", errors="ignore")


def safe_segment(name: str, *, max_bytes: int = 200, suffix_on_truncate: str = "", naming_mode: str = "portable") -> str:
    """
    路径段清洗（支持 portable / posix 两种模式，均保持 NFC 与 local_key 一致）：
      - portable（默认）：控制字符转 '_'，Windows 非法字符转全角，去掉首尾空格与尾点，规避 Windows 保留名
      - posix：保留 Linux 合法字符（: ? * " < > |、首尾空格、尾点、CON/NUL 等），仅过滤控制字符及 '/'、'\\' 并禁止空段与 '.'/'..'
      - 超长按 UTF-8 字节截断并附加确定性短后缀
    """
    if naming_mode not in NAMING_MODES:
        raise ValueError(f"非法 naming_mode（仅支持 portable / posix）: {naming_mode!r}")
    is_posix = naming_mode == "posix"
    raw = name if isinstance(name, str) else str(name or "")
    if not raw.isascii() and not unicodedata.is_normalized("NFC", raw):
        raw = unicodedata.normalize("NFC", raw)
    s = raw.translate(_POSIX_TRANS) if is_posix else raw.translate(_PORTABLE_TRANS).strip(" ").rstrip(". ")
    if not s or s in (".", ".."):
        s = "_"
    if not is_posix:
        dot_i = s.find(".")
        head = (s[:dot_i] if dot_i >= 0 else s).upper()
        if head in _WIN_RESERVED:
            s = "_" + s

    limit = max(16, int(max_bytes))
    # 单字符最多 4 字节 UTF-8，99% 常规短文件名免调 encode('utf-8')
    if len(s) * 4 <= limit or len(s.encode("utf-8")) <= limit:
        return s

    sfx = str(suffix_on_truncate or "")
    sfx_len = len(sfx.encode("utf-8"))
    body_limit = max(1, limit - sfx_len)
    body = truncate_utf8(s, body_limit)
    body = body if is_posix else body.rstrip(". ")
    res = (body or "_") + sfx
    return "_" if res in ("", ".", "..") else res


def local_key(rel_path: str) -> str:
    """跨平台冲突键：统一 POSIX 斜杠 + NFC + casefold（ASCII 与已归一化字符串走 C 层快路径）。"""
    s = rel_path if isinstance(rel_path, str) else str(rel_path or "")
    if "\\" in s:
        s = s.replace("\\", "/")
    if s.startswith("/") or s.endswith("/"):
        s = s.strip("/")
    if s.isascii():
        return s.lower()
    if not unicodedata.is_normalized("NFC", s):
        s = unicodedata.normalize("NFC", s)
    return s.casefold()


def _id_sort_key(raw_id: str) -> tuple[int, int, str]:
    s = str(raw_id or "")
    if s.isdigit():
        return (0, int(s), s)
    return (1, 0, s)


def _join_rel(parent_rel: str, leaf: str) -> str:
    return f"{parent_rel}/{leaf}" if parent_rel else leaf


def _leaf_name(rel_path: str) -> str:
    s = str(rel_path or "").replace("\\", "/").strip("/")
    return s.rsplit("/", 1)[-1] if s else ""


def _parent_rel(rel_path: str) -> str:
    s = str(rel_path or "").replace("\\", "/").strip("/")
    return s.rsplit("/", 1)[0] if "/" in s else ""


def allocate_dir_paths(
    remote_dirs: Mapping[str, tuple[str, str, tuple[str, ...]]],
    scan_cid: str,
    db_dirs: Mapping[str, Any],
    *,
    reserved_keys: frozenset[str] | set[str] = frozenset(),
    naming_mode: str = "portable",
) -> dict[str, str]:
    """
    为远端目录树分配清洗后的本地相对路径（cid -> local_rel，根目录 scan_cid -> ''）。

    粘性规则：
      - 由浅入深逐层分配；
      - reserved_keys 包含本轮保留在 DB 中不动（如熔断暂缓/冻结目录）的 local_key，新目录自动避让；
      - 同父目录下兄弟目录清洗后撞名时，DB 中已占有该路径段的目录优先保留原名，后来者追加 ' ~{cid后4位}'。
    """
    if naming_mode not in NAMING_MODES:
        raise ValueError(f"非法 naming_mode（仅支持 portable / posix）: {naming_mode!r}")
    is_posix = naming_mode == "posix"
    result: dict[str, str] = {str(scan_cid): ""}
    by_depth: dict[int, list[tuple[str, str, str]]] = {}
    for cid, (pid, name, parts) in remote_dirs.items():
        if cid == scan_cid:
            continue
        depth = len(parts)
        if depth <= 0:
            continue
        by_depth.setdefault(depth, []).append((cid, pid, name))

    for depth in sorted(by_depth):
        by_parent: dict[str, list[tuple[str, str]]] = {}
        for cid, pid, name in by_depth[depth]:
            by_parent.setdefault(pid, []).append((cid, name))

        for pid, children in by_parent.items():
            parent_local = result.get(pid, "")
            used_keys: set[str] = set()

            def _base_seg(c_id: str, d_name: str) -> str:
                return safe_segment(d_name, max_bytes=235, suffix_on_truncate=f"~{c_id[-4:]}", naming_mode=naming_mode)

            def _alt_segs(c_id: str, base: str) -> list[str]:
                cands = [base]
                short_tag = f" ~{c_id[-4:]}"
                b1 = truncate_utf8(base, max(1, 235 - len(short_tag.encode("utf-8"))))
                cands.append(f"{(b1 if is_posix else b1.rstrip('. ')) or '_'}{short_tag}")
                full_tag = f" ~{c_id}"
                b2 = truncate_utf8(base, max(1, 235 - len(full_tag.encode("utf-8"))))
                cands.append(f"{(b2 if is_posix else b2.rstrip('. ')) or '_'}{full_tag}")
                return cands

            # 第一轮：DB 已有同父同云端名的老目录优先保原本地段（粘性）
            pending: list[tuple[str, str, str]] = []
            incumbents: list[tuple[str, str, str, str]] = []
            for cid, dname in children:
                base = _base_seg(cid, dname)
                old_row = db_dirs.get(cid)
                if old_row is not None and str(old_row.parent_cid) == str(pid) and str(old_row.name) == str(dname):
                    old_leaf = _leaf_name(old_row.local_rel)
                    if old_leaf in _alt_segs(cid, base):
                        incumbents.append((cid, dname, base, old_leaf))
                        continue
                pending.append((cid, dname, base))

            for cid, dname, base, old_leaf in sorted(incumbents, key=lambda x: _id_sort_key(x[0])):
                rel = _join_rel(parent_local, old_leaf)
                k = local_key(rel)
                if k not in used_keys and k not in reserved_keys:
                    used_keys.add(k)
                    result[cid] = rel
                else:
                    pending.append((cid, dname, base))

            # 第二轮：新目录或改名/移动目录按 int(cid) 升序确定性分配
            for cid, _dname, base in sorted(pending, key=lambda x: _id_sort_key(x[0])):
                chosen = ""
                for cand in _alt_segs(cid, base):
                    rel = _join_rel(parent_local, cand)
                    k = local_key(rel)
                    if k not in used_keys and k not in reserved_keys:
                        used_keys.add(k)
                        chosen = rel
                        break
                if not chosen:
                    # 极端兜底
                    idx = 2
                    while True:
                        rel = _join_rel(parent_local, f"{base} ~{cid}_{idx}")
                        k = local_key(rel)
                        if k not in used_keys and k not in reserved_keys:
                            used_keys.add(k)
                            chosen = rel
                            break
                        idx += 1
                result[cid] = chosen

    return result


def allocate_file_paths(
    remote_files: Mapping[str, Any],
    dir_local_map: Mapping[str, str],
    db_files: Mapping[str, Any],
    *,
    reserved_keys: frozenset[str] | set[str] = frozenset(),
    naming_mode: str = "portable",
) -> dict[str, str]:
    """
    为远端视频与字幕文件分配确定性本地相对路径（fid -> local_rel）。

    规则：
      - reserved_keys 包含本轮保留在 DB 中不动的行（如冻结/熔断暂缓/关闭字幕保留行）的 local_key，
        新文件与移动文件自动走消歧后缀，绝不覆盖旧受管文件或触发 DB UNIQUE 冲突；
      - 视频：{clean_stem}.strm；同目录同 stem 不同扩展名冲突时后者 -> '{clean_stem} - {ext}.strm'（Emby 多版本友好）；
        同扩展名重名冲突 -> '{clean_stem} - {ext}.{fid后6位}.strm'；
      - 字幕：{clean_stem}{ext}；冲突 -> '{clean_stem}.{fid后6位}{ext}'；
      - 粘性：DB 已有记录且 parent_cid 与云端原名未变时优先保留原本地文件名（含 MOVE_DIR 场景下叶文件名不变）；
      - 其余文件按 int(fid) 升序确定性分配。
    """
    if naming_mode not in NAMING_MODES:
        raise ValueError(f"非法 naming_mode（仅支持 portable / posix）: {naming_mode!r}")
    is_posix = naming_mode == "posix"
    by_parent_local: dict[str, list[Any]] = {}
    for rf in remote_files.values():
        p_local = dir_local_map.get(rf.pid, "")
        by_parent_local.setdefault(p_local, []).append(rf)

    result: dict[str, str] = {}

    for parent_local, files in by_parent_local.items():
        # key -> (owner_fid, owner_kind, owner_ext)
        used: dict[str, tuple[str, str, str]] = {}

        def _candidates(rf: Any) -> tuple[str, list[str]]:
            stem, ext = split_stem_ext(rf.name, preserve_leading=is_posix)
            fid_s = str(rf.fid)
            tail = fid_s[-6:] if len(fid_s) >= 6 else fid_s
            if rf.kind == "video":
                ext_tag = (ext.lstrip(".") or "vid").lower()
                c0 = safe_segment(stem, max_bytes=235, suffix_on_truncate=f"~{tail}", naming_mode=naming_mode) + ".strm"
                c1 = safe_segment(stem, max_bytes=220, suffix_on_truncate=f"~{tail}", naming_mode=naming_mode) + f" - {ext_tag}.strm"
                c2 = safe_segment(stem, max_bytes=205, suffix_on_truncate=f"~{tail}", naming_mode=naming_mode) + f" - {ext_tag}.{tail}.strm"
                c3 = safe_segment(stem, max_bytes=190, naming_mode=naming_mode) + f" - {ext_tag}.{fid_s}.strm"
                return c0, [c0, c1, c2, c3]
            ext_bytes = len(ext.encode("utf-8"))
            max_stem = max(32, 235 - ext_bytes)
            c0 = safe_segment(stem, max_bytes=max_stem, suffix_on_truncate=f"~{tail}", naming_mode=naming_mode) + ext
            c1 = safe_segment(stem, max_bytes=max(32, max_stem - 10), suffix_on_truncate=f"~{tail}", naming_mode=naming_mode) + f".{tail}{ext}"
            c2 = safe_segment(stem, max_bytes=max(32, max_stem - 24), naming_mode=naming_mode) + f".{fid_s}{ext}"
            return c0, [c0, c1, c2]

        incumbents: list[tuple[Any, str, list[str], int]] = []
        pending: list[tuple[Any, list[str]]] = []

        for rf in files:
            c0, cands = _candidates(rf)
            old_row = db_files.get(rf.fid)
            if old_row is not None and old_row.local_rel:
                same_dir = (
                    str(old_row.parent_cid) == str(rf.pid)
                    or local_key(_parent_rel(old_row.local_rel)) == local_key(parent_local)
                )
                old_leaf = _leaf_name(old_row.local_rel)
                if same_dir:
                    if str(old_row.name) == str(rf.name) and old_leaf in cands:
                        prio = 0 if local_key(old_leaf) == local_key(c0) else 1
                        incumbents.append((rf, old_leaf, cands, prio))
                        continue
                    if rf.kind == "video" and local_key(old_leaf) == local_key(c0):
                        incumbents.append((rf, c0, cands, 0))
                        continue
            pending.append((rf, cands))

        # 第一轮：粘性老文件优先保原叶名（主槽位胜者优先于消歧败者）
        for rf, old_leaf, cands, _prio in sorted(incumbents, key=lambda x: (x[3], _id_sort_key(x[0].fid))):
            rel = _join_rel(parent_local, old_leaf)
            k = local_key(rel)
            if k not in used and k not in reserved_keys:
                used[k] = (rf.fid, rf.kind, rf.ext)
                result[rf.fid] = rel
            else:
                pending.append((rf, cands))

        # 第二轮：新文件/改名文件/跨目录移动文件按 fid 升序分配
        for rf, cands in sorted(pending, key=lambda x: _id_sort_key(x[0].fid)):
            chosen = ""
            skip_ext_variant = False
            for idx, leaf in enumerate(cands):
                if idx == 1 and skip_ext_variant:
                    continue
                rel = _join_rel(parent_local, leaf)
                k = local_key(rel)
                if k not in used and k not in reserved_keys:
                    used[k] = (rf.fid, rf.kind, rf.ext)
                    chosen = rel
                    break
                # 若视频在 primary 冲突且占用者是同扩展名视频（或被 DB 保留行占用），跳过 ' - ext.strm' 直接走带 fid 的消歧名
                if idx == 0 and rf.kind == "video":
                    if k in reserved_keys:
                        skip_ext_variant = True
                    elif k in used:
                        _, owner_kind, owner_ext = used[k]
                        if owner_kind == "video" and owner_ext == rf.ext:
                            skip_ext_variant = True
            if not chosen:
                n = 2
                base_leaf = cands[-1]
                b_stem, b_ext = split_stem_ext(base_leaf, preserve_leading=is_posix)
                while True:
                    rel = _join_rel(parent_local, f"{b_stem}_{n}{b_ext}")
                    k = local_key(rel)
                    if k not in used and k not in reserved_keys:
                        used[k] = (rf.fid, rf.kind, rf.ext)
                        chosen = rel
                        break
                    n += 1
            result[rf.fid] = chosen

    return result


__all__ = [
    "normalize_sha1",
    "is_valid_file_pickcode",
    "build_strm_url",
    "encode_strm_bytes",
    "parse_strm_request_path",
    "split_stem_ext",
    "truncate_utf8",
    "safe_segment",
    "local_key",
    "allocate_dir_paths",
    "allocate_file_paths",
]
