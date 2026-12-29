# -*- coding: utf-8 -*-
"""
api115 纯标准库工具函数：路径规范化、ID 去重分块、扩展名提取、115 响应解析与三端字段归一化。
本模块不依赖 p115client，可在任意 Python 3.10+ 环境离线导入。
"""

from __future__ import annotations

import json
import re
import socket
import urllib.error
import urllib.parse
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

# 风控 / 登录失效 / Token 过期 / 目录已存在 的错误文本特征（严格边界与明确语境，避免误伤 fid 或 "does not exist"）
RISK_PAT = re.compile(
    r"操作过于频繁|请求过于频繁|访问过于频繁|频繁|过快|风控|异常操作|安全验证|滑块验证|人机验证|too\s+many\s+requests?|rate\s*limit|\bHTTP\s*(?:405|429)\b|\bcode=(?:405|429)\b|(?:errno|errNo|code)\s*[:=]\s*911\b",
    re.I,
)
LOGIN_PAT = re.compile(
    r"请登录|重新登录|登录过期|登录失效|未登录|\b(?:99|990001|990002)\b|login\s*expired|cookie\s*(?:invalid|expired)",
    re.I,
)
COOKIE_EXPIRED_PAT = LOGIN_PAT
OPEN_TOKEN_EXPIRED_PAT = re.compile(
    r"\b(?:40140120|40140125|40140126|40140116|40140119)\b|unauthorized|access_token\s*(?:invalid|expired|无效|过期)|invalid[_\s-]?token|token[_\s-]?(?:expired|invalid)",
    re.I,
)
DIR_EXISTS_PAT = re.compile(r"目录已存在|文件夹已存在|同名|已存在|\balready\s+exist(?:s|ed)?\b|\b20004\b", re.I)


def iter_export_tree(lines: Iterable[str]) -> Iterator[tuple[int, str]]:
    """解析原生导出的目录树为 (层级, 名称)，根为 0 层；名称里的换行并回原项。"""
    depth, name = -1, ""
    for raw in lines:
        line = raw.removesuffix("\n").removesuffix("\r")
        if depth < 0:
            if not line.startswith("|——"):
                raise ValueError("导出目录树缺少根节点行")
            depth, name = 0, line[3:]
            continue
        level = 0
        while line.startswith("| ", 2 * level):
            level += 1
        if level and line.startswith("|-", 2 * level):
            if level > depth + 1:
                raise ValueError("导出目录树层级跳增，缺少目录行")
            yield depth, name
            depth, name = level, line[2 * level + 2 :]
        elif line:
            name += "\n" + line
    if depth >= 0:
        yield depth, name


def normalize_115_path(path: str) -> str:
    """规范化 115 相对路径：统一斜杠、去首尾斜杠、折叠重复斜杠（'/a//b/' -> 'a/b'）。"""
    cleaned = str(path or "").replace("\\", "/").strip()
    parts = [p.strip() for p in cleaned.split("/") if p.strip()]
    return "/".join(parts)


def dedupe_ids(fids: Iterable[int | str]) -> list[str]:
    """保持顺序去重文件/目录 ID，过滤空值，统一转为 str。"""
    out: list[str] = []
    seen: set[str] = set()
    for raw in fids:
        if raw is None:
            continue
        s = str(raw).strip()
        if not s or s in seen:
            continue
        seen.add(s)
        out.append(s)
    return out


def chunked(items: list[Any], size: int) -> Iterable[list[Any]]:
    step = max(1, int(size))
    for i in range(0, len(items), step):
        yield items[i:i + step]


