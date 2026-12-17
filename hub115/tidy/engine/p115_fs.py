# -*- coding: utf-8 -*-
"""
Media Tidy 115 虚拟文件系统（P115FS）与零下载 SHA-1 提供器（P115Sha1Provider）。

通用的目录树导出器（P115TreeLoader）、快照持久化（P115TreeSnapshot）、DirNode 与路径构造
已统一上收至独立总库 115_api (api115.tree)，本模块直接导入并重导出以保持兼容。
"""

from __future__ import annotations

import os
from collections import defaultdict
from typing import Any, Iterable, Iterator, Optional

from api115.tree import (
    VROOT,
    DirNode,
    P115TreeLoader,
    P115TreeSnapshot,
    _build_paths_from_nodes,
    _escape_seg as _api_escape_seg,
    make_vpath as _api_make_vpath,
)

from .mediafs import VirtualFile
from .parser import parse_nfo_text_ids, sort_nfo_paths

_WIN_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


def _escape_seg(seg: str) -> str:
    s = _api_escape_seg(seg)
    if os.name == "nt" and s:
        # Windows os.path.abspath 会吞掉末尾点/空格并改写保留设备名，在此转义仅作虚拟路径键，云端原名保留在节点属性中
        tail = []
        while s and s[-1] in (".", " "):
            tail.append("．" if s[-1] == "." else "　")
            s = s[:-1]
        if tail:
            s = s + "".join(reversed(tail))
        stem = s.split(".", 1)[0].upper()
        if stem in _WIN_RESERVED:
            s = "＿" + s
    return s


def make_vpath(parts: list[str]) -> str:
    if os.name != "nt":
        return _api_make_vpath(parts)
    safe = [_escape_seg(p) for p in parts if p]
    return os.path.join(VROOT, *safe) if safe else VROOT


def _norm_key(p: str) -> str:
    return os.path.normcase(os.path.abspath(p))


