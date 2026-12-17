# -*- coding: utf-8 -*-
"""TMDB 与 豆瓣 在线兜底客户端（纯内存会话去重，严格区分真实未命中与瞬时网络故障）。"""

import re
import threading
import time
from typing import Any, Optional

from ..net import HttpError, HttpSession, parse_retry_after

from .parser import CN_SEASON_RE, cn2int, norm, title_sim
from .textnorm import RE_CJK, RE_HANGUL, RE_KANA, to_simplified
from .tmdb_cache import SENTINEL_MISS, TMDBPersistentCache

_DOUBAN_REGION_MAP = [
    ("中国台湾", "TW"), ("台湾", "TW"),
    ("中国香港", "HK"), ("香港", "HK"),
    ("中国大陆", "CN"), ("中国", "CN"),
    ("韩国", "KR"), ("日本", "JP"), ("泰国", "TH"),
    ("美国", "US"), ("英国", "GB"), ("加拿大", "CA"), ("澳大利亚", "AU"),
    ("德国", "DE"), ("法国", "FR"), ("西班牙", "ES"), ("意大利", "IT"),
]

_SAFE_ALIAS_LANGS = {"zh", "en", "ja", "ko", "cn"}


class TMDBClient:
    BASE = "https://api.themoviedb.org/3"

    def __init__(self, api_key: str, language: str = "zh-CN", proxy: str = "", cache_db_path: str = ""):
        self.key = (api_key or "").strip()
        self.language = language or "zh-CN"
        self.proxy = (proxy or "").strip()
        self.enabled = bool(self.key and self.key != "YOUR_TMDB_API_KEY_OR_V4_BEARER_TOKEN")
        self.auth_failed = False
        self._lock = threading.Lock()
        self._local = threading.local()
        self._mem_cache: dict[str, Any] = {}
        self._inflight: dict[str, threading.Event] = {}
        self._disk_cache = TMDBPersistentCache(cache_db_path) if cache_db_path else None
        self.api_calls = 0
        self.cache_hits = 0

    def close(self) -> None:
        if self._disk_cache is not None:
            self._disk_cache.close()
        for s in list(getattr(self, "_all_sessions", ())):
            try:
                s.close()
            except Exception:
                pass

    def reset_error_flag(self) -> None:
        self._local.transient_error = False

    def had_transient_error(self) -> bool:
        return bool(getattr(self._local, "transient_error", False))

    def _mark_transient_error(self) -> None:
        self._local.transient_error = True

    def _session(self) -> HttpSession:
        s = getattr(self._local, "session", None)
        if s is None:
            s = HttpSession(proxy=self.proxy)
            if self.key.startswith("eyJ"):
                s.headers["Authorization"] = "Bearer " + self.key
            self._local.session = s
            with self._lock:
                if not hasattr(self, "_all_sessions"):
                    self._all_sessions: list[HttpSession] = []
                self._all_sessions.append(s)
        return s

    def get(self, path: str, **params) -> Any:
        if not self.enabled or self.auth_failed:
            return None
        clean_p = {k: v for k, v in params.items() if v not in (None, "")}
        ck = path + "?" + "&".join(f"{k}={clean_p[k]}" for k in sorted(clean_p))

        # Single-flight 并发防击穿：同一 cache_key 在内存中未命中时，仅由首个线程查盘/请求网络
        while True:
            wait_ev: Optional[threading.Event] = None
            with self._lock:
                if ck in self._mem_cache:
                    return self._mem_cache[ck]
                wait_ev = self._inflight.get(ck)
                if wait_ev is None:
                    my_ev = threading.Event()
                    self._inflight[ck] = my_ev
                    break
            wait_ev.wait(timeout=30.0)

        try:
            # 1. 先查跨轮持久缓存（独立 media_tidy_cache.sqlite，不触碰离线主库）
            if self._disk_cache is not None and self._disk_cache.enabled:
                cached = self._disk_cache.get(ck, path)
                if cached is not SENTINEL_MISS:
                    with self._lock:
                        self._mem_cache[ck] = cached
                        self.cache_hits += 1
                    return cached

            # 2. 发起在线 TMDB 请求
            req_p = dict(clean_p)
            if not self.key.startswith("eyJ"):
                req_p["api_key"] = self.key
            result = None
            should_cache = False
            try:
                s = self._session()
            except HttpError as exc:
                print(f"[错误] 初始化 TMDB HTTP 会话失败: {exc}")
                self._mark_transient_error()
                return None
            for i in range(4):
                try:
                    r = s.get(self.BASE + path, params=req_p, timeout=20)
                    if r.status_code in (401, 403):
                        with self._lock:
                            if not self.auth_failed:
                                print(f"[错误] TMDB API 认证失败 (HTTP {r.status_code})，已暂停本轮在线请求，请检查 tmdb_api_key。")
                            self.auth_failed = True
                        self._mark_transient_error()
                        return None
                    if r.status_code == 429:
                        ra = r.headers.get("Retry-After")
                        wait = parse_retry_after(ra, default=1.5 * (i + 1), min_sec=1.0, max_sec=15.0)
                        time.sleep(wait)
                        continue
                    if r.status_code == 404:
                        result = None
                        should_cache = True
                        break
                    if 400 <= r.status_code < 500:
                        self._mark_transient_error()
                        return None
                    r.raise_for_status()
                    result = r.json()
                    should_cache = True
                    break
                except HttpError:
                    if i < 3:
                        time.sleep(1.5 * (i + 1))

            with self._lock:
                self.api_calls += 1
                if should_cache:
                    self._mem_cache[ck] = result
            if should_cache and self._disk_cache is not None and self._disk_cache.enabled:
                self._disk_cache.put(ck, path, result)
            if not should_cache:
                self._mark_transient_error()
            return result
        finally:
            with self._lock:
                ev = self._inflight.pop(ck, None)
            if ev is not None:
                ev.set()

    def find_imdb(self, imdb_id: str) -> dict[str, Any]:
        return self.get(f"/find/{imdb_id}", external_source="imdb_id", language=self.language) or {}

    def find_tvdb(self, tvdb_id: int) -> dict[str, Any]:
        return self.get(f"/find/{int(tvdb_id)}", external_source="tvdb_id", language=self.language) or {}

    def search_movie(
        self, query: str, year: Optional[int] = None, language: str = "en-US", page: int = 1
    ) -> list[dict]:
        eff_q = to_simplified(query) if (str(language or "").lower().startswith("zh") and RE_CJK.search(query or "")) else query
        params: dict[str, Any] = {
            "query": eff_q,
            "year": year,
            "language": language,
            "include_adult": "false",
        }
        if page > 1:
            params["page"] = page
        data = self.get("/search/movie", **params)
        res = (data or {}).get("results", [])
        if not res and eff_q != query:
            params["query"] = query
            data2 = self.get("/search/movie", **params)
            res = (data2 or {}).get("results", [])
        return res

    def search_tv(
        self,
        query: str,
        year: Optional[int] = None,
        language: str = "en-US",
        page: int = 1,
        use_any_air_year: bool = False,
    ) -> list[dict]:
        eff_q = to_simplified(query) if (str(language or "").lower().startswith("zh") and RE_CJK.search(query or "")) else query
        params: dict[str, Any] = {
            "query": eff_q,
            "language": language,
            "include_adult": "false",
        }
        if year is not None:
            if use_any_air_year:
                params["year"] = year
            else:
                params["first_air_date_year"] = year
        if page > 1:
            params["page"] = page
        data = self.get("/search/tv", **params)
        res = (data or {}).get("results", [])
        if not res and eff_q != query:
            params["query"] = query
            data2 = self.get("/search/tv", **params)
            res = (data2 or {}).get("results", [])
        return res

    def movie_details(self, tmdb_id: int) -> Optional[dict]:
        return self.get(
            f"/movie/{int(tmdb_id)}",
            language=self.language,
            append_to_response="external_ids,alternative_titles,translations,release_dates",
        )

    def tv_details(self, tmdb_id: int) -> Optional[dict]:
        return self.get(
            f"/tv/{int(tmdb_id)}",
            language=self.language,
            append_to_response="external_ids,alternative_titles,translations",
        )

    def tv_season(self, tmdb_id: int, season_number: int) -> Optional[dict]:
        """仅在需要按播出日期 YYYY-MM-DD 反查集号或高风险集数校验时按需轻调。"""
        return self.get(f"/tv/{int(tmdb_id)}/season/{int(season_number)}", language=self.language)

    @staticmethod
    def all_titles(d: Optional[dict], is_tv: bool = False) -> list[str]:
        if not d:
            return []
        titles = [d.get("name"), d.get("original_name")] if is_tv else [d.get("title"), d.get("original_title")]
        alt = d.get("alternative_titles") or {}
        for x in (alt.get("results") or alt.get("titles") or []):
            if x.get("title"):
                titles.append(x["title"])
        tr = d.get("translations") or {}
        for t in (tr.get("translations") or []):
            data = t.get("data") or {}
            for k in ("name", "title"):
                if data.get(k):
                    titles.append(data[k])
        out = []
        seen = set()
        for t in titles:
            if t and t not in seen:
                seen.add(t)
                out.append(t)
        return out

    @staticmethod
    def filtered_aliases(d: Optional[dict], is_tv: bool = False) -> list[str]:
        """仅提取中/英/日/韩与原名等高价值别名用于离线回写，避免小语种短译名污染索引。"""
        if not d:
            return []
        ol = (d.get("original_language") or "").lower()
        cands: list[str] = []
        for k in (("name", "original_name") if is_tv else ("title", "original_title")):
            v = (d.get(k) or "").strip()
            if v:
                cands.append(v)
        tr = d.get("translations") or {}
        for t in (tr.get("translations") or []):
            lang = (t.get("iso_639_1") or "").lower()
            if lang not in _SAFE_ALIAS_LANGS and lang != ol:
                continue
            data = t.get("data") or {}
            for k in ("name", "title"):
                v = (data.get(k) or "").strip()
                if v:
                    cands.append(v)
        alt = d.get("alternative_titles") or {}
        keep_cc = {"CN", "TW", "HK", "SG", "US", "GB", "JP", "KR"}
        for x in (alt.get("results") or alt.get("titles") or []):
            cc = (x.get("iso_3166_1") or "").upper()
            v = (x.get("title") or "").strip()
            if v and (cc in keep_cc or RE_CJK.search(v)):
                cands.append(v)

        out = []
        seen = set()
        for t in cands:
            nt = norm(t)
            if not nt or nt in seen:
                continue
            min_len = 2 if (RE_CJK.search(nt) or RE_KANA.search(nt) or RE_HANGUL.search(nt)) else 3
            if len(nt) < min_len:
                continue
            seen.add(nt)
            out.append(t)
        return out[:20]

    @staticmethod
    def release_years(d: Optional[dict]) -> set[int]:
        """提取电影在全球各地区的上映/重映年份（用于兼容修复版、内地延迟上映与重映版年份）。"""
        years: set[int] = set()
        if not d:
            return years
        rd = str(d.get("release_date") or "")
        if len(rd) >= 4 and rd[:4].isdigit():
            years.add(int(rd[:4]))
        rds = (d.get("release_dates") or {}).get("results") or []
        for country_blk in rds:
            for item in (country_blk.get("release_dates") or []):
                dt = str(item.get("release_date") or "")
                if len(dt) >= 4 and dt[:4].isdigit():
                    years.add(int(dt[:4]))
        return years