def parse_int_safe(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def extract_file_ext(name: str) -> str:
    """提取文件扩展名（含点号，如 '.mkv'）；隐藏文件如 '.gitignore' 或无点号返回空串。"""
    base = str(name or "").strip()
    if not base or "." not in base:
        return ""
    stem, _, ext = base.rpartition(".")
    if not stem or not ext:
        return ""
    return f".{ext}"


def extract_dir_cid(resp: Any) -> int | None:
    """兼容提取 fs_makedirs_app / fs_mkdir 返回的目录 cid。"""
    if not isinstance(resp, dict):
        return None
    for key in ("cid", "category_id", "file_id", "id"):
        val = resp.get(key)
        if val is not None and str(val).isdigit() and int(val) > 0:
            return int(val)
    data = resp.get("data")
    if isinstance(data, dict):
        for key in ("cid", "category_id", "file_id", "id"):
            val = data.get(key)
            if val is not None and str(val).isdigit() and int(val) > 0:
                return int(val)
    return None


def resp_error_text(resp: Any) -> str:
    """若 115 响应表示失败，返回 'code=... msg=...'，成功返回空串。兼容 state 为 bool 或 0/1 整数。"""
    if not isinstance(resp, dict):
        return ""
    state = resp.get("state")
    if state is True or state == 1:
        return ""
    code = resp.get("errno")
    if code in (None, "", 0, "0"):
        code = resp.get("errNo")
    if code in (None, "", 0, "0"):
        code = resp.get("code")
    if code in (None, "", 0, "0"):
        code = resp.get("statuscode")
    msg = resp.get("error") or resp.get("message") or resp.get("msg") or resp.get("statusmsg") or ""
    is_false_state = (state is False) or (state == 0) or (state == "0")
    has_err_code = code not in (None, "", 0, "0")
    if is_false_state or has_err_code:
        c_str = "" if code in (None, "") else str(code)
        return f"code={c_str} msg={msg}".strip()
    return ""


def parse_conflict_response(resp: Any) -> tuple[bool, set[str], list[dict]]:
    """兼容解析 fs_move_check_conflict 的返回结构，提取 (是否冲突, 冲突 fid 集合, 冲突明细)。"""
    if not isinstance(resp, dict):
        return False, set(), []

    conflict_items: list[dict] = []
    conflict_fids: set[str] = set()
    explicit_flag = False

    def ingest_items(seq: Any) -> None:
        if not isinstance(seq, list):
            return
        for it in seq:
            if isinstance(it, dict):
                conflict_items.append(it)
                for k in ("fid", "file_id", "move_fid", "src_fid", "id", "cid"):
                    v = it.get(k)
                    if v is not None and str(v).strip():
                        conflict_fids.add(str(v).strip())
                        break
            elif it is not None and str(it).strip():
                conflict_fids.add(str(it).strip())
                conflict_items.append({"id": str(it).strip()})

    data = resp.get("data")
    if isinstance(data, list):
        ingest_items(data)
    elif isinstance(data, dict):
        for flag_key in ("has_conflict", "is_conflict", "conflict", "exists"):
            v = data.get(flag_key)
            if isinstance(v, bool) and v:
                explicit_flag = True
            elif isinstance(v, int) and v > 0:
                explicit_flag = True
        for count_key in ("conflict_count", "count", "total"):
            v = data.get(count_key)
            if isinstance(v, int) and v > 0:
                explicit_flag = True
        for list_key in ("list", "conflicts", "conflict_list", "items", "files", "data"):
            if isinstance(data.get(list_key), list):
                ingest_items(data[list_key])
        if not conflict_items and any(k in data for k in ("fid", "file_id", "move_fid")):
            ingest_items([data])

    for top_list in ("conflicts", "conflict_list", "list"):
        if isinstance(resp.get(top_list), list):
            ingest_items(resp[top_list])
    for top_flag in ("has_conflict", "is_conflict"):
        if resp.get(top_flag) is True:
            explicit_flag = True

    has_conflict = bool(conflict_items or conflict_fids or explicit_flag)
    return has_conflict, conflict_fids, conflict_items


def normalize_115_item(raw: Mapping[str, Any], normalize_attr_fn: Any = None) -> dict[str, Any]:
    """
    统一 OpenAPI / App / App2 / Web 四端文件与目录项字段（纯标准库，零外部依赖），输出：
      {is_dir, id, parent_id, name, size, sha1(40位大写或空), pickcode, mtime}
    """
    normed: dict[str, Any] = {}
    if normalize_attr_fn is not None:
        try:
            normed = dict(normalize_attr_fn(raw, simple=True))
        except Exception:
            normed = {}

    is_dir = normed.get("is_dir")
    if is_dir is None:
        if "fc" in raw and raw["fc"] not in (None, ""):
            is_dir = parse_int_safe(raw["fc"], 1) == 0
        elif "file_category" in raw and raw["file_category"] not in (None, ""):
            is_dir = parse_int_safe(raw["file_category"], 1) == 0
        elif "fid" in raw and "cid" in raw and not raw.get("fid"):
            is_dir = True
        elif "sha" in raw:
            is_dir = not bool(raw.get("sha"))
        elif "sha1" in raw:
            is_dir = not bool(raw.get("sha1"))
        elif "file_sha1" in raw:
            is_dir = not bool(raw.get("file_sha1"))
        elif "file_id" in raw or "category_id" in raw:
            is_dir = "file_id" not in raw or not bool(raw.get("file_id"))
        elif "fid" in raw:
            is_dir = not bool(raw.get("fid"))
        else:
            is_dir = not any(k in raw for k in ("fs", "s", "file_size", "size"))

    if is_dir:
        fid_raw = (
            normed.get("id")
            or raw.get("fid")
            or raw.get("cid")
            or raw.get("file_id")
            or raw.get("category_id")
            or ""
        )
        pid_raw = (
            normed.get("parent_id")
            or raw.get("pid")
            or raw.get("parent_id")
            or "0"
        )
    else:
        fid_raw = (
            normed.get("id")
            or raw.get("fid")
            or raw.get("file_id")
            or raw.get("id")
            or ""
        )
        # 注意 Web 端文件项：cid 是父目录 ID、fid 是文件 ID；App/OpenAPI 端：pid / parent_id 是父目录 ID
        pid_raw = (
            normed.get("parent_id")
            or raw.get("pid")
            or raw.get("parent_id")
            or raw.get("cid")
            or raw.get("category_id")
            or "0"
        )

    fid = str(fid_raw).strip()
    pid = str(pid_raw).strip() or "0"
    # 保留原始文件名（不 .strip()，防止悄悄改写首尾带空格的合法云端文件名）
    raw_name = (
        normed.get("name")
        if normed.get("name") not in (None, "")
        else raw.get("fn")
        if raw.get("fn") not in (None, "")
        else raw.get("n")
        if raw.get("n") not in (None, "")
        else raw.get("file_name")
        if raw.get("file_name") not in (None, "")
        else raw.get("category_name")
        if raw.get("category_name") not in (None, "")
        else raw.get("name")
    )
    name = "" if raw_name is None else str(raw_name)
    size_raw = normed.get("size")
    if size_raw is None:
        size_raw = (
            raw.get("fs")
            if raw.get("fs") is not None
            else raw.get("s")
            if raw.get("s") is not None
            else raw.get("file_size")
            if raw.get("file_size") is not None
            else raw.get("size", 0)
        )
    size = parse_int_safe(size_raw, 0)
    sha1 = str(
        normed.get("sha1")
        or raw.get("sha1")
        or raw.get("sha")
        or raw.get("file_sha1")
        or ""
    ).strip().upper()
    if len(sha1) != 40:
        sha1 = ""
    pickcode = str(
        normed.get("pickcode")
        or raw.get("pc")
        or raw.get("pick_code")
        or raw.get("pickcode")
        or ""
    ).strip()
    mtime = parse_int_safe(
        normed.get("mtime")
        or raw.get("upt")
        or raw.get("te")
        or raw.get("user_ptime")
        or raw.get("ptime")
        or raw.get("tp")
        or raw.get("t")
        or 0
    )
    out: dict[str, Any] = {
        "is_dir": bool(is_dir),
        "id": fid,
        "parent_id": pid,
        "name": name,
        "size": size,
        "sha1": sha1,
        "pickcode": pickcode,
        "mtime": mtime,
        "is_top": 1 if parse_int_safe(raw.get("is_top"), 0) else 0,
    }
    # 仅在原始载荷明确携带星标键时输出 is_star（三态语义：缺失=未知，不伪造为 0）
    star_val: Any = None
    if "is_star" in normed and normed.get("is_star") is not None:
        star_val = normed.get("is_star")
    elif "ism" in raw and raw.get("ism") not in (None, ""):
        star_val = raw.get("ism")
    elif "is_mark" in raw and raw.get("is_mark") not in (None, ""):
        star_val = raw.get("is_mark")
    elif (
        "m" in raw
        and raw.get("m") in (0, 1, "0", "1", True, False)
        and any(k in raw for k in ("pc", "cid", "fid", "n", "te", "star_time"))
    ):
        star_val = raw.get("m")
    if star_val is not None:
        out["is_star"] = 1 if parse_int_safe(star_val, 0) else 0
    st_ts = parse_int_safe(normed.get("star_time") if "star_time" in normed else raw.get("star_time"), 0)
    if st_ts > 0:
        out["star_time"] = st_ts
    return out


def load_ids_from_file(path: Path) -> list[str]:
    """从文本文件（每行一个 ID，忽略 # 注释）或 JSON 数组/对象中读取 ID 列表。"""
    text = Path(path).read_text(encoding="utf-8").strip()
    if not text:
        return []
    if text[0] in ("[", "{"):
        raw = json.loads(text)
        if isinstance(raw, list):
            return dedupe_ids(raw)
        if isinstance(raw, dict):
            for k in ("fids", "ids", "deletes", "cids"):
                if isinstance(raw.get(k), list):
                    return dedupe_ids(raw[k])
        raise ValueError(f"无法从 JSON 文件提取 ID 列表：{path}")
    ids: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        ids.append(line.split()[0])
    return dedupe_ids(ids)


def parse_rename_entries(raw: Any) -> tuple[list[tuple[str, str]], dict[str, str]]:
    """解析改名映射：支持 {fid: new_name}、[[fid, new_name(, old_name)], ...]、[{"fid","new_name","old_name"}]。"""
    pairs: list[tuple[str, str]] = []
    old_names: dict[str, str] = {}
    if isinstance(raw, Mapping):
        for fid, new_name in raw.items():
            pairs.append((str(fid).strip(), str(new_name)))
        return pairs, old_names
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, Mapping):
                fid = str(item.get("fid") or item.get("id") or "").strip()
                new_name = str(item.get("new_name") or item.get("name") or "")
                pairs.append((fid, new_name))
                if item.get("old_name") is not None:
                    old_names[fid] = str(item["old_name"])
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                fid = str(item[0]).strip()
                pairs.append((fid, str(item[1])))
                if len(item) >= 3 and item[2] is not None:
                    old_names[fid] = str(item[2])
            else:
                raise ValueError(f"无法解析改名条目：{item!r}")
        return pairs, old_names
    raise ValueError(f"改名映射格式不支持：{type(raw).__name__}")