class P115FS:
    """
    基于 P115TreeSnapshot 构建的纯内存 MediaFS 适配器：
      - 支持标准 walk(topdown=True) 与原地裁剪 dnames[:]；
      - 映射每个 115 路径到 VROOT 下的虚拟原生路径；
      - prepare_destinations 仅对 out_dirs 中已存在的目标作品目录按需拉取现有文件，供去重与碰撞防护。
    """

    kind: str = "p115"

    def __init__(
        self,
        snapshot: P115TreeSnapshot,
        api_client: Any = None,
        logger: Any = None,
    ):
        self.snapshot = snapshot
        self.api = api_client
        self.logger = logger

        self.scan_vroot = make_vpath(snapshot.scan_path.split("/") if snapshot.scan_path else [])
        self.out_vroot = make_vpath(snapshot.out_path.split("/") if snapshot.out_path else [])

        # 扫描树索引（按 normcase 绝对虚拟路径索引）
        self._dir_nodes: dict[str, DirNode] = {}
        self._dir_by_cid: dict[str, DirNode] = {}
        self._out_dir_by_cid: dict[str, DirNode] = {}
        self._children_dirs: dict[str, list[tuple[str, str]]] = defaultdict(list)  # parent_nk -> [(name, child_vpath)]
        self._children_files: dict[str, list[VirtualFile]] = defaultdict(list)     # parent_nk -> [VirtualFile]
        self._file_by_vpath: dict[str, VirtualFile] = {}
        self._file_by_fid: dict[str, VirtualFile] = {}

        # 输出库已存在目录索引（含扫描树内目录 + out_dirs）
        self._out_dir_by_vpath: dict[str, DirNode] = {}
        self._loaded_dst_cids: set[str] = set()

        # 按需读取的 NFO 文本缓存（仅 --p115-read-nfo 时由主线程串行填充）
        self._nfo_text_cache: dict[str, str] = {}

        self._build_memory_indexes()

    def _log(self, msg: str) -> None:
        if self.logger:
            self.logger(msg)

    def _register_dir(self, d: dict[str, str], target_scan: bool) -> None:
        cid = str(d.get("cid") or "").strip()
        pid = str(d.get("pid") or "0").strip()
        nm = str(d.get("name") or "").strip()
        cpath = str(d.get("path") or "").strip("/")
        # 优先按 parent_cid 拼接单段转义名，防止目录名本身含 '/' 导致虚拟路径错层
        parent_dn = self._dir_by_cid.get(pid) or self._out_dir_by_cid.get(pid)
        if parent_dn is not None and nm and cid != self.snapshot.scan_cid and cid != self.snapshot.out_cid:
            vp = os.path.join(parent_dn.vpath, _escape_seg(nm))
        else:
            parts = [p for p in cpath.split("/") if p]
            vp = make_vpath(parts)
        nk = _norm_key(vp)
        node = DirNode(cid=cid, parent_cid=pid, name=nm, cloud_path=cpath, vpath=vp)
        self._out_dir_by_vpath[nk] = node
        if cid:
            self._out_dir_by_cid[cid] = node
        if target_scan:
            self._dir_nodes[nk] = node
            if cid:
                self._dir_by_cid[cid] = node

    def _register_file(self, f: dict[str, Any], add_to_scan_walk: bool = True) -> None:
        fid = str(f.get("fid") or "").strip()
        pid = str(f.get("pid") or "").strip()
        # 保留原始文件名（不 .strip()，防止改写首尾带空格的合法文件名）
        nm = "" if f.get("name") is None else str(f.get("name"))
        cpath = str(f.get("path") or "").strip("/")
        # 严格按 parent_cid 定位父目录再拼接转义后的文件名，彻底避免 115 文件名含 '/' 被切成假子目录而漏扫
        parent_dn = self._dir_by_cid.get(pid) or self._out_dir_by_cid.get(pid)
        if parent_dn is not None and nm:
            vp = os.path.join(parent_dn.vpath, _escape_seg(nm))
        elif nm and cpath.endswith(nm):
            parent_cpath = cpath[:-len(nm)].rstrip("/")
            p_parts = [p for p in parent_cpath.split("/") if p]
            vp = os.path.join(make_vpath(p_parts), _escape_seg(nm))
        else:
            parts = [p for p in cpath.split("/") if p]
            if not parts:
                return
            vp = make_vpath(parts)
        nk = _norm_key(vp)
        # 115 允许同一目录下存在多个同名文件（不同 fid）：
        # 若该虚拟路径已被另一个 fid 占用，自动附加 __fid{fid} 区分虚拟路径，但 VirtualFile.name 仍保持云端真实原名，
        # 防止去重/洗版把两个同名文件合并成同一个 fid 导致误删保留件。
        existing_vf = self._file_by_vpath.get(nk)
        if existing_vf is not None and fid and existing_vf.fid and existing_vf.fid != fid:
            parent_dir = os.path.dirname(vp)
            base_seg = os.path.basename(vp)
            stem, ext = os.path.splitext(base_seg)
            safe_fid = "".join(c for c in fid if c.isalnum()) or "dup"
            vp = os.path.join(parent_dir, f"{stem}__fid{safe_fid}{ext}" if (stem and ext) else f"{base_seg}__fid{safe_fid}")
            nk = _norm_key(vp)
        vf = VirtualFile(
            path=vp,
            name=nm,
            size=int(f.get("size") or 0),
            mtime=int(f.get("mtime") or 0),
            fid=fid,
            parent_cid=pid,
            sha1=str(f.get("sha1") or "").strip().upper(),
            pickcode=str(f.get("pickcode") or "").strip(),
        )
        self._file_by_vpath[nk] = vf
        if fid:
            self._file_by_fid[fid] = vf
        if add_to_scan_walk:
            parent_vp = os.path.dirname(vp)
            self._children_files[_norm_key(parent_vp)].append(vf)

    def _build_memory_indexes(self) -> None:
        # 注册扫描根（按目录深度由浅入深注册，确保子目录总能先找到 parent_dn）
        if self.snapshot.scan_cid:
            s_parts = [p for p in self.snapshot.scan_path.split("/") if p]
            s_name = s_parts[-1] if s_parts else ""
            self._register_dir(
                {"cid": self.snapshot.scan_cid, "pid": "0", "name": s_name, "path": self.snapshot.scan_path},
                target_scan=True,
            )
        if self.snapshot.out_cid and self.snapshot.out_cid != self.snapshot.scan_cid:
            o_parts = [p for p in self.snapshot.out_path.split("/") if p]
            o_name = o_parts[-1] if o_parts else ""
            self._register_dir(
                {"cid": self.snapshot.out_cid, "pid": "0", "name": o_name, "path": self.snapshot.out_path},
                target_scan=False,
            )
        for d in sorted(self.snapshot.dirs, key=lambda x: str(x.get("path") or "").count("/")):
            self._register_dir(d, target_scan=True)
        for d in sorted(self.snapshot.out_dirs, key=lambda x: str(x.get("path") or "").count("/")):
            self._register_dir(d, target_scan=False)

        # 建立父目录 -> 直接子目录邻接表（只连扫描树内节点）
        seen_edge: set[tuple[str, str]] = set()
        for nk, dn in self._dir_nodes.items():
            if nk == _norm_key(self.scan_vroot):
                continue
            parent_vp = os.path.dirname(dn.vpath)
            pnk = _norm_key(parent_vp)
            edge = (pnk, nk)
            if edge not in seen_edge:
                seen_edge.add(edge)
                self._children_dirs[pnk].append((os.path.basename(dn.vpath), dn.vpath))

        for f in self.snapshot.files:
            self._register_file(f, add_to_scan_walk=True)

        # 加载快照中已缓存的目标目录文件列表
        for dst_cid, flist in (self.snapshot.dst_listings or {}).items():
            self._loaded_dst_cids.add(str(dst_cid))
            for f in flist:
                self._register_file(f, add_to_scan_walk=False)

        # 预填输出库已存在目录到 API 客户端的 dir_cache（使已存在目标目录 0 次 mkdir）
        if self.api is not None:
            self._seed_api_dir_cache()

    def _seed_api_dir_cache(self) -> None:
        out_prefix = self.snapshot.out_path.strip("/")
        rel_map: dict[str, str] = {}
        for dn in self._out_dir_by_vpath.values():
            if not dn.cid:
                continue
            cp = dn.cloud_path.strip("/")
            if not out_prefix:
                if cp:
                    rel_map[cp] = dn.cid
            elif cp.startswith(out_prefix + "/"):
                rel_map[cp[len(out_prefix) + 1:]] = dn.cid
        if rel_map:
            self.api.seed_dir_cache(self.snapshot.out_cid, rel_map)

    # ---------------------------------------------------------------- MediaFS 接口实现

    def walk(self, root: str) -> Iterator[tuple[str, list[str], list[str]]]:
        abs_root = os.path.abspath(root)
        stack = [abs_root]
        while stack:
            cur = stack.pop()
            cnk = _norm_key(cur)
            child_dirs = sorted(self._children_dirs.get(cnk, []), key=lambda x: x[0])
            child_files = sorted(self._children_files.get(cnk, []), key=lambda x: x.name)
            dnames = [nm for nm, _ in child_dirs]
            fnames = [os.path.basename(vf.path) for vf in child_files]
            yield cur, dnames, fnames
            # 支持调用方原地裁剪 dnames[:]
            kept = set(dnames)
            for nm, cpath in reversed(child_dirs):
                if nm in kept:
                    stack.append(cpath)

    def getsize(self, path: str) -> int:
        vf = self._file_by_vpath.get(_norm_key(path))
        return vf.size if vf is not None else 0

    def exists(self, path: str) -> bool:
        nk = _norm_key(path)
        return (nk in self._file_by_vpath) or (nk in self._out_dir_by_vpath)

    def stat_sig(self, path: str) -> tuple[int, int]:
        vf = self._file_by_vpath.get(_norm_key(path))
        if vf is not None:
            return vf.size, vf.mtime
        return 0, 0

    def node(self, path: str) -> Optional[VirtualFile]:
        return self._file_by_vpath.get(_norm_key(path))

    def dir_node(self, path: str) -> Optional[DirNode]:
        return self._out_dir_by_vpath.get(_norm_key(path))

    def scan_dir_node(self, path: str) -> Optional[DirNode]:
        return self._dir_nodes.get(_norm_key(path))

    def all_scan_dirs(self) -> list[DirNode]:
        return list(self._dir_nodes.values())

    def all_out_dirs(self) -> list[DirNode]:
        return list(self._out_dir_by_vpath.values())

    def vpath_to_rel(self, vpath: str, base_vroot: str) -> str:
        rel = os.path.relpath(os.path.abspath(vpath), os.path.abspath(base_vroot))
        if rel in (".", ""):
            return ""
        return rel.replace("\\", "/").strip("/")

    def read_nfo_ids(
        self, nfo_paths: list[str]
    ) -> tuple[Optional[str], Optional[int], Optional[int], Optional[int]]:
        if not self._nfo_text_cache or not nfo_paths:
            return None, None, None, None
        imdb = tmdb = douban = tvdb = None
        for p in sort_nfo_paths(nfo_paths):
            txt = self._nfo_text_cache.get(_norm_key(p))
            if not txt:
                continue
            i2, t2, d2, tv2 = parse_nfo_text_ids(txt)
            imdb = imdb or i2
            tmdb = tmdb or t2
            douban = douban or d2
            tvdb = tvdb or tv2
            if imdb and tmdb and douban and tvdb:
                break
        return imdb, tmdb, douban, tvdb

    def prefetch_nfos(self, nfo_paths: Iterable[str], max_files: int = 50) -> int:
        """仅在用户显式启用 --p115-read-nfo 时，于主线程串行拉取少量待定单元的 NFO（<=64KB）。"""
        if self.api is None or max_files <= 0:
            return 0
        fetched = 0
        seen: set[str] = set()
        for p in sort_nfo_paths(list(nfo_paths)):
            if fetched >= max_files:
                break
            nk = _norm_key(p)
            if nk in seen or nk in self._nfo_text_cache:
                continue
            seen.add(nk)
            vf = self._file_by_vpath.get(nk)
            if vf is None or not vf.pickcode or vf.size > 256 * 1024:
                continue
            try:
                raw = self.api.read_small_file(vf.pickcode, max_bytes=65536)
                if raw:
                    self._nfo_text_cache[nk] = raw.decode("utf-8", errors="ignore")
                    fetched += 1
            except Exception as exc:
                self._log(f"[p115-nfo] 读取 {vf.name} 失败（已跳过）: {exc}")
        return fetched

    def prepare_destinations(self, dest_dirs: Iterable[str]) -> None:
        """
        规划前置钩子：仅对 out_dirs 中已存在且不在扫描树内的目标作品目录，
        按需调用 OpenAPI fs_files_open(show_dir=0, cur=0) 拉取其现存文件（用于 SHA-1 去重与防撞名）。
        """
        if self.api is None:
            return
        scan_nk = _norm_key(self.scan_vroot)
        to_fetch: list[DirNode] = []
        for d in dest_dirs:
            dn = self._out_dir_by_vpath.get(_norm_key(d))
            if dn is None or not dn.cid:
                continue
            # 目标目录已在扫描树里，文件已全部在内存树中，0 次调用
            if _norm_key(dn.vpath) == scan_nk or _norm_key(dn.vpath).startswith(scan_nk + os.sep):
                continue
            if dn.cid in self._loaded_dst_cids:
                continue
            self._loaded_dst_cids.add(dn.cid)
            to_fetch.append(dn)

        if not to_fetch:
            return

        self._log(f"[p115-dst] 目标库已存在 {len(to_fetch)} 个作品目录，按需列举现存文件防覆盖/去重...")
        for dn in to_fetch:
            try:
                files_raw, _, _ = self.api.list_files_flat(dn.cid)
                # 尝试用已知 out_dirs 重建子目录路径（如 S01/1080p）
                cid_to_cloud = {od.cid: od.cloud_path for od in self._out_dir_by_vpath.values() if od.cid}
                cid_to_cloud[dn.cid] = dn.cloud_path
                listed: list[dict[str, Any]] = []
                for f in files_raw:
                    fpid = str(f.get("parent_id") or dn.cid)
                    p_cloud = cid_to_cloud.get(fpid)
                    if p_cloud is None:
                        anc = self.api.get_dir_ancestors(fpid)
                        p_cloud = "/".join(nm for _, nm in anc if nm)
                        cid_to_cloud[fpid] = p_cloud
                    full_cloud = f"{p_cloud}/{f['name']}" if p_cloud else f["name"]
                    rec = {
                        "fid": f["id"],
                        "pid": fpid,
                        "name": f["name"],
                        "size": int(f["size"]),
                        "sha1": f["sha1"],
                        "pickcode": f["pickcode"],
                        "mtime": int(f["mtime"]),
                        "path": full_cloud,
                    }
                    listed.append(rec)
                    self._register_file(rec, add_to_scan_walk=False)
                self.snapshot.dst_listings[dn.cid] = listed
            except Exception as exc:
                self._log(f"[p115-dst] 列举已存在目标目录 {dn.cloud_path} 失败（执行期将继续查重）: {exc}")


class P115Sha1Provider:
    """与 TargetSha1Resolver 接口完全兼容的 115 零下载 SHA-1 提供器。"""

    def __init__(self, p115_fs: P115FS):
        self._fs = p115_fs
        self._count = sum(1 for vf in p115_fs._file_by_vpath.values() if len(vf.sha1) == 40)
        self.enabled = self._count > 0
        self.source_desc = f"115 API 直出指纹 ({self._count:,} 个文件，零下载)"

    def get_sha1(self, filepath: str, file_size: int = 0) -> Optional[str]:
        vf = self._fs.node(filepath)
        if vf is None or len(vf.sha1) != 40:
            return None
        if file_size > 0 and vf.size > 0 and vf.size != file_size:
            return None
        return vf.sha1
