# -*- coding: utf-8 -*-
"""
hub115 媒体整理自检与同源回归校验工具（python -m hub115 tidy selftest）。
"""

from __future__ import annotations

import ast
import glob
import os
import sys
from pathlib import Path
from typing import Any

from .engine.textnorm import ZH_BACKEND, norm, to_simplified
from .metadb import check_fts5_trigram
from .net import HttpSession, mask_url_secrets


def run_selftest() -> dict[str, Any]:
    """执行纯标准库依赖审计、SQLite FTS5 trigram 探测、繁简后端检查与文案红线扫描。"""
    tidy_root = Path(__file__).resolve().parent
    stdlib = set(getattr(sys, "stdlib_module_names", set()))
    allowed_non_stdlib = {"api115", "hub115", "zhconv"}
    bad_imports: list[str] = []
    forbidden_hits: list[str] = []
    forbidden_words = (
        "Cloud" + "Drive2",
        "Cloud" + "Drive",
        "C" + "D2",
        "D:\\" + "ctmdb",
        "nc-" + "der",
    )

    for py_path in sorted(glob.glob(str(tidy_root / "**" / "*.py"), recursive=True)):
        rel = os.path.relpath(py_path, tidy_root)
        src = Path(py_path).read_text(encoding="utf-8")
        tree = ast.parse(src, py_path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top not in stdlib and top not in allowed_non_stdlib:
                        bad_imports.append(f"{rel}: import {top}")
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                top = node.module.split(".")[0]
                if top not in stdlib and top not in allowed_non_stdlib:
                    bad_imports.append(f"{rel}: from {top}")
        if rel != "selftest.py":
            low = src.lower()
            for fw in forbidden_words:
                if fw.lower() in low:
                    forbidden_hits.append(f"{rel}: {fw}")

    ok_fts, sq_ver = check_fts5_trigram()
    t2s_sample = to_simplified("讓子彈飛 · 進擊的巨人")
    mask_sample = mask_url_secrets("https://api.themoviedb.org/3/movie/1?api_key=SECRET123&language=zh-CN")
    mask_ok = "SECRET123" not in mask_sample

    ok = (not bad_imports) and (not forbidden_hits) and ok_fts and mask_ok and ("让子弹飞" in t2s_sample)
    return {
        "ok": ok,
        "zh_backend": ZH_BACKEND,
        "t2s_sample": t2s_sample,
        "sqlite_version": sq_ver,
        "fts5_trigram": ok_fts,
        "mask_ok": mask_ok,
        "bad_imports": bad_imports,
        "forbidden_hits": forbidden_hits,
    }