_P115_CID_RE = re.compile(r"^\d{1,24}$")


def parse_115_target(raw: str, *, min_cid_digits: int = 1, allow_slash_path: bool = True) -> tuple[str, str]:
    """
    解析 115 目标字符串，返回 (cid, cloud_path)；无法识别则返回 ("", "")：
      - 115 网页链接：https://115.com/storage/allfiles?cid=1234567890123456789&mode=wangpan
      - 115:// 前缀：115:///云下载/待整理 或 115://1234567890123456789
      - 纯数字 CID：1234567890123456789（或 "0" 表示根目录；min_cid_digits 可用于过滤本地短数字目录名）
      - 以 '/' 开头的云端路径（allow_slash_path=True 时）：/Media/电影
    """
    s = str(raw or "").strip()
    if not s:
        return "", ""
    low = s.lower()
    if low.startswith(("http://115.com", "https://115.com", "http://www.115.com", "https://www.115.com")):
        parsed = urllib.parse.urlparse(s)
        qs = urllib.parse.parse_qs(parsed.query)
        cid = str((qs.get("cid") or [""])[0]).strip()
        if cid.isdigit():
            return cid, ""
        return "", ""
    if low.startswith("115://"):
        body = s[6:].strip()
        if body.isdigit():
            return body, ""
        return "", "/" + body.lstrip("/")
    if _P115_CID_RE.match(s) and len(s) >= max(1, int(min_cid_digits)):
        return s, ""
    if allow_slash_path and s.startswith("/"):
        return "", "/" + normalize_115_path(s)
    return "", ""