class DoubanClient:
    """轻量豆瓣在线复核器（带地区精准解析、标题相似度门槛与温和限频）。"""

    REXXAR_SEARCH = "https://m.douban.com/rexxar/api/v2/search"
    IMDB_API = "https://api.douban.com/v2/movie/imdb/"

    def __init__(self, api_key: str = "", proxy: str = "", enabled: bool = True):
        self.api_key = (api_key or "").strip()
        self.proxy = (proxy or "").strip()
        self.enabled = bool(enabled)
        self._lock = threading.Lock()
        self._req_lock = threading.Lock()
        self._last_req = 0.0
        self._local = threading.local()
        self._mem_cache: dict[str, Any] = {}
        self.api_calls = 0

    def close(self) -> None:
        for s in list(getattr(self, "_all_sessions", ())):
            try:
                s.close()
            except Exception:
                pass

    def _session(self) -> HttpSession:
        s = getattr(self._local, "session", None)
        if s is None:
            s = HttpSession(
                proxy=self.proxy,
                default_headers={
                    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148",
                    "Referer": "https://m.douban.com/",
                    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                },
            )
            self._local.session = s
            with self._lock:
                if not hasattr(self, "_all_sessions"):
                    self._all_sessions: list[HttpSession] = []
                self._all_sessions.append(s)
        return s

    def _throttle(self) -> None:
        with self._req_lock:
            wait = 0.42 - (time.time() - self._last_req)
            if wait > 0:
                time.sleep(wait)
            self._last_req = time.time()

    @staticmethod
    def _parse_regions(subtitle: str) -> list[str]:
        """
        解析豆瓣 card_subtitle 中的国家/地区。
        实际格式通常为 '2023 / 美国 英国 / 剧情 传记 / 导演 / 主演'，
        第 0 段常为年份，因此跳过纯年份段并检查前 3 段。
        """
        regs = []
        parts = [p.strip() for p in (subtitle or "").split("/") if p.strip()]
        checked = 0
        for seg in parts:
            if re.fullmatch(r"(?:19|20)\d{2}", seg):
                continue
            for cn_r, code in _DOUBAN_REGION_MAP:
                if cn_r in seg and code not in regs:
                    regs.append(code)
            checked += 1
            if regs or checked >= 2:
                break
        return regs

    def search_subjects(self, query: str) -> list[dict[str, Any]]:
        if not self.enabled or not query:
            return []
        ck = f"rexxar:{query.strip().lower()}"
        with self._lock:
            if ck in self._mem_cache:
                return self._mem_cache[ck] or []

        self._throttle()
        items = []
        ok_cache = False
        try:
            r = self._session().get(self.REXXAR_SEARCH, params={"q": query, "type": "movie"}, timeout=12)
            with self._lock:
                self.api_calls += 1
            if r.status_code == 200:
                ok_cache = True
                raw_items = ((r.json() or {}).get("subjects") or {}).get("items") or []
                for it in raw_items:
                    tt = it.get("target_type")
                    if tt not in ("tv", "movie"):
                        continue
                    t = it.get("target") or {}
                    title = (t.get("title") or "").strip()
                    if not title:
                        continue
                    ystr = str(t.get("year") or "")
                    yr = int(ystr[:4]) if ystr[:4].isdigit() else None
                    sub = t.get("card_subtitle") or ""
                    items.append({
                        "id": str(t.get("id") or ""),
                        "title": title,
                        "year": yr,
                        "is_tv": (tt == "tv"),
                        "subtitle": sub,
                        "regions": self._parse_regions(sub),
                    })
        except Exception:
            return []

        if ok_cache:
            with self._lock:
                self._mem_cache[ck] = items
        return items

    def search_by_imdb(self, imdb_id: str) -> Optional[dict[str, Any]]:
        if not self.enabled or not imdb_id or not self.api_key:
            return None
        ck = f"imdb:{imdb_id.lower()}"
        with self._lock:
            if ck in self._mem_cache:
                return self._mem_cache[ck]

        self._throttle()
        res = None
        ok_cache = False
        try:
            r = self._session().post(self.IMDB_API + imdb_id, data={"apikey": self.api_key}, timeout=12)
            with self._lock:
                self.api_calls += 1
            if r.status_code == 200:
                ok_cache = True
                jd = r.json() or {}
                attrs = jd.get("attrs") or {}
                yr_list = attrs.get("year") or []
                yr = int(str(yr_list[0])[:4]) if yr_list and str(yr_list[0])[:4].isdigit() else None
                alt = (jd.get("alt_title") or "").split(" / ")[0].strip()
                m_id = re.search(r"/subject/(\d+)", str(jd.get("id") or ""))
                res = {
                    "douban_id": int(m_id.group(1)) if m_id else None,
                    "title": alt or jd.get("title") or "",
                    "orig_title": jd.get("title") or "",
                    "year": yr,
                    "is_tv": "episodes" in attrs,
                    "countries": attrs.get("country") or [],
                }
        except Exception:
            return None

        if ok_cache:
            with self._lock:
                self._mem_cache[ck] = res
        return res

    def suggest_candidates(
        self, queries: list[tuple[str, str, Optional[int]]], expect_tv: bool, plat_hint: Optional[dict] = None
    ) -> list[tuple[str, Optional[int], set[str], Optional[int], int, str]]:
        """
        返回 [(clean_title, year, regions, douban_id, season_no, note), ...]。
        强制校验标题相似度，严防无关热门条目通过。
        """
        if not self.enabled or not queries:
            return []
        cands: dict[tuple, tuple] = {}
        exp_countries = (plat_hint or {}).get("countries") or set()
        is_asian = (plat_hint or {}).get("is_asian_vod", False)
        orig_queries = [q for q, _, _ in queries if q]

        tried = set()
        search_terms = []
        for q, _, y in queries[:2]:
            if y:
                search_terms.append((f"{q} {y}", q, y))
            search_terms.append((q, q, y))

        for term, raw_q, orig_y in search_terms:
            k = term.lower().strip()
            if k in tried:
                continue
            tried.add(k)
            for it in self.search_subjects(term)[:6]:
                title = it["title"]
                m_s = CN_SEASON_RE.search(title)
                season_no = cn2int(m_s.group(1)) if m_s else 0
                clean_title = re.sub(r"\s*第\s*[0-9零〇一二两三四五六七八九十百]+\s*[季部]\s*$", "", title).strip() or title

                # 标题相似度门槛：中文查询必须与豆瓣标题有一定匹配度（纯英文搜中文条目时允许借后续 TMDB 验真）
                best_sim = 0.0
                has_cjk_q = any(RE_CJK.search(oq) for oq in orig_queries)
                if has_cjk_q:
                    for oq in orig_queries:
                        if RE_CJK.search(oq):
                            best_sim = max(best_sim, title_sim(oq, [title, clean_title], is_tv=expect_tv))
                    if best_sim < 0.62:
                        # 仅当长度比 >= 0.55 的包含关系才放行
                        nclean = norm(clean_title)
                        sub_ok = False
                        for oq in orig_queries:
                            noq = norm(oq)
                            if noq and nclean and (noq in nclean or nclean in noq):
                                if min(len(noq), len(nclean)) / max(len(noq), len(nclean)) >= 0.55:
                                    sub_ok = True
                                    best_sim = max(best_sim, 0.72)
                                    break
                        if not sub_ok:
                            continue
                else:
                    # 英文搜豆瓣时，若副标题或标题本身含拉丁名则也检查相似度，否则给中等基分交由下游 TMDB + 原始查询风控把关
                    best_sim = title_sim(raw_q, [title, clean_title], is_tv=expect_tv)
                    if best_sim == 0.0:
                        best_sim = 0.65

                sc = (1.0 if bool(it["is_tv"]) == bool(expect_tv) else 0.35) + best_sim * 1.5
                dy = it["year"]
                if orig_y and dy:
                    d = abs(orig_y - dy)
                    if d == 0:
                        sc += 1.0
                    elif d == 1:
                        sc += 0.6
                    elif expect_tv and orig_y > dy:
                        sc += 0.2
                    else:
                        sc -= 1.0
                regs = set(it["regions"])
                if exp_countries and (regs & exp_countries):
                    sc += 0.9
                elif is_asian and (regs & {"CN", "TW", "HK", "KR", "JP", "TH"}):
                    sc += 0.5
                key = (norm(clean_title), dy)
                did = int(it["id"]) if str(it.get("id") or "").isdigit() else None
                if key not in cands or sc > cands[key][0]:
                    reg_str = "/".join(it["regions"]) if it["regions"] else "?"
                    note = f"豆瓣:{clean_title}({dy or '?'}/{reg_str})"
                    cands[key] = (sc, clean_title, dy, regs, did, season_no, note)

        ranked = sorted(cands.values(), key=lambda x: x[0], reverse=True)
        return [(t, y, regs, did, sno, note) for sc, t, y, regs, did, sno, note in ranked if sc >= 1.75][:4]
