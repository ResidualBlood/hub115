# -*- coding: utf-8 -*-
"""
多存储通用备份端点模型（EndpointSpec）与宿主机安全目录浏览服务（LocalBrowseService）：
  - 统一抽象 Google Drive ("gdrive")、115 网盘 ("115")、本机目录 ("local") 三类端点，
    支持任意「源 → 目标」全矩阵组合，并 100% 向后兼容旧版 GD → 115 备份规则与任务；
  - 本机目录浏览允许自由浏览宿主机目录，但通过 realpath 强屏障自动屏蔽 /proc、/sys、/dev、/etc、
    /boot、/run 以及 hub115 自身的 config/db/secrets/cookie 目录，杜绝凭据外泄或误覆写。
"""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Optional

from ..core.config import HubConfig

ENDPOINT_KINDS: tuple[str, ...] = ("gdrive", "115", "local", "smb", "sftp")
ENDPOINT_LABELS: dict[str, str] = {
    "gdrive": "Google Drive",
    "115": "115 主账号",
    "local": "本机目录",
    "smb": "SMB",
    "sftp": "SFTP",
}

_LINUX_BLOCKED_EXACT: frozenset[str] = frozenset(
    {
        "/proc",
        "/sys",
        "/dev",
        "/etc",
        "/boot",
        "/run",
        "/var/run",
        "/lost+found",
    }
)


class LocalBrowseError(RuntimeError):
    status: int = 400

    def __init__(self, msg: str, *, status: int = 400):
        super().__init__(msg)
        self.status = int(status)


def normalize_endpoint(
    raw: Optional[Mapping[str, Any]],
    *,
    role: str = "src",
    default_kind: str = "gdrive",
) -> dict[str, Any]:
    """将任意端点字典规范化为统一结构。"""
    src = dict(raw) if isinstance(raw, Mapping) else {}
    kind = str(src.get("kind") or default_kind).strip().lower()
    if kind not in ENDPOINT_KINDS:
        raise ValueError(f"不支持的{('源' if role == 'src' else '目标')}存储类型: {kind!r}")

    drive_id = int(src.get("drive_id") or 0) if kind == "gdrive" else 0
    account_id = int(src.get("account_id") or 0) if kind == "115" else 0
    account_name = str(src.get("account_name") or "").strip() if account_id > 0 else ""
    mount_id = int(src.get("mount_id") or 0) if kind in ("local", "smb", "sftp") else 0
    mount_name = str(src.get("mount_name") or "").strip() if mount_id > 0 else ""
    drive_name = str(src.get("drive_name") or "").strip()
    if not drive_name:
        drive_name = account_name or mount_name or ENDPOINT_LABELS.get(kind, kind)

    ep_id = str(src.get("id") or "").strip()
    ep_path = str(src.get("path") or "").strip()
    corpus = str(src.get("corpus") or "").strip().lower()
    shared_drive_id = str(src.get("shared_drive_id") or "").strip()

    if kind == "gdrive":
        if drive_id <= 0:
            raise ValueError(f"请选择有效的 Google Drive 账号作为{('源' if role == 'src' else '目标')}存储")
        if not ep_id:
            ep_id = "root"
        if not corpus:
            corpus = "shared_drive" if shared_drive_id else "my_drive"
        if not ep_path:
            ep_path = "/我的云端硬盘" if ep_id == "root" else f"/{ep_id}"
    elif kind == "115":
        if not ep_id:
            ep_id = "0"
        if not ep_id.isdigit():
            raise ValueError(f"115 目录 CID 非法: {ep_id!r}")
        if not ep_path:
            ep_path = "/根目录" if ep_id == "0" else f"cid:{ep_id}"
        corpus = ""
        shared_drive_id = ""
    elif kind in ("smb", "sftp") or (kind == "local" and mount_id > 0):
        if mount_id <= 0:
            raise ValueError(f"请选择已挂载的 {ENDPOINT_LABELS.get(kind, kind)} 存储作为{('源' if role == 'src' else '目标')}存储")
        raw_rel = (ep_path or ep_id).replace("\\", "/")
        parts: list[str] = []
        for seg in raw_rel.split("/"):
            seg = seg.strip()
            if not seg or seg == ".":
                continue
            if seg == "..":
                raise ValueError("挂载目录路径不允许包含 '..'")
            parts.append(seg)
        rel_norm = "/".join(parts)
        ep_id = rel_norm
        ep_path = f"/{rel_norm}" if rel_norm else "/"
        corpus = ""
        shared_drive_id = ""
    elif kind == "local":
        raw_p = ep_path or ep_id
        if not raw_p:
            raise ValueError(f"请选择本机{('源' if role == 'src' else '目标')}目录路径")
        p_norm = os.path.normpath(os.path.abspath(os.path.expanduser(raw_p)))
        ep_id = p_norm
        ep_path = p_norm
        corpus = ""
        shared_drive_id = ""

    return {
        "kind": kind,
        "drive_id": drive_id,
        "drive_name": drive_name,
        "account_id": account_id,
        "account_name": account_name,
        "mount_id": mount_id,
        "mount_name": mount_name,
        "id": ep_id,
        "path": ep_path,
        "corpus": corpus,
        "shared_drive_id": shared_drive_id,
    }