def is_timeout_error(exc: BaseException) -> bool:
    """判断异常是否为网络超时（含 URLError 包裹的 socket.timeout / TimeoutError）。"""
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    if isinstance(exc, urllib.error.URLError) and isinstance(getattr(exc, "reason", None), (TimeoutError, socket.timeout)):
        return True
    return "timed out" in str(exc).lower()


def verify_resp_cid(resp: Any, expected_cid: int | str, op_name: str = "fs_files") -> None:
    """
    核验 115 列目录接口返回的 path 末节点 cid 与请求的 cid 一致。
    115 在请求不存在/已删除的 cid 时，会静默返回 state=true 且回退到根目录(cid=0)；
    不校验会导致递归平铺误扫整个网盘或向已删目录移动产生悬空节点。
    """
    exp = str(expected_cid or "0").strip()
    if exp in ("", "0") or not isinstance(resp, Mapping):
        return
    raw_path = resp.get("path")
    if not isinstance(raw_path, list) or not raw_path:
        # 仅当接口明确带回 cid 字段且不符时也拦截
        ret_cid = resp.get("cid")
        if ret_cid not in (None, "") and str(ret_cid).strip() != exp:
            raise FileNotFoundError(
                f"115 目录 cid={exp} 不存在或已被删除（{op_name} 返回 cid={ret_cid}），已中止以防误扫其他目录"
            )
        return
    last_cid = "0"
    for node in raw_path:
        if isinstance(node, Mapping):
            ncid = str(node.get("cid") or node.get("id") or node.get("file_id") or "").strip()
            if ncid:
                last_cid = ncid
    if last_cid != exp:
        raise FileNotFoundError(
            f"115 目录 cid={exp} 不存在或已被删除（{op_name} 回退返回了 cid={last_cid}），已中止以防误扫整个网盘"
        )