def extract_rule_endpoints(rule: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """从备份规则记录（兼容旧版无 src_endpoint/dst_endpoint）还原统一源/目标端点。"""
    opts = rule.get("options") if isinstance(rule.get("options"), Mapping) else {}
    src_ep_raw = rule.get("src_endpoint") or opts.get("src_endpoint")
    dst_ep_raw = rule.get("dst_endpoint") or opts.get("dst_endpoint")

    if isinstance(src_ep_raw, Mapping) and src_ep_raw.get("kind"):
        src_ep = normalize_endpoint(src_ep_raw, role="src")
    else:
        src_list = rule.get("src") if isinstance(rule.get("src"), list) else []
        first_src = src_list[0] if (src_list and isinstance(src_list[0], Mapping)) else {}
        src_ep = {
            "kind": "gdrive",
            "drive_id": int(rule.get("drive_id") or 0),
            "drive_name": str(rule.get("drive_name") or "Google Drive"),
            "id": str(first_src.get("id") or "root"),
            "path": str(rule.get("src_path") or first_src.get("name") or "/我的云端硬盘"),
            "corpus": str(first_src.get("corpus") or "my_drive"),
            "shared_drive_id": str(first_src.get("shared_drive_id") or ""),
        }

    if isinstance(dst_ep_raw, Mapping) and dst_ep_raw.get("kind"):
        dst_ep = normalize_endpoint(dst_ep_raw, role="dst", default_kind="115")
    else:
        dst_cid = str(rule.get("dst_cid") or "0").strip() or "0"
        dst_ep = {
            "kind": "115",
            "drive_id": 0,
            "drive_name": "115 主账号",
            "id": dst_cid,
            "path": str(rule.get("dst_path") or ("/根目录" if dst_cid == "0" else f"cid:{dst_cid}")),
            "corpus": "",
            "shared_drive_id": "",
        }
    return src_ep, dst_ep


def extract_job_endpoints(job: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """从 rapid_jobs 任务记录还原源/目标端点（100% 向后兼容旧任务）。"""
    return extract_rule_endpoints(job)


def validate_endpoint_pair(src_ep: Mapping[str, Any], dst_ep: Mapping[str, Any]) -> None:
    """防止将同一目录互为源与目标造成死循环或自我删除。"""
    sk = str(src_ep.get("kind") or "")
    dk = str(dst_ep.get("kind") or "")
    if sk != dk:
        return
    if sk == "115" and int(src_ep.get("account_id") or 0) == int(dst_ep.get("account_id") or 0) and str(src_ep.get("id")) == str(dst_ep.get("id")):
        raise ValueError("源目录与目标目录不能是同一 115 账号下的同一个目录")
    if sk == "gdrive" and int(src_ep.get("drive_id") or 0) == int(dst_ep.get("drive_id") or 0) and str(src_ep.get("id")) == str(dst_ep.get("id")):
        raise ValueError("源目录与目标目录不能是同一个 Google Drive 目录")
    if sk == "local":
        sm = int(src_ep.get("mount_id") or 0)
        dm = int(dst_ep.get("mount_id") or 0)
        if sm > 0 or dm > 0:
            if sm > 0 and sm == dm:
                sr = str(src_ep.get("id") or "").strip("/")
                dr = str(dst_ep.get("id") or "").strip("/")
                if sr == dr:
                    raise ValueError("挂载存储的源目录与目标目录不能相同")
                if not sr or dr.startswith(sr + "/") or (not dr) or sr.startswith(dr + "/"):
                    raise ValueError("挂载存储的源目录与目标目录不能互为上下级嵌套关系，防止递归拷贝")
            return
        sp = os.path.realpath(str(src_ep.get("path") or ""))
        dp = os.path.realpath(str(dst_ep.get("path") or ""))
        if sp == dp:
            raise ValueError("本机源目录与目标目录不能相同")
        sep = os.sep
        if dp.startswith(sp.rstrip(sep) + sep) or sp.startswith(dp.rstrip(sep) + sep):
            raise ValueError("本机源目录与目标目录不能互为上下级嵌套关系，防止递归拷贝")
    if sk in ("smb", "sftp") and int(src_ep.get("mount_id") or 0) == int(dst_ep.get("mount_id") or 0):
        sr = str(src_ep.get("id") or "").strip("/")
        dr = str(dst_ep.get("id") or "").strip("/")
        if sr == dr:
            raise ValueError(f"{ENDPOINT_LABELS.get(sk, sk)} 源目录与目标目录不能相同")
        if not sr or dr.startswith(sr + "/") or (not dr) or sr.startswith(dr + "/"):
            raise ValueError(f"{ENDPOINT_LABELS.get(sk, sk)} 源目录与目标目录不能互为上下级嵌套关系，防止递归拷贝")


class LocalBrowseService:
    """宿主机安全本机目录浏览与校验服务（屏蔽系统虚拟目录与 hub115 自身凭据/配置目录）。"""

    def __init__(self, cfg_getter: Callable[[], HubConfig]):
        self._cfg_getter = cfg_getter

    def _protected_paths(self) -> tuple[list[str], list[str]]:
        """返回 (递归拦截目录列表, 精确拦截路径列表)：
        - 递归拦截：Linux 系统敏感目录，以及独立存放数据库 / Vault 密钥的专用子目录（如 data/、secrets/）；
        - 精确拦截：config.json / cookie / vault.key 所在直接目录与敏感文件本身，
          既防止将配置目录本身直接挂成存储泄露凭据，又不误伤同级媒体/备份子目录（如 /data/media 或 tmp/src）。
        """
        recursive: list[str] = []
        exact: list[str] = []
        if os.name != "nt":
            recursive.extend(_LINUX_BLOCKED_EXACT)
        try:
            cfg = self._cfg_getter()
            cfg_dir = ""
            cfg_p = getattr(cfg, "config_path", None)
            if cfg_p:
                cfg_rp = os.path.realpath(str(cfg_p))
                if cfg_rp and cfg_rp not in exact:
                    exact.append(cfg_rp)
                cfg_dir = os.path.realpath(str(Path(str(cfg_p)).parent))
                if cfg_dir and cfg_dir != os.sep and cfg_dir not in exact:
                    exact.append(cfg_dir)

            for raw_f in (
                getattr(getattr(cfg, "account", None), "cookie_path", None),
                getattr(getattr(cfg, "account", None), "auth_cookie_path", None),
            ):
                if not raw_f or isinstance(raw_f, bool):
                    continue
                try:
                    frp = os.path.realpath(str(raw_f))
                    if frp and frp not in exact:
                        exact.append(frp)
                    pdir = os.path.realpath(str(Path(str(raw_f)).parent))
                    if pdir and pdir != os.sep and pdir not in exact:
                        exact.append(pdir)
                except Exception:
                    continue

            for raw_d in (
                getattr(cfg, "db_path", None),
                getattr(getattr(cfg, "proxy", None), "vault_key_path", None),
            ):
                if not raw_d or isinstance(raw_d, bool):
                    continue
                try:
                    frp = os.path.realpath(str(raw_d))
                    if frp and frp not in exact:
                        exact.append(frp)
                    pdir = os.path.realpath(str(Path(str(raw_d)).parent))
                    if not pdir or pdir == os.sep:
                        continue
                    same_as_cfg = (pdir.casefold() == cfg_dir.casefold()) if os.name == "nt" else (pdir == cfg_dir)
                    if cfg_dir and not same_as_cfg:
                        if pdir not in recursive:
                            recursive.append(pdir)
                    elif pdir not in exact:
                        exact.append(pdir)
                except Exception:
                    continue
        except Exception:
            pass
        return recursive, exact

    def _protected_roots(self) -> list[str]:
        recursive, exact = self._protected_paths()
        out = list(recursive)
        for p in exact:
            if p not in out:
                out.append(p)
        return out

    def is_blocked(self, path_str: str) -> tuple[bool, str]:
        raw = str(path_str or "").strip()
        if not raw:
            return True, "路径不能为空"
        try:
            rp = os.path.realpath(os.path.abspath(os.path.expanduser(raw)))
        except OSError as exc:
            return True, f"无效路径: {exc}"
        if os.name != "nt":
            if rp == "/":
                return False, ""
            for b in _LINUX_BLOCKED_EXACT:
                if rp == b or rp.startswith(b + "/"):
                    return True, f"系统受保护目录禁止直接作为备份源或目标: {b}"
        recursive, exact = self._protected_paths()
        sep = os.sep
        for prot in recursive:
            if os.name != "nt" and prot in _LINUX_BLOCKED_EXACT:
                continue
            if os.name == "nt":
                rp_c, pr_c = rp.casefold(), prot.casefold()
                if rp_c == pr_c or rp_c.startswith(pr_c.rstrip(sep) + sep):
                    return True, f"hub115 自身数据与凭据目录受安全保护: {prot}"
            else:
                if rp == prot or rp.startswith(prot.rstrip(sep) + sep):
                    return True, f"hub115 自身数据与凭据目录受安全保护: {prot}"
        for ex in exact:
            hit = (rp.casefold() == ex.casefold()) if os.name == "nt" else (rp == ex)
            if hit:
                return True, f"hub115 自身配置与凭据路径受安全保护: {ex}"
        return False, ""

    def assert_allowed_path(self, path_str: str, *, must_exist: bool = False, role: str = "src") -> str:
        raw = str(path_str or "").strip()
        if not raw:
            raise LocalBrowseError("本机目录路径不能为空")
        abs_p = os.path.normpath(os.path.abspath(os.path.expanduser(raw)))
        if os.name != "nt" and abs_p == "/":
            raise LocalBrowseError("安全保护：禁止将宿主机根目录 `/` 直接设为备份源或目标，请选择具体子目录（如 /mnt、/data 等）")
        blocked, why = self.is_blocked(abs_p)
        if blocked:
            raise LocalBrowseError(why, status=403)
        p = Path(abs_p)
        if must_exist:
            if not p.exists():
                raise LocalBrowseError(f"本机{('源' if role == 'src' else '目标')}目录不存在: {abs_p}", status=404)
            if not p.is_dir():
                raise LocalBrowseError(f"目标路径不是目录: {abs_p}", status=400)
        elif p.exists() and not p.is_dir():
            raise LocalBrowseError(f"目标路径已存在且不是目录: {abs_p}", status=400)
        return abs_p

    def quick_roots(self) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        if os.name == "nt":
            for drv in "CDEFGHIJKLMNOPQRSTUVWXYZ":
                dp = f"{drv}:\\"
                if os.path.isdir(dp):
                    out.append({"name": f"{drv}:", "path": dp})
            return out
        for cand, label in (
            ("/", "根目录 /"),
            ("/mnt", "/mnt"),
            ("/data", "/data"),
            ("/media", "/media"),
            ("/opt", "/opt"),
            ("/home", "/home"),
            ("/root", "/root"),
        ):
            if os.path.isdir(cand):
                out.append({"name": label, "path": cand})
        return out

    def list_dir(self, path_str: str = "", *, dirs_only: bool = True) -> dict[str, Any]:
        raw = str(path_str or "").strip()
        if not raw:
            if os.name == "nt":
                qrs = self.quick_roots()
                raw = qrs[0]["path"] if qrs else "C:\\"
            else:
                raw = "/mnt" if os.path.isdir("/mnt") else "/"
        abs_p = os.path.normpath(os.path.abspath(os.path.expanduser(raw)))
        if os.name != "nt" and abs_p != "/":
            blocked, why = self.is_blocked(abs_p)
            if blocked:
                raise LocalBrowseError(why, status=403)
        p = Path(abs_p)
        if not p.exists() or not p.is_dir():
            raise LocalBrowseError(f"目录不存在或不可访问: {abs_p}", status=404)

        items: list[dict[str, Any]] = []
        try:
            with os.scandir(abs_p) as it:
                for entry in it:
                    try:
                        is_d = entry.is_dir(follow_symlinks=True)
                    except OSError:
                        continue
                    if dirs_only and not is_d:
                        continue
                    ep = os.path.normpath(entry.path)
                    if is_d:
                        blk, _ = self.is_blocked(ep)
                        if blk:
                            continue
                    try:
                        st = entry.stat(follow_symlinks=True)
                        sz = 0 if is_d else int(st.st_size)
                        mt = int(st.st_mtime)
                    except OSError:
                        sz, mt = 0, 0
                    items.append(
                        {
                            "name": entry.name,
                            "path": ep,
                            "is_dir": is_d,
                            "size": sz,
                            "mtime": mt,
                        }
                    )
        except PermissionError as exc:
            raise LocalBrowseError(f"无权限访问目录 {abs_p}: {exc}", status=403) from exc
        except OSError as exc:
            raise LocalBrowseError(f"读取目录失败 {abs_p}: {exc}", status=400) from exc

        items.sort(key=lambda x: (0 if x["is_dir"] else 1, str(x["name"]).casefold()))
        parent_p = str(p.parent) if p.parent != p else ""
        # 构建面包屑
        crumbs: list[dict[str, str]] = []
        cur = p
        chain: list[Path] = []
        while True:
            chain.append(cur)
            if cur.parent == cur:
                break
            cur = cur.parent
        for node in reversed(chain):
            nm = node.name or str(node)
            crumbs.append({"name": nm, "path": str(node)})

        return {
            "path": abs_p,
            "parent": parent_p,
            "crumbs": crumbs,
            "quick_roots": self.quick_roots(),
            "items": items[:500],
            "total": len(items),
            "truncated": len(items) > 500,
        }

    def mkdir(self, parent_path: str, name: str) -> dict[str, Any]:
        clean_name = str(name or "").strip()
        if not clean_name or "/" in clean_name or "\\" in clean_name or clean_name in (".", ".."):
            raise LocalBrowseError("新建文件夹名称非法")
        parent = self.assert_allowed_path(parent_path, must_exist=True, role="dst")
        target = os.path.normpath(os.path.join(parent, clean_name))
        blocked, why = self.is_blocked(target)
        if blocked:
            raise LocalBrowseError(why, status=403)
        try:
            os.makedirs(target, exist_ok=False)
        except FileExistsError as exc:
            raise LocalBrowseError(f"目录已存在: {clean_name}", status=409) from exc
        except OSError as exc:
            raise LocalBrowseError(f"创建目录失败: {exc}", status=400) from exc
        return {"name": clean_name, "path": target}


__all__ = [
    "ENDPOINT_KINDS",
    "ENDPOINT_LABELS",
    "LocalBrowseError",
    "normalize_endpoint",
    "extract_rule_endpoints",
    "extract_job_endpoints",
    "validate_endpoint_pair",
    "LocalBrowseService",
]
