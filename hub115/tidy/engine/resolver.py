# -*- coding: utf-8 -*-
"""
核心刮削与仲裁引擎（离线主库优先 -> 半命中跳板 -> 在线 TMDB/豆瓣兜底 -> 分级风控 -> 安全 Write-Through 回写）。

统一处理电影与剧集，自动分类剧集为标准 10 大分类：
  ANI / DOC / SHOW > CHN / HKG / TWN / JPN / KOR / ENG > OTS
"""

import hashlib
import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Optional

from .meta_store import MetaStore
from .online_api import DoubanClient, TMDBClient
from .overrides import UserOverrides
from .parser import (
    CJK_RE,
    is_latin_title,
    is_valid_zh_title,
    norm,
    safe_name,
    strip_season_title,
    title_sim,
)

# 剧集 10 分类规则（与用户标准完全一致）
SERIES_GENRE_DIRS = [
    (16, "ANI"),      # Animation 动画
    (99, "DOC"),      # Documentary 纪录
    (10764, "SHOW"),  # Reality 真人秀
    (10767, "SHOW"),  # Talk 脱口秀
]
SERIES_GENRE_NAME_MAP = {
    "animation": "ANI", "动画": "ANI", "動畫": "ANI", "动漫": "ANI",
    "documentary": "DOC", "纪录": "DOC", "纪录片": "DOC", "紀錄": "DOC", "紀錄片": "DOC",
    "reality": "SHOW", "talk": "SHOW", "真人秀": "SHOW", "脱口秀": "SHOW", "綜藝": "SHOW", "综艺": "SHOW",
}
SERIES_LANG_DIRS = {
    "CHN": "CHN", "HKG": "HKG", "TWN": "TWN",
    "JPN": "JPN", "KOR": "KOR", "ENG": "ENG",
}
SERIES_OTHER_DIR = "OTS"
COUNTRY_NAME_TO_ISO = {
    "中国大陆": "CN", "中国": "CN", "china": "CN", "cn": "CN",
    "中国香港": "HK", "香港": "HK", "hong kong": "HK", "hk": "HK",
    "中国台湾": "TW", "台湾": "TW", "taiwan": "TW", "tw": "TW",
    "日本": "JP", "japan": "JP", "jp": "JP",
    "韩国": "KR", "south korea": "KR", "korea": "KR", "kr": "KR",
    "美国": "US", "united states": "US", "usa": "US", "us": "US",
    "英国": "GB", "united kingdom": "GB", "uk": "GB", "gb": "GB",
    "加拿大": "CA", "canada": "CA", "ca": "CA",
    "澳大利亚": "AU", "australia": "AU", "au": "AU",
    "新西兰": "NZ", "new zealand": "NZ", "nz": "NZ",
}

MATCH_THRESHOLD = 0.62
NO_YEAR_MIN_SIM = 0.75
FIX_SCORE_MARGIN = 0.16
FIX_MIN_SCORE = 0.72
MOVIE_FIX_MIN_SIM = 0.85


@dataclass
class ResolvedMedia:
    media_type: str                 # 'movie' or 'tv'
    tmdb_id: int
    title_best: str
    year: Optional[int]
    folder_name: str
    imdb_id: Optional[str] = None
    douban_id: Optional[int] = None
    series_category: str = ""       # 仅 tv 有值：ANI/DOC/SHOW/CHN/HKG/TWN/JPN/KOR/ENG/OTS
    is_concert: bool = False        # 仅 movie 有值：演唱会/音乐会/LIVE 现场演出单独归入 演唱会/
    original_language: str = ""
    countries: tuple[str, ...] = ()
    all_titles: list[str] = field(default_factory=list)
    title_hints: tuple[str, ...] = ()
    status: str = "ok"              # ok / fixed / review / unmatched
    note: str = ""
    risks: list[str] = field(default_factory=list)
    fatal_risks: list[str] = field(default_factory=list)
    score: float = 0.0
    source_layer: str = "L1"        # L0_sha1 / L0_name_size / L0_override / L1_offline / L2_bridge / L3_online
    raw_tmdb: Optional[dict] = None
    pending_writeback: Optional[dict[str, Any]] = None

    @property
    def is_chinese_origin(self) -> bool:
        """判断是否属于中国大陆/香港/台湾华语作品（用于精准识别国漫）。"""
        ol = (self.original_language or "").lower()
        if ol in ("zh", "cn"):
            return True
        return bool(set(self.countries) & {"CN", "HK", "TW"})

    @property
    def should_strip_chinese_filename(self) -> bool:
        """所有电影及除国产剧(CHN)/港台剧(HKG/TWN)/国漫(ANI+华语)外的全部剧集均去中文仅保留纯英文。"""
        if self.media_type == "movie":
            return True
        if self.series_category in ("CHN", "HKG", "TWN"):
            return False
        if self.series_category == "ANI" and self.is_chinese_origin:
            return False
        return True


def _normalize_countries(raw_list: Any) -> set[str]:
    out = set()
    for item in (raw_list or []):
        if isinstance(item, dict):
            code = (item.get("iso_3166_1") or item.get("name") or "").strip()
        else:
            code = str(item or "").strip()
        if not code:
            continue
        up = code.upper()
        if len(up) == 2 and up.isalpha():
            out.add(up)
        else:
            mapped = COUNTRY_NAME_TO_ISO.get(code.lower()) or COUNTRY_NAME_TO_ISO.get(code)
            if mapped:
                out.add(mapped)
    return out


def classify_series_category_from_tmdb(d: dict) -> str:
    genres = d.get("genres") or []
    gids = {g.get("id") for g in genres if isinstance(g, dict)}
    gnames = {(g.get("name") or "").strip().lower() for g in genres if isinstance(g, dict)}
    for gid, folder in SERIES_GENRE_DIRS:
        if gid in gids:
            return folder
    for gn in gnames:
        if gn in SERIES_GENRE_NAME_MAP:
            return SERIES_GENRE_NAME_MAP[gn]

    lang = (d.get("original_language") or "").lower()
    countries = _normalize_countries(d.get("origin_country") or d.get("production_countries"))
    return _category_by_lang_country(lang, countries)


VALID_SERIES_CATS = {"ANI", "DOC", "SHOW", "CHN", "HKG", "TWN", "JPN", "KOR", "ENG", "OTS"}

_CONCERT_STRONG_RE = re.compile(
    r"(?i)(?:演唱会|演唱會|音乐会|音樂會|演奏会|演奏會|独奏会|獨奏會|交响乐团|交響樂團|交响音乐|交響音樂|"
    r"巡回演出|巡迴演出|巡回演唱|巡迴演唱|音乐现场|音樂現場|现场演唱|現場演唱|现场实况|現場實況|"
    r"现场录音|現場錄音|拉阔音乐|拉闊音樂|不插电|不插電|歌友会|歌友會|告别演出|告別演出|专场演出|專場演出|"
    r"音乐节|音樂節|音乐盛宴|音樂盛宴|歌剧|歌劇|芭蕾舞剧|芭蕾舞劇|武道馆|武道館|东京巨蛋|東京巨蛋|京瓷巨蛋|"
    r"巨蛋公演|跨年公演|最终公演|最終公演|"
    r"\bin[ ._-]+concert\b|\blive[ ._-]+(?:at|in|from|on|tour|concert|show)\b|"
    r"\blive\s*[:：\-–—]|"
    r"\b(?:world|stadium|arena|farewell|eras|reputation|final|reunion|anniversary)[ ._-]+tour\b|"
    r"\b(?:solo|joint|anniversary|memorial|tribute|symphony|orchestra)[ ._-]+concert\b|"
    r"\bconcert[ ._-]+(?:film|tour|live|for|at|in)\b|\bunplugged\b|\ben[ ._-]+vivo\b|\bon[ ._-]+stage\b|"
    r"\b(?:philharmonic|symphony[ ._-]+orchestra|royal[ ._-]+ballet|opera[ ._-]+house|metropolitan[ ._-]+opera)\b|"
    r"(?:^|[.\s_\-\[\(])live[._\s-]+(?:19|20)\d{2}\b|"
    r"(?:[:：\-–—\s]|(?<=[\u4e00-\u9fff])|\b)live(?:\s*[!！]|\s*$))"
)
# 带纪录片标签时允许的明确现场演出/歌剧/芭蕾特征（不含 音乐/音樂、mtv、孤立 live、泛 sympony 等易误判词）
_CONCERT_DOC_STAGE_RE = re.compile(
    r"(?i)(?:\b(?:concert|concerts|recital|opera|ballet|budokan|wembley|gig)\b|"
    r"\btour\b(?![ ._-]+(?:years|of[ ._-]+duty))|"
    r"(?:^|[.\s_\-：:])(?:巡演)(?![时時]代|[传傳]奇|之路|[岁歲]月|幕[后後]|[纪紀][录錄])|"
    r"现场|現場|专场|專場|公演|演奏厅|演奏廳|独奏|獨奏)"
)
# 音乐人物传记/文化纪录片负向信号（有纪录片标签时拦截误判）
_CONCERT_DOC_BIO_NEG_RE = re.compile(
    r"(?i)(?:\b(?:story|biography|portrait|touring[ ._-]+years|life[ ._-]+of|about[ ._-]+a)\b|"
    r"的人生|的一生|[传傳]奇|[时時]代|[岁歲]月|纪录片|紀錄片|缔造神秘|幕后故事)"
)
# 即便标题含"纪录片"字样仍应归入演唱会的明确实况演出特征（如 "Pink Floyd: Live at Pompeii / 庞贝古城现场录音纪录片"）
_CONCERT_EXPLICIT_LIVE_RE = re.compile(
    r"(?i)(?:演唱会|演唱會|音乐会|音樂會|演奏会|演奏會|歌剧|歌劇|现场演唱|現場演唱|现场录音|現場錄音|现场实况|現場實況|"
    r"\blive[ ._-]+(?:at|in|from)\b|\bin[ ._-]+concert\b)"
)
_MUSIC_GENRE_NAMES = {"music", "音乐", "音樂"}
_DOC_GENRE_NAMES = {"documentary", "纪录", "纪录片", "紀錄", "紀錄片"}
_NARRATIVE_GENRE_NAMES = {
    "drama", "剧情", "劇情", "comedy", "喜剧", "喜劇", "action", "动作", "動作",
    "thriller", "惊悚", "驚悚", "crime", "犯罪", "horror", "恐怖", "romance", "爱情", "愛情",
    "science fiction", "科幻", "fantasy", "奇幻", "adventure", "冒险", "冒險",
    "animation", "动画", "動畫", "mystery", "悬疑", "懸疑", "war", "战争", "戰爭",
    "western", "西部", "family", "家庭", "history", "历史", "歷史",
    "musical", "歌舞", "biography", "传记", "傳記", "short", "短片",
}
_NARRATIVE_GENRE_IDS = {18, 35, 28, 53, 80, 27, 10749, 878, 14, 12, 16, 9648, 10752, 37, 10751, 36}


def detect_is_concert(
    titles: Any = (),
    genres: Any = (),
    genre_ids: Any = (),
    extra_texts: Any = (),
) -> bool:
    """
    精准识别纯音乐现场 / 演唱会 / 音乐会 / 歌剧 / 芭蕾舞台演出（单独归入 演唱会/ 目录）：
      1. 纯 Music 类型（无叙事剧情/歌舞/传记/短片、且无纪录片标签）直接归演唱会（覆盖纯音乐会与古典歌剧）；
      2. 命中强现场演出/演唱会/歌剧词，且带音乐类型或无叙事类型（若含纪录片+传记负向词，仅放行明确现场实况）；
      3. 音乐+纪录片（如人物音乐纪录片《禁止吸烟》《阿姆斯特朗》）默认保留在电影库，
         仅当主标题/文件名带明确现场/演出/歌剧/巡演特征且非人物传记片时才归入演唱会。
    """
    gnames = {str(g or "").strip().lower() for g in (genres or ()) if g}
    gids = {int(x) for x in (genre_ids or ()) if str(x).isdigit()}
    has_music = (10402 in gids) or bool(gnames & _MUSIC_GENRE_NAMES)
    has_doc = (99 in gids) or bool(gnames & _DOC_GENRE_NAMES)
    has_narrative = bool(gids & _NARRATIVE_GENRE_IDS) or bool(gnames & _NARRATIVE_GENRE_NAMES)

    # 1. 纯 Music（无叙事、无纪录片）：演唱会、音乐会、古典歌剧/芭蕾舞台演出
    if has_music and not has_narrative and not has_doc:
        return True

    texts = [str(t) for t in list(titles or ()) + list(extra_texts or ()) if t]
    joined = " ".join(texts)
    if not joined:
        return False

    # 2. 强演唱会/音乐会/现场/歌剧特征
    if _CONCERT_STRONG_RE.search(joined):
        if has_doc and _CONCERT_DOC_BIO_NEG_RE.search(joined):
            return bool(_CONCERT_EXPLICIT_LIVE_RE.search(joined))
        if has_music or not has_narrative:
            return True

    # 3. 音乐 + 纪录片：必须有明确舞台/现场/歌剧/巡演词且非传记故事片
    if has_music and has_doc and not has_narrative:
        if _CONCERT_DOC_STAGE_RE.search(joined) and not _CONCERT_DOC_BIO_NEG_RE.search(joined):
            return True
    return False


def classify_series_category_from_local(rec: dict) -> Optional[str]:
    """
    从离线主库 media_master 记录计算剧集 10 分类（ANI/DOC/SHOW > CHN/HKG/TWN/JPN/KOR/ENG > OTS）。
    规则：
      1. 类型优先（动画/纪录/真人秀·脱口秀）；
      2. 有 original_language 或 countries 时按语言/地区精确归类；
      3. 若语言与国家均缺失，优先复用 media_master.series_category（或兼容旧库 cat_hint）；
      4. 仍缺失依据时返回 None（触发在线 TMDB 补齐，绝不因 genres=["剧情"] 误落 OTS）。
    """
    genres = rec.get("genres") or []
    for g in genres:
        gn = str(g or "").strip().lower()
        if gn in SERIES_GENRE_NAME_MAP:
            return SERIES_GENRE_NAME_MAP[gn]
    lang = (rec.get("original_language") or "").lower()
    countries = _normalize_countries(rec.get("countries"))
    if lang or countries:
        return _category_by_lang_country(lang, countries)
    cat_hint = str(rec.get("series_category") or rec.get("cat_hint") or "").strip().upper()
    if cat_hint in VALID_SERIES_CATS:
        return cat_hint
    return None


def _category_by_lang_country(lang: str, countries: set[str]) -> str:
    key = None
    if lang == "cn":
        key = "HKG"
    elif lang == "zh":
        if "TW" in countries and "CN" not in countries:
            key = "TWN"
        elif "HK" in countries and "CN" not in countries:
            key = "HKG"
        else:
            key = "CHN"
    elif lang == "ja":
        key = "JPN"
    elif lang == "ko":
        key = "KOR"
    elif lang == "en":
        key = "ENG"
    elif countries:
        for c, k in (("CN", "CHN"), ("HK", "HKG"), ("TW", "TWN"), ("JP", "JPN"), ("KR", "KOR")):
            if c in countries:
                key = k
                break
        if key is None and (countries & {"US", "GB", "CA", "AU", "NZ"}):
            key = "ENG"
    return SERIES_LANG_DIRS.get(key, SERIES_OTHER_DIR)


def tmdb_item_year(item: dict, is_tv: bool) -> Optional[int]:
    date = (item.get("first_air_date") if is_tv else item.get("release_date")) or ""
    return int(date[:4]) if len(date) >= 4 and date[:4].isdigit() else None


def extract_tmdb_titles_by_tier(d: dict, is_tv: bool) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """从 TMDB 详情提取 (title_tmdb_zh, title_en, title_original)。"""
    ol = (d.get("original_language") or "").lower()
    dn = ((d.get("name") if is_tv else d.get("title")) or "").strip()
    on = ((d.get("original_name") if is_tv else d.get("original_title")) or "").strip()
    field_key = "name" if is_tv else "title"
    tr_list = (d.get("translations") or {}).get("translations") or []

    # TMDB 中文优先级：zh-CN > d[name/title] 本身中文 > zh-SG > zh-TW > zh-HK > 其他 zh
    t_zh = None
    for t in tr_list:
        if (t.get("iso_639_1") or "").lower() == "zh" and (t.get("iso_3166_1") or "").upper() == "CN":
            nm = ((t.get("data") or {}).get(field_key) or "").strip()
            if is_valid_zh_title(nm, ol):
                t_zh = nm
                break
    if not t_zh and is_valid_zh_title(dn, ol):
        t_zh = dn
    if not t_zh:
        zh_prio = {"SG": 0, "TW": 1, "HK": 2}
        zh_cands = []
        for t in tr_list:
            if (t.get("iso_639_1") or "").lower() == "zh":
                nm = ((t.get("data") or {}).get(field_key) or "").strip()
                if is_valid_zh_title(nm, ol):
                    zh_cands.append((zh_prio.get((t.get("iso_3166_1") or "").upper(), 9), nm))
        if zh_cands:
            zh_cands.sort(key=lambda x: x[0])
            t_zh = zh_cands[0][1]

    # 英文优先级：en-US/GB/AU/CA/NZ > 拉丁原名 > 英文别名
    t_en = None
    en_prio = {"US": 0, "GB": 1, "AU": 2, "CA": 3, "NZ": 4}
    en_cands = []
    for t in tr_list:
        if (t.get("iso_639_1") or "").lower() == "en":
            nm = ((t.get("data") or {}).get(field_key) or "").strip()
            if is_latin_title(nm):
                en_cands.append((en_prio.get((t.get("iso_3166_1") or "").upper(), 9), nm))
    if en_cands:
        en_cands.sort(key=lambda x: x[0])
        t_en = en_cands[0][1]
    if not t_en:
        for cand in (dn, on):
            if is_latin_title(cand):
                t_en = cand
                break
    if not t_en:
        alt_en = []
        alt = d.get("alternative_titles") or {}
        for a in (alt.get("results") or alt.get("titles") or []):
            nm = (a.get("title") or "").strip()
            cc = (a.get("iso_3166_1") or "").upper()
            if is_latin_title(nm):
                alt_en.append((en_prio.get(cc, 9), nm))
        if alt_en:
            alt_en.sort(key=lambda x: x[0])
            t_en = alt_en[0][1]

    t_orig = on or dn or None
    return t_zh, t_en, t_orig


def build_folder_name(title_best: str, year: Optional[int], tmdb_id: int, is_tv: bool) -> str:
    clean_t = strip_season_title(title_best) if is_tv else title_best
    clean_t = (clean_t or title_best or f"TMDB-{tmdb_id}").strip()
    raw = f"{clean_t} ({year}) {{tmdb-{tmdb_id}}}" if year else f"{clean_t} {{tmdb-{tmdb_id}}}"
    return safe_name(raw)


def _should_review(res: Optional[ResolvedMedia]) -> bool:
    if res is None:
        return False
    return bool(res.fatal_risks) or len(res.risks) >= 2


def _make_neg_cache_key(media_type: str, queries: list[tuple[str, str, Optional[int]]], file_year: Optional[int]) -> str:
    q_norms = sorted({norm(q) for q, _, _ in queries if norm(q)})
    if not q_norms:
        return ""
    digest = hashlib.md5("|".join(q_norms).encode("utf-8")).hexdigest()[:12]
    return f"miss2:{media_type}:{q_norms[0][:24]}:{digest}:{file_year or 0}"


def _is_subtitle_prefix_match(query: str, all_titles: list[str]) -> bool:
    """当查询词是 TMDB 全标题冒号/破折号前的完整主标题（如 'Sunny' vs 'Sunny: Our Hearts Beat Together'）时豁免标题模糊。"""
    ql = (query or "").strip().lower()
    if len(norm(ql)) < 4:
        return False
    for t in all_titles:
        tl = (str(t) or "").strip().lower()
        if tl.startswith(ql) and len(tl) > len(ql):
            nxt = tl[len(ql):]
            if nxt.startswith((":", "：", " - ", " — ", " – ", " ~", "~", "～")):
                return True
    return False


def _is_cn_substring_exempt(cn_q: str, all_titles: list[str]) -> bool:
    """收紧中文名子串豁免：需长度比 >= 0.60 或存在明确副标题分隔符，防 '长安' 豁免 '长安十二时辰'。"""
    ncn = norm(cn_q)
    if not ncn or len(ncn) < 2:
        return False
    for t in all_titles:
        nt = norm(t)
        if not nt:
            continue
        if ncn == nt:
            return True
        if ncn in nt or nt in ncn:
            ratio = min(len(ncn), len(nt)) / max(len(ncn), len(nt))
            if ratio >= 0.60:
                return True
            # 若较长标题是 "<短标题><分隔符><副标题>" 形式也予以豁免
            shorter, longer = (cn_q.strip(), str(t).strip()) if len(ncn) <= len(nt) else (str(t).strip(), cn_q.strip())
            if longer.startswith(shorter) and len(longer) > len(shorter) and longer[len(shorter)] in ":：-· ":
                return True
    return False


class MediaResolver:
    """统一刮削解析器：人工钉选 -> 外部ID锚定 -> L1 离线 -> L2 跳板 -> L3 TMDB/豆瓣 -> 分级风控 -> 延后安全回写。"""

    def __init__(
        self,
        meta_store: MetaStore,
        tmdb: TMDBClient,
        douban: DoubanClient,
        overrides: Optional[UserOverrides] = None,
        writeback_min_votes: int = 20,
    ):
        self.meta = meta_store
        self.tmdb = tmdb
        self.douban = douban
        self.overrides = overrides
        self.writeback_min_votes = max(0, int(writeback_min_votes))

    # ---------- 辅助查询 ----------
    @staticmethod
    def _tmdb_season_ep_count(details: dict, snum: int) -> Optional[int]:
        for s in (details.get("seasons") or []):
            if s.get("season_number") == snum and (s.get("episode_count") or 0) > 0:
                return int(s["episode_count"])
        return None

    @staticmethod
    def _tmdb_season_air_years(details: dict) -> dict[int, int]:
        out: dict[int, int] = {}
        for s in (details.get("seasons") or []):
            sn = s.get("season_number")
            ad = str(s.get("air_date") or "")
            if sn is not None and len(ad) >= 4 and ad[:4].isdigit():
                out[int(sn)] = int(ad[:4])
        return out

    # ---------- 打分函数 ----------
    def _score_tv_item(
        self,
        query: str,
        year: Optional[int],
        item: dict,
        extra_titles: list[str] = (),
        plat_hint: Optional[dict] = None,
        local_season_counts: Optional[dict[int, int]] = None,
        details: Optional[dict] = None,
    ) -> tuple[float, float]:
        titles = [item.get("name"), item.get("original_name")] + list(extra_titles)
        sim = title_sim(query, [t for t in titles if t], is_tv=True)
        ry = tmdb_item_year(item, True)
        if year and ry:
            d = abs(year - ry)
            ys = 1.0 if d == 0 else (0.72 if d == 1 else (0.58 if year > ry else 0.0))
        elif not year:
            ys = 0.40
        else:
            ys = 0.30
        pop = min(float(item.get("popularity") or 0), 50.0) / 50.0 * 0.03
        votes = int((details or item).get("vote_count") or 0)
        vote_bonus = min(math.log10(votes + 1) / 4.0, 1.0) * 0.05

        bonus = 0.0
        # 既无首播年又近乎 0 票的空壳条目降权，防止无年份僵尸条目抢占正规剧集
        if ry is None and votes < 5:
            bonus -= 0.14

        ol = (item.get("original_language") or "").lower()
        oc = _normalize_countries(item.get("origin_country"))
        gids = set(item.get("genre_ids") or [g.get("id") for g in (item.get("genres") or []) if isinstance(g, dict)])

        if plat_hint and sim >= 0.78:
            s_langs = plat_hint.get("strict_langs") or set()
            s_countries = plat_hint.get("strict_countries") or set()
            if plat_hint.get("explicit_region") and (s_langs or s_countries):
                explicit_ok = (bool(s_langs) and ol in s_langs) or (bool(s_countries) and bool(oc & s_countries))
                if explicit_ok:
                    bonus += 0.16
                elif (ol or oc) and 16 not in gids:
                    bonus -= 0.28
            elif plat_hint["langs"] and ol in plat_hint["langs"]:
                bonus += 0.08
            elif plat_hint["countries"] and (oc & plat_hint["countries"]):
                bonus += 0.07
            elif plat_hint["is_strict_zh"] and ol not in ("zh", "cn", "ko", "ja", "th") and 16 not in gids:
                bonus -= 0.16
            elif plat_hint["is_asian_vod"] and ol not in ("zh", "cn", "ko", "ja", "th") and 16 not in gids and sim < 0.96:
                bonus -= 0.10

        if details and sim >= 0.78:
            if plat_hint and plat_hint["networks"]:
                net_names = " ".join((n.get("name") or "").lower() for n in (details.get("networks") or []))
                if any(nk in net_names for nk in plat_hint["networks"]):
                    bonus += 0.08

            # 续季播出年吻合加分（如 Fargo S05 2023）
            if year:
                s_years = self._tmdb_season_air_years(details)
                if year in s_years.values():
                    if ry and year != ry:
                        bonus += 0.14
                    elif not ry:
                        bonus += 0.08

            # 季号存在性校验（本地有 S09 但候选仅有 2 季 -> 重罚）
            num_seasons = details.get("number_of_seasons")
            if local_season_counts and num_seasons and num_seasons > 0:
                max_local_s = max((s for s in local_season_counts if s > 0), default=0)
                if max_local_s > num_seasons:
                    bonus -= 0.35

            if local_season_counts and 16 not in gids:
                for snum, lcnt in local_season_counts.items():
                    if snum == 0 or lcnt < 4:
                        continue
                    ecnt = self._tmdb_season_ep_count(details, snum)
                    if ecnt and ecnt >= 2:
                        if abs(lcnt - ecnt) <= 2:
                            bonus += 0.10
                        elif lcnt > ecnt * 2.0 and (lcnt - ecnt) >= 8:
                            bonus -= 0.22
                        elif lcnt > ecnt + 2:
                            bonus -= 0.12
                        elif ecnt > lcnt * 1.4 and (ecnt - lcnt) >= 10:
                            bonus -= 0.12
                    break

        return sim, sim * 0.75 + ys * 0.25 + pop + vote_bonus + bonus

    def _score_movie_item(
        self,
        query: str,
        year: Optional[int],
        item: dict,
        extra_titles: list[str] = (),
        plat_hint: Optional[dict] = None,
        details: Optional[dict] = None,
    ) -> tuple[float, float]:
        titles = [item.get("title"), item.get("original_title")] + list(extra_titles)
        sim = title_sim(query, [t for t in titles if t], is_tv=False)
        ry = tmdb_item_year(item, False)
        rel_years = self.tmdb.release_years(details) if details else set()
        if year and ry:
            d = abs(year - ry)
            if d == 0:
                ys = 1.0
            elif d == 1 and year in rel_years:
                ys = 0.96  # 跨年展映/次年公映（如 2021釜山首映 -> 2022日本公映）
            elif d == 1:
                ys = 0.75
            elif year in rel_years:
                ys = 0.80  # 延迟2年以上海外上映/重映（不抢占精确同年正主）
            else:
                ys = 0.0
        elif not year:
            ys = 0.40
        else:
            ys = 0.30
        pop = min(float(item.get("popularity") or 0), 50.0) / 50.0 * 0.03
        votes = int((details or item).get("vote_count") or 0)
        vote_bonus = min(math.log10(votes + 1) / 4.0, 1.0) * 0.05

        bonus = 0.0
        if plat_hint and sim >= 0.78:
            ol = (item.get("original_language") or "").lower()
            oc = _normalize_countries((details or item).get("production_countries") or (details or item).get("origin_country"))
            is_east_asian = (ol in ("zh", "cn", "ja", "ko", "th")) or bool(oc & {"CN", "TW", "HK", "JP", "KR", "TH"})
            is_sea_asian = (ol in ("tl", "id", "vi", "ms")) or bool(oc & {"PH", "ID", "VN", "MY", "SG"})
            s_langs = plat_hint.get("strict_langs") or set()
            s_countries = plat_hint.get("strict_countries") or set()
            if plat_hint.get("explicit_region") and (s_langs or s_countries):
                explicit_ok = (bool(s_langs) and ol in s_langs) or (bool(s_countries) and bool(oc & s_countries))
                if explicit_ok:
                    bonus += 0.18
                elif ol or oc:
                    bonus -= 0.26
            elif plat_hint["langs"] and ol in plat_hint["langs"]:
                bonus += 0.14
            elif plat_hint["countries"] and (oc & plat_hint["countries"]):
                bonus += 0.12
            elif plat_hint["is_asian_vod"] and is_east_asian:
                bonus += 0.12
            elif plat_hint["is_asian_vod"] and is_sea_asian:
                bonus += 0.04
            elif plat_hint["is_strict_zh"] and not (is_east_asian or is_sea_asian):
                bonus -= 0.14
            elif plat_hint["is_asian_vod"] and not (is_east_asian or is_sea_asian):
                bonus -= (0.12 if votes < 30 else 0.05)

        return sim, sim * 0.75 + ys * 0.25 + pop + vote_bonus + bonus

    # ---------- 分级错刮风控（Fatal 单条进 review / Warning 两条进 review） ----------
    def _detect_risks(
        self,
        is_tv: bool,
        all_titles: list[str],
        auth_year: Optional[int],
        orig_lang: str,
        countries: set[str],
        genre_ids_or_names: set,
        queries: list[tuple[str, str, Optional[int]]],
        plat_hint: Optional[dict],
        local_season_counts: Optional[dict[int, int]] = None,
        raw_tmdb: Optional[dict] = None,
        is_rerelease: bool = False,
        explicit_seasons: Optional[set[int]] = None,
        local_num_seasons: Optional[int] = None,
    ) -> tuple[list[str], list[str]]:
        if not queries:
            return [], []
        best_sim, best_q, vid_year = 0.0, "", None
        cn_sim, cn_q = None, ""
        for q, lang, y in queries:
            sim = title_sim(q, all_titles, is_tv=is_tv)
            if sim > best_sim:
                best_sim, best_q = sim, q
            if lang == "zh-CN":
                if cn_sim is None or sim > cn_sim:
                    cn_sim, cn_q = sim, q
            if y and vid_year is None:
                vid_year = y
        if vid_year and any(str(vid_year) in str(t) for t in all_titles):
            vid_year = None

        is_ani = (16 in genre_ids_or_names) or any(
            str(g).lower() in ("animation", "动画", "動畫") for g in genre_ids_or_names
        )

        risks: list[str] = []
        fatal: list[str] = []

        def _add(msg: str, is_fatal: bool = False) -> None:
            risks.append(msg)
            if is_fatal:
                fatal.append(msg)

        # 1. 中文名冲突检查（收紧子串豁免；严重不符判 Fatal）
        if cn_sim is not None and cn_sim < 0.72:
            if not _is_cn_substring_exempt(cn_q, all_titles):
                _add(f"中文名不符({cn_q!r}, sim={cn_sim:.2f})", is_fatal=(cn_sim < 0.55))

        # 2. 总体标题相似度检查（若查询词是某权威标题冒号/副标题前的精确主名，豁免标题模糊）
        is_pinyin_zh = (orig_lang in ("zh", "cn") and not CJK_RE.search(best_q))
        sim_floor = 0.84 if is_tv else 0.68
        if best_sim < sim_floor and not is_pinyin_zh and not _is_subtitle_prefix_match(best_q, all_titles):
            _add(f"标题模糊(sim={best_sim:.2f}, {best_q!r})", is_fatal=(best_sim < 0.55))

        # 3. 年份检查（电影兼容 release_dates 重映/延迟上映年与修复版；剧集仅对显式 S01 检首季年份差）
        if vid_year and auth_year:
            if not is_tv:
                diff = abs(vid_year - auth_year)
                if diff >= 2:
                    rel_years = self.tmdb.release_years(raw_tmdb) if raw_tmdb else set()
                    in_rel = any(abs(vid_year - ry) <= 1 for ry in rel_years)
                    rerelease_ok = is_rerelease and best_sim >= 0.92 and vid_year >= auth_year
                    if not in_rel and not rerelease_ok:
                        _add(f"年份不符(文件{vid_year}vs库{auth_year})", is_fatal=(diff >= 3))
            else:
                if vid_year < auth_year - 1:
                    _add(f"年份倒挂(文件{vid_year}<库{auth_year})", is_fatal=True)
                elif (
                    explicit_seasons
                    and 1 in explicit_seasons
                    and len(explicit_seasons) == 1
                    and abs(vid_year - auth_year) >= 2
                ):
                    s_years = self._tmdb_season_air_years(raw_tmdb) if raw_tmdb else {}
                    if s_years.get(1) != vid_year:
                        _add(f"首季年份差({vid_year}vs{auth_year})", is_fatal=False)

        # 4. 显式地区标签与流媒体平台地区矛盾
        if plat_hint and plat_hint.get("explicit_region") and not is_ani:
            s_langs = plat_hint.get("strict_langs") or set()
            s_countries = plat_hint.get("strict_countries") or set()
            if (orig_lang or countries) and not ((s_langs and orig_lang in s_langs) or (s_countries and bool(countries & s_countries))):
                _add(f"显式地区冲突({plat_hint['label']}vs{orig_lang}/{sorted(countries)})", is_fatal=True)

        if is_tv and plat_hint and plat_hint["is_asian_vod"] and orig_lang not in ("zh", "cn", "ko", "ja", "th") and not is_ani:
            if plat_hint["is_strict_zh"]:
                _add(f"平台地区冲突({plat_hint['label']}vs{orig_lang}/{sorted(countries)})", is_fatal=True)
            elif best_sim < 0.95 or (vid_year and auth_year and abs(vid_year - auth_year) >= 1):
                _add(f"平台地区冲突({plat_hint['label']}vs{orig_lang}/{sorted(countries)})", is_fatal=False)

        # 5. 季号超界 & 集数暴涨（非动画）
        if is_tv and local_season_counts:
            max_local_s = max((s for s in local_season_counts if s > 0), default=0)
            total_s = (raw_tmdb.get("number_of_seasons") if raw_tmdb else None) or local_num_seasons
            if max_local_s > 0 and total_s and total_s > 0 and max_local_s > total_s:
                _add(f"季号超界(本地S{max_local_s:02d}>库共{total_s}季)", is_fatal=True)

            if raw_tmdb and not is_ani:
                for snum, lcnt in local_season_counts.items():
                    if snum == 0:
                        continue
                    ecnt = self._tmdb_season_ep_count(raw_tmdb, snum)
                    if ecnt and ecnt >= 2 and lcnt > ecnt * 2.0 and (lcnt - ecnt) >= 8:
                        _add(f"集数暴涨(S{snum:02d}:{lcnt}vs{ecnt})", is_fatal=True)
                        break

        return risks, fatal

    # ---------- 离线记录 -> ResolvedMedia ----------
    def _build_from_local(
        self,
        rec: dict,
        queries: list,
        plat_hint: Optional[dict],
        local_season_counts: Optional[dict],
        status: str,
        note: str,
        is_rerelease: bool = False,
        explicit_seasons: Optional[set[int]] = None,
        score: float = 0.95,
    ) -> Optional[ResolvedMedia]:
        tid = rec.get("tmdb_id")
        if not tid:
            return None
        is_tv = (rec.get("media_type") == "tv")
        cat = ""
        if is_tv:
            cat = classify_series_category_from_local(rec) or ""
            if not cat:
                return None  # 离线记录缺少 10 分类所需字段，需要走在线 TMDB 补齐并回写

        all_titles = list(dict.fromkeys([
            t for t in [
                rec.get("title_tmdb_zh"), rec.get("title_douban_zh"),
                rec.get("title_en"), rec.get("title_original"), rec.get("title_best_zh"),
            ] + (rec.get("aliases") or []) if t
        ]))
        yr = rec.get("year")
        ol = (rec.get("original_language") or "").lower()
        countries = _normalize_countries(rec.get("countries"))
        genres = set(rec.get("genres") or [])
        risks, fatal = self._detect_risks(
            is_tv, all_titles, yr, ol, countries, genres, queries, plat_hint, local_season_counts,
            is_rerelease=is_rerelease,
            explicit_seasons=explicit_seasons,
            local_num_seasons=rec.get("number_of_seasons"),
        )

        title_best = rec.get("title_best_zh") or rec.get("title_tmdb_zh") or rec.get("title_douban_zh") or rec.get("title_en") or rec.get("title_original") or f"TMDB-{tid}"
        folder = build_folder_name(title_best, yr, int(tid), is_tv)
        # 仅依据核心主标题（不混入全部第三方港台/外语别名）判定演唱会，避免音乐纪录片被译名副词带偏
        core_titles = [t for t in (rec.get("title_best_zh"), rec.get("title_tmdb_zh"), rec.get("title_douban_zh"), rec.get("title_en"), rec.get("title_original")) if t]
        is_conc = (not is_tv) and detect_is_concert(core_titles, genres=genres)
        self.meta.inc_stat("l1_hits")
        return ResolvedMedia(
            media_type="tv" if is_tv else "movie",
            tmdb_id=int(tid),
            imdb_id=rec.get("imdb_id"),
            douban_id=rec.get("douban_id"),
            title_best=strip_season_title(title_best) if is_tv else title_best,
            year=yr,
            folder_name=folder,
            series_category=cat,
            is_concert=is_conc,
            original_language=ol,
            countries=tuple(sorted(countries)),
            all_titles=all_titles,
            title_hints=tuple(t for t in (rec.get("title_best_zh"), rec.get("title_en"), rec.get("title_original")) if t),
            status=status,
            note=note,
            risks=risks,
            fatal_risks=fatal,
            score=score,
            source_layer="L1_offline",
        )

    # ---------- 延后安全 Write-Through 回写（决策与文件移动成功后再统一提交） ----------
    def _build_writeback_payload(
        self,
        d: dict,
        is_tv: bool,
        t_zh: Optional[str],
        db_zh: Optional[str],
        t_en: Optional[str],
        t_orig: Optional[str],
        yr: Optional[int],
        imdb_id: Optional[str],
        db_id: Optional[int],
        tvdb_id: Optional[int],
        ol: str,
        countries: set[str],
        genre_names: list[str],
        locked: bool = False,
        season_no: int = 0,
    ) -> dict[str, Any]:
        langs = [x for x in (d.get("languages") or []) if isinstance(x, str)]
        if not langs:
            langs = [
                x.get("english_name") or x.get("name")
                for x in (d.get("spoken_languages") or [])
                if isinstance(x, dict)
            ]
            langs = [x for x in langs if x]
        return {
            "media_type": "tv" if is_tv else "movie",
            "tmdb_id": int(d["id"]),
            "imdb_id": imdb_id,
            "douban_id": db_id,
            "tvdb_id": tvdb_id,
            "title_tmdb_zh": t_zh,
            "title_douban_zh": db_zh,
            "title_en": t_en,
            "title_original": t_orig,
            "year": yr,
            "overview_zh": d.get("overview"),
            "original_language": ol or None,
            "countries": sorted(countries) if countries else None,
            "genres": genre_names or None,
            "languages": langs or None,
            "aliases": self.tmdb.filtered_aliases(d, is_tv=is_tv),
            "extra": {
                "release_date": d.get("first_air_date") if is_tv else d.get("release_date"),
                "runtime": (d.get("episode_run_time") or [None])[0] if is_tv else d.get("runtime"),
                "number_of_seasons": d.get("number_of_seasons") if is_tv else None,
                "number_of_episodes": d.get("number_of_episodes") if is_tv else None,
                "tmdb_rating": d.get("vote_average"),
                "tmdb_votes": d.get("vote_count"),
                "poster_tmdb": d.get("poster_path"),
                "backdrop_tmdb": d.get("backdrop_path"),
            },
            "locked": locked,
            "season_no": season_no,
        }

    def commit_writeback(self, res: Optional[ResolvedMedia], run_id: str = "") -> bool:
        """仅在跨单元仲裁定案且文件移动成功后，提交该最终结果的延后回写。"""
        if not self.meta.writeback or res is None or not res.pending_writeback:
            return False
        if res.risks or res.fatal_risks or res.status not in ("ok", "fixed"):
            return False
        uid = self.meta.upsert_live_record(**res.pending_writeback, run_id=run_id)
        return uid is not None

    # ---------- 在线 TMDB 详情 -> 补中文名 -> 构建延后回写载荷 -> ResolvedMedia ----------
    def _finalize_from_tmdb(
        self,
        d: dict,
        is_tv: bool,
        queries: list,
        plat_hint: Optional[dict],
        local_season_counts: Optional[dict],
        status: str,
        note: str,
        source_layer: str,
        hint_douban_id: Optional[int] = None,
        hint_douban_zh: Optional[str] = None,
        douban_season_no: int = 0,
        allow_writeback: bool = True,
        lock_writeback: bool = False,
        is_anchored: bool = False,
        is_rerelease: bool = False,
        explicit_seasons: Optional[set[int]] = None,
        score: float = 0.0,
        extra_risks: Optional[list[str]] = None,
        extra_fatal: Optional[list[str]] = None,
    ) -> ResolvedMedia:
        tid = int(d["id"])
        ext = d.get("external_ids") or {}
        imdb_id = (d.get("imdb_id") or ext.get("imdb_id") or "").strip().lower() or None
        tvdb_id = ext.get("tvdb_id")
        ol = (d.get("original_language") or "").lower()
        yr = tmdb_item_year(d, is_tv)
        t_zh, t_en, t_orig = extract_tmdb_titles_by_tier(d, is_tv)
        all_titles = self.tmdb.all_titles(d, is_tv=is_tv)

        countries = _normalize_countries(d.get("origin_country") or d.get("production_countries"))
        genre_objs = d.get("genres") or []
        genre_names = [g.get("name") for g in genre_objs if isinstance(g, dict) and g.get("name")]
        genre_ids = {g.get("id") for g in genre_objs if isinstance(g, dict) and g.get("id")}

        # 若 TMDB 无中文译名，优先反查离线库拿豆瓣中文（0 豆瓣 API），离线也无才调豆瓣在线 API
        db_id = hint_douban_id
        db_zh = hint_douban_zh if is_valid_zh_title(hint_douban_zh, ol) else None
        if not t_zh and not db_zh and self.meta.enabled:
            local_hit = (self.meta.get_by_imdb(imdb_id, "tv" if is_tv else "movie") if imdb_id else None) or self.meta.get_by_tmdb(tid, "tv" if is_tv else "movie")
            if local_hit:
                db_id = db_id or local_hit.get("douban_id")
                cand_zh = local_hit.get("title_douban_zh") or local_hit.get("title_best_zh")
                if is_valid_zh_title(cand_zh, ol):
                    db_zh = cand_zh
        if not t_zh and not db_zh and self.douban.enabled:
            db_id, db_zh = self._fetch_douban_zh_online(d, imdb_id, yr, ol, countries, all_titles, is_tv, db_id)

        if db_zh and is_tv:
            db_zh = strip_season_title(db_zh)

        title_best = t_zh or db_zh or t_en or t_orig or f"TMDB-{tid}"
        if is_tv:
            title_best = strip_season_title(title_best) or title_best
        if db_zh and db_zh not in all_titles:
            all_titles.append(db_zh)

        cat = classify_series_category_from_tmdb(d) if is_tv else ""
        core_titles = [t for t in (title_best, t_zh, db_zh, t_en, t_orig) if t]
        is_conc = (not is_tv) and detect_is_concert(core_titles, genres=genre_names, genre_ids=genre_ids)

        risks, fatal = self._detect_risks(
            is_tv, all_titles, yr, ol, countries, genre_ids, queries, plat_hint, local_season_counts,
            raw_tmdb=d, is_rerelease=is_rerelease, explicit_seasons=explicit_seasons,
        )
        if extra_risks:
            for r in extra_risks:
                if r not in risks:
                    risks.append(r)
        if extra_fatal:
            for r in extra_fatal:
                if r not in fatal:
                    fatal.append(r)
                if r not in risks:
                    risks.append(r)

        # L4 延后安全回写门槛：绝不在决策途中提前写库，且拒绝 0 票冷门短片与跨年猜测写入！
        pending_wb = None
        if allow_writeback and self.meta.writeback and not risks and not fatal:
            votes = int(d.get("vote_count") or 0)
            file_year = next((y for _, _, y in queries if y), None)
            best_sim = max((title_sim(q, all_titles, is_tv=is_tv) for q, _, _ in queries), default=0.0) if queries else 1.0
            exact_year_ok = (not file_year) or (yr is None) or (yr == file_year) or is_tv
            evidence_ok = is_anchored or (votes >= self.writeback_min_votes and exact_year_ok and best_sim >= 0.92)
            if evidence_ok:
                pending_wb = self._build_writeback_payload(
                    d=d, is_tv=is_tv, t_zh=t_zh, db_zh=db_zh, t_en=t_en, t_orig=t_orig, yr=yr,
                    imdb_id=imdb_id, db_id=db_id, tvdb_id=tvdb_id, ol=ol, countries=countries,
                    genre_names=genre_names, locked=False, season_no=douban_season_no,
                )

        folder = build_folder_name(title_best, yr, tid, is_tv)
        return ResolvedMedia(
            media_type="tv" if is_tv else "movie",
            tmdb_id=tid,
            imdb_id=imdb_id,
            douban_id=db_id,
            title_best=title_best,
            year=yr,
            folder_name=folder,
            series_category=cat,
            is_concert=is_conc,
            original_language=ol,
            countries=tuple(sorted(countries)),
            all_titles=all_titles,
            title_hints=tuple(t for t in (title_best, t_en, t_orig) if t),
            status=status,
            note=note,
            risks=risks,
            fatal_risks=fatal,
            score=score,
            source_layer=source_layer,
            raw_tmdb=d,
            pending_writeback=pending_wb,
        )

    def _fetch_douban_zh_online(
        self,
        d: dict,
        imdb_id: Optional[str],
        yr: Optional[int],
        ol: str,
        countries: set[str],
        all_titles: list[str],
        is_tv: bool,
        cur_did: Optional[int],
    ) -> tuple[Optional[int], Optional[str]]:
        if imdb_id:
            info = self.douban.search_by_imdb(imdb_id)
            if info and is_valid_zh_title(info.get("title"), ol):
                return info.get("douban_id") or cur_did, info["title"].strip()

        q_cands = []
        for k in ("original_name", "original_title", "name", "title"):
            v = (d.get(k) or "").strip()
            if v and v not in q_cands:
                q_cands.append(v)
        for q in q_cands[:2]:
            term = f"{q} {yr}" if yr else q
            for it in self.douban.search_subjects(term)[:5]:
                if bool(it.get("is_tv")) != bool(is_tv):
                    continue
                dy = it.get("year")
                if yr and dy and dy != yr:
                    continue
                ttl = (it.get("title") or "").strip()
                if not is_valid_zh_title(ttl, ol):
                    continue
                # 严防指鹿为马：要求地区吻合（若双方有地区）且标题与 TMDB 已有标题相似或副标题含原名
                regs = set(it.get("regions") or [])
                if countries and regs and not (countries & regs):
                    if not (ol in ("zh", "cn") and (regs & {"CN", "TW", "HK"})):
                        continue
                sim_db = title_sim(ttl, all_titles, is_tv=is_tv)
                sub_norm = norm(it.get("subtitle") or "")
                orig_in_sub = any(len(norm(t)) >= 4 and norm(t) in sub_norm for t in q_cands)
                if sim_db >= 0.72 or orig_in_sub or (yr and dy == yr and regs and (countries & regs) and len(q_cands) > 0 and it is self.douban.search_subjects(term)[0]):
                    did = int(it["id"]) if str(it.get("id") or "").isdigit() else cur_did
                    return did, ttl
        return cur_did, None

    # ---------- 跨语种联合验证加分（中英双名互验） ----------
    @staticmethod
    def _cross_lingual_adjust(
        queries: list[tuple[str, str, Optional[int]]], titles: list[str], is_tv: bool
    ) -> float:
        zh_qs = [q for q, lang, _ in queries if lang == "zh-CN" and q]
        non_zh_qs = [q for q, lang, _ in queries if lang != "zh-CN" and len(norm(q)) >= 4]
        if not zh_qs or not non_zh_qs:
            return 0.0
        best_zh = max(title_sim(q, titles, is_tv=is_tv) for q in zh_qs)
        best_other = max(title_sim(q, titles, is_tv=is_tv) for q in non_zh_qs)
        if best_zh >= 0.80 and best_other >= 0.80:
            return 0.16
        if best_zh >= 0.85 and best_other < 0.38:
            return -0.16
        if best_other >= 0.85 and best_zh < 0.42:
            return -0.14
        return 0.0

    # ---------- 在线 TMDB 搜索（多语种联合评估 + 歧义检测 + 按需分页） ----------
    def _search_tmdb_tv(
        self, queries: list, plat_hint: Optional[dict], local_season_counts: Optional[dict],
        orig_queries: Optional[list] = None,
    ) -> tuple[float, float, Optional[int], str, bool]:
        """返回 (score, sim, tmdb_id, hit_note, is_ambiguous)。"""
        cand_pool: dict[int, tuple[dict, str, Optional[int], str, int]] = {}  # tid -> (item, src_q, src_y, src_lang, native_rank)
        cl_queries = orig_queries if orig_queries is not None else queries
        has_multi_lang = len({lang for _, lang, _ in cl_queries}) >= 2
        file_year = next((y for _, _, y in queries if y), None)
        lang_top_ids: dict[str, list[int]] = defaultdict(list)

        for q, lang, year in queries:
            got_high = False
            if year:
                # 先查首播年，未命中再查任意季/集播出年（兼容 S02+ 当季年）
                res_y = self.tmdb.search_tv(q, year, lang, use_any_air_year=False)
                if not res_y:
                    res_y = self.tmdb.search_tv(q, year, lang, use_any_air_year=True)
                for idx_r, it in enumerate(res_y[:10]):
                    cand_pool.setdefault(it["id"], (it, q, year, lang, idx_r))
                    if it["id"] not in lang_top_ids[lang]:
                        lang_top_ids[lang].append(it["id"])
                    if title_sim(q, [it.get("name"), it.get("original_name")], is_tv=True) >= 0.92:
                        got_high = True
            if not got_high:
                res_all = self.tmdb.search_tv(q, None, lang, page=1)
                for idx_r, it in enumerate(res_all[:14]):
                    cand_pool.setdefault(it["id"], (it, q, year, lang, 10 + idx_r))
                    if it["id"] not in lang_top_ids[lang]:
                        lang_top_ids[lang].append(it["id"])
                best_p1 = max(
                    (title_sim(q, [it.get("name"), it.get("original_name")], is_tv=True) for it in res_all[:12]),
                    default=0.0,
                )
                if best_p1 < 0.85 and len(res_all) >= 20:
                    for idx_r, it in enumerate(self.tmdb.search_tv(q, None, lang, page=2)[:10]):
                        cand_pool.setdefault(it["id"], (it, q, year, lang, 30 + idx_r))

        if not cand_pool:
            return 0.0, 0.0, None, "", False

        # 初筛排序，再对头部候选 + 每个查询语种的原生头部候选拉详情做别名/季集数/跨语种精排
        prelim = []
        for tid, (it, src_q, src_y, src_lang, nrank) in cand_pool.items():
            best_sim, best_sc, best_q = 0.0, -9.0, src_q
            for q, _, y in queries:
                s, c = self._score_tv_item(q, y or src_y, it, plat_hint=plat_hint)
                if c > best_sc:
                    best_sim, best_sc, best_q = s, c, q
            prelim.append((best_sc, best_sim, tid, it, best_q, src_y))
        prelim.sort(key=lambda x: x[0], reverse=True)

        need_tiebreak = (not file_year) or has_multi_lang or bool(plat_hint and (plat_hint["networks"] or plat_hint["is_asian_vod"] or plat_hint.get("explicit_region"))) or bool(local_season_counts)
        detail_limit = 8 if need_tiebreak else 5
        detail_tids: set[int] = {tid for _, _, tid, _, _, _ in prelim[:detail_limit]}
        # 多语种双名保护：确保中文查询与英文查询各自的头部候选均能拉详情参与跨语种互验，防单语种冷门同名剧挤出正主
        if has_multi_lang:
            for l_tids in lang_top_ids.values():
                for tid in l_tids[:5]:
                    if len(detail_tids) < 16:
                        detail_tids.add(tid)

        scored = []
        for sc, sim, tid, it, best_q, src_y in prelim[:24]:
            note = ""
            if tid in detail_tids and (sim < 0.90 or need_tiebreak):
                d_extra = self.tmdb.tv_details(tid)
                alts = self.tmdb.all_titles(d_extra, is_tv=True) if d_extra else []
                sim2, sc2, q2 = sim, -9.0, best_q
                for q, _, y in queries:
                    s, c = self._score_tv_item(
                        q, y or src_y, it, alts,
                        plat_hint=plat_hint, local_season_counts=local_season_counts, details=d_extra,
                    )
                    if c > sc2:
                        sim2, sc2, q2 = s, c, q
                if d_extra and has_multi_lang:
                    sc2 += self._cross_lingual_adjust(cl_queries, alts, is_tv=True)
                if sim2 > sim:
                    note = "别名匹配"
                sim, sc, best_q = sim2, sc2, q2

            if sim < 0.6 and len(prelim) == 1 and file_year and tmdb_item_year(it, True) == file_year:
                sim, sc, note = 0.6, max(sc, MATCH_THRESHOLD), "TMDB唯一+年份一致"

            min_sim_req = NO_YEAR_MIN_SIM if not file_year else 0.60
            if sim >= min_sim_req:
                ry_it = tmdb_item_year(it, True)
                scored.append((sc, sim, tid, note or best_q, ry_it))

        if not scored:
            return 0.0, 0.0, None, "", False
        scored.sort(key=lambda x: x[0], reverse=True)
        top = scored[0]
        is_ambig = False
        if len(scored) >= 2:
            sec = scored[1]
            if not file_year and top[1] >= 0.90 and sec[1] >= 0.90 and (top[0] - sec[0]) < 0.06:
                is_ambig = True
            elif file_year and top[1] >= 0.95 and sec[1] >= 0.95 and top[4] and sec[4] and top[4] == sec[4] and (top[0] - sec[0]) < 0.06:
                is_ambig = True
        return top[0], top[1], top[2], top[3], is_ambig

    def _search_tmdb_movie(
        self, queries: list, plat_hint: Optional[dict] = None,
        orig_queries: Optional[list] = None,
    ) -> tuple[float, float, Optional[int], str, bool]:
        """返回 (score, sim, tmdb_id, hit_note, is_ambiguous)。"""
        cand_pool: dict[int, tuple[dict, str, Optional[int], int]] = {}  # tid -> (item, src_q, src_y, native_rank)
        cl_queries = orig_queries if orig_queries is not None else queries
        has_multi_lang = len({lang for _, lang, _ in cl_queries}) >= 2
        file_year = next((y for _, _, y in queries if y), None)
        is_asian_vod = bool(plat_hint and plat_hint.get("is_asian_vod"))

        for q, lang, year in queries:
            got_strong = False
            if year:
                res_y = self.tmdb.search_movie(q, year, lang)
                for idx_r, it in enumerate(res_y[:20]):
                    cand_pool.setdefault(it["id"], (it, q, year, idx_r))
                    sim_r = title_sim(q, [it.get("title"), it.get("original_title")], is_tv=False)
                    votes_r = int(it.get("vote_count") or 0)
                    ol_r = (it.get("original_language") or "").lower()
                    asian_ok = (not is_asian_vod) or (ol_r in ("zh", "cn", "ja", "ko", "th"))
                    # 仅当高票且语种与平台相符时才跳过无年份检索，防止 0 票冷门短片阻断跨年展映正片
                    if sim_r >= 0.92 and votes_r >= 20 and asian_ok:
                        got_strong = True
            if not got_strong:
                res_all = self.tmdb.search_movie(q, None, lang, page=1)
                for idx_r, it in enumerate(res_all[:20]):
                    cand_pool.setdefault(it["id"], (it, q, year, 20 + idx_r))
                best_p1 = max(
                    (title_sim(q, [it.get("title"), it.get("original_title")], is_tv=False) for it in res_all[:20]),
                    default=0.0,
                )
                if best_p1 < 0.85 and len(res_all) >= 20:
                    for idx_r, it in enumerate(self.tmdb.search_movie(q, None, lang, page=2)[:10]):
                        cand_pool.setdefault(it["id"], (it, q, year, 40 + idx_r))

        if not cand_pool:
            return 0.0, 0.0, None, "", False

        prelim = []
        for tid, (it, src_q, src_y, native_rank) in cand_pool.items():
            best_sim, best_sc, best_q = 0.0, -9.0, src_q
            for q, _, y in queries:
                s, c = self._score_movie_item(q, y or src_y, it, plat_hint=plat_hint)
                if c > best_sc:
                    best_sim, best_sc, best_q = s, c, q
            prelim.append((best_sc, best_sim, tid, it, best_q, src_y, native_rank))
        prelim.sort(key=lambda x: x[0], reverse=True)

        # 同时保护“初筛前 8 名”与“TMDB 原生排名前 6 名/亚洲语种命中”（防 alternative_titles 命中的亚洲正片在拉详情前被挤掉）
        detail_tids: set[int] = set()
        detail_limit = 8 if (not file_year or has_multi_lang or is_asian_vod) else 5
        for _, _, tid, _, _, _, _ in prelim[:detail_limit]:
            detail_tids.add(tid)
        for _, _, tid, it, _, _, nrank in sorted(prelim, key=lambda x: x[6]):
            if len(detail_tids) >= 14:
                break
            if nrank < 6:
                detail_tids.add(tid)
            elif is_asian_vod and (it.get("original_language") or "").lower() in ("zh", "cn", "ja", "ko", "th") and nrank < 20:
                detail_tids.add(tid)

        scored = []
        for sc, sim, tid, it, best_q, src_y, _ in prelim[:24]:
            note = ""
            d_extra = None
            if tid in detail_tids and (
                sim < 0.90
                or has_multi_lang
                or not file_year
                or is_asian_vod
                or (file_year and tmdb_item_year(it, False) != file_year)
            ):
                d_extra = self.tmdb.movie_details(tid)
                alts = self.tmdb.all_titles(d_extra, is_tv=False) if d_extra else []
                sim2, sc2, q2 = sim, -9.0, best_q
                for q, _, y in queries:
                    s, c = self._score_movie_item(q, y or src_y, it, alts, plat_hint=plat_hint, details=d_extra)
                    if c > sc2:
                        sim2, sc2, q2 = s, c, q
                if d_extra and has_multi_lang:
                    sc2 += self._cross_lingual_adjust(cl_queries, alts, is_tv=False)
                if sim2 > sim:
                    note = "别名匹配"
                sim, sc, best_q = sim2, sc2, q2

            if sim < 0.6 and len(prelim) == 1 and file_year and tmdb_item_year(it, False) == file_year:
                sim, sc, note = 0.6, max(sc, MATCH_THRESHOLD), "TMDB唯一+年份一致"

            min_sim_req = NO_YEAR_MIN_SIM if not file_year else 0.60
            if sim >= min_sim_req:
                ry_it = tmdb_item_year(it, False)
                votes_it = int(((d_extra or it).get("vote_count")) or 0)
                scored.append((sc, sim, tid, note or best_q, ry_it, votes_it))

        if not scored:
            return 0.0, 0.0, None, "", False
        scored.sort(key=lambda x: x[0], reverse=True)
        top = scored[0]
        is_ambig = False
        if len(scored) >= 2:
            sec = scored[1]
            top_votes, sec_votes = top[5], sec[5]
            # 主流大片 vs 同年同名极冷门小片/短片（热度呈压倒性优势 >=150 票且 >=8 倍）直接消歧，不再误报歧义
            votes_dominant = (
                not is_asian_vod
                and top_votes >= 150
                and top_votes >= max(sec_votes, 1) * 8
            )
            if not file_year and top[1] >= 0.90 and sec[1] >= 0.90 and (top[0] - sec[0]) < 0.06:
                is_ambig = True
            elif file_year and top[1] >= 0.95 and sec[1] >= 0.95 and top[4] and sec[4] and top[4] == sec[4] and (top[0] - sec[0]) < 0.06:
                if not votes_dominant:
                    is_ambig = True
        return top[0], top[1], top[2], top[3], is_ambig

    # ---------- 剧集播出日期 / 绝对集号 / 季名映射 ----------
    def resolve_air_date_episode(
        self, tmdb_id: int, air_date: str, hint_season: Optional[int] = None
    ) -> tuple[Optional[int], list[int]]:
        """日期命名集（YYYY-MM-DD）按需反查 TMDB 季表拿集号（精确日优先，兜底 ±1 天）。"""
        d = self.tmdb.tv_details(tmdb_id)
        if not d:
            return hint_season, []
        try:
            target_dt = datetime.strptime(air_date, "%Y-%m-%d").date()
        except ValueError:
            target_dt = None

        seasons = [s.get("season_number") for s in (d.get("seasons") or []) if s.get("season_number") is not None]
        order = []
        if hint_season in seasons:
            order.append(hint_season)
        yr = int(air_date[:4]) if air_date[:4].isdigit() else None
        for s in (d.get("seasons") or []):
            sn = s.get("season_number")
            if sn in order or sn is None:
                continue
            sa = (s.get("air_date") or "")[:4]
            if yr and sa.isdigit() and abs(int(sa) - yr) <= 1:
                order.append(sn)
        for sn in seasons:
            if sn not in order:
                order.append(sn)

        near_hit: Optional[tuple[int, int]] = None
        for sn in order[:6]:
            sd = self.tmdb.tv_season(tmdb_id, sn)
            for ep in ((sd or {}).get("episodes") or []):
                ep_no = ep.get("episode_number")
                ep_ad = ep.get("air_date") or ""
                if ep_no is None or not ep_ad:
                    continue
                if ep_ad == air_date:
                    return sn, [int(ep_no)]
                if target_dt and near_hit is None:
                    try:
                        ep_dt = datetime.strptime(ep_ad, "%Y-%m-%d").date()
                        if abs((ep_dt - target_dt).days) == 1:
                            near_hit = (sn, int(ep_no))
                    except ValueError:
                        pass
        if near_hit is not None:
            return near_hit[0], [near_hit[1]]
        return hint_season, []

    def resolve_absolute_episode(
        self, tmdb_id: int, abs_ep: int, known_season: Optional[int] = None
    ) -> Optional[tuple[int, int]]:
        """
        将动漫绝对集号按 TMDB 各季 episode_count 折算为 (season, ep)。
        支持两种常见情形：
          1. known_season is None（如 One Piece - 1085 / Attack on Titan - 60）：从 S01 起累加折算；
          2. known_season > 1（如 Show S2 - 13，S01 共 12 集但 S02 沿用绝对集号）：减去前序各季累计集数得 S02E01。
        """
        if abs_ep <= 1:
            return None
        d = self.tmdb.tv_details(tmdb_id)
        if not d:
            return None
        seasons = sorted(
            [s for s in (d.get("seasons") or []) if (s.get("season_number") or 0) > 0 and (s.get("episode_count") or 0) > 0],
            key=lambda x: int(x["season_number"]),
        )
        if len(seasons) < 2:
            return None

        if known_season is not None and known_season > 1:
            prev_sum = 0
            target_cnt = None
            for s in seasons:
                sn = int(s["season_number"])
                cnt = int(s["episode_count"])
                if sn < known_season:
                    prev_sum += cnt
                elif sn == known_season:
                    target_cnt = cnt
                    break
            if target_cnt and abs_ep > target_cnt:
                rel_ep = abs_ep - prev_sum
                if 1 <= rel_ep <= target_cnt:
                    return known_season, rel_ep
            return None

        first_cnt = int(seasons[0]["episode_count"])
        if abs_ep <= first_cnt:
            return None
        acc = 0
        for s in seasons:
            cnt = int(s["episode_count"])
            if abs_ep <= acc + cnt:
                return int(s["season_number"]), abs_ep - acc
            acc += cnt
        return None

    def infer_season_by_title(self, tmdb_id: int, raw_text: str) -> Optional[int]:
        """当文件名/目录未标 Sxx 时，尝试与 TMDB seasons[].name（如 'Ultra Romantic'、'最终季'）匹配推断季号。"""
        ntext = norm(raw_text)
        if not ntext or not self.tmdb.enabled:
            return None
        d = self.tmdb.tv_details(tmdb_id)
        if not d:
            return None
        best_s, best_len = None, 0
        for s in (d.get("seasons") or []):
            sn = s.get("season_number")
            sname = (s.get("name") or "").strip()
            if not sn or sn <= 0 or not sname:
                continue
            ns = norm(sname)
            if len(ns) < 3 or ns in (f"season{sn}", f"第{sn}季"):
                continue
            if ns in ntext and len(ns) > best_len:
                best_s, best_len = int(sn), len(ns)
        return best_s

    # ---------- 统一主入口 ----------
    def resolve(
        self,
        initial_type: str,
        queries: list[tuple[str, str, Optional[int]]],
        imdb_id: Optional[str] = None,
        old_tmdb_id: Optional[int] = None,
        douban_id: Optional[int] = None,
        tvdb_id: Optional[int] = None,
        plat_hint: Optional[dict] = None,
        local_season_counts: Optional[dict[int, int]] = None,
        allow_type_switch: bool = True,
        is_rerelease: bool = False,
        explicit_seasons: Optional[set[int]] = None,
        ignore_neg_cache: bool = False,
        imdb_from_nfo: bool = False,
        has_multi_ep_evidence: bool = False,
        has_tv_hint: bool = False,
        has_sp_hint: bool = False,
    ) -> Optional[ResolvedMedia]:
        """
        主解析入口：
          1. IMDb / TVDB / NFO 豆瓣 ID 精确锚定（支持单集 IMDb 提取 show_id；NFO 来源 IMDb 亦过风控）
          2. 已有 {tmdb-id} 验真（跨类型兼容 + 分级风控防误纠）
          3. L1 离线主库标题检索（带无年份歧义拦截） -> L2 半命中跳板
          4. L3 在线 TMDB 多语种联合搜索 -> 豆瓣在线复核校正（原始查询风控）
          5. 对称类型纠偏（movie <-> tv）
        """
        self.tmdb.reset_error_flag()
        file_year = next((y for _, _, y in queries if y), None)

        # ===== 0. 人工别名/钉选表 overrides.json（解决流媒体自拟英文名未入 TMDB 等问题） =====
        if self.overrides and self.overrides.enabled and queries:
            ov = self.overrides.lookup(queries, plat_hint)
            if ov and (allow_type_switch or ov["media_type"] == initial_type):
                ov_mtype = ov["media_type"]
                ov_tid = int(ov["tmdb_id"])
                ov_is_tv = (ov_mtype == "tv")
                lrec = self.meta.get_by_tmdb(ov_tid, ov_mtype) if self.meta.enabled else None
                if lrec:
                    built = self._build_from_local(
                        lrec, [], plat_hint, local_season_counts if ov_is_tv else None,
                        "fixed", f"人工钉选({ov['note']})", score=1.0,
                    )
                    if built:
                        built.source_layer = "L0_override"
                        built.risks = []
                        built.fatal_risks = []
                        return built
                d = self.tmdb.tv_details(ov_tid) if ov_is_tv else self.tmdb.movie_details(ov_tid)
                if d:
                    return self._finalize_from_tmdb(
                        d, ov_is_tv, [], plat_hint, local_season_counts if ov_is_tv else None,
                        "fixed", f"人工钉选({ov['note']})", "L0_override",
                        allow_writeback=True, is_anchored=True, score=1.0,
                    )

        # ===== 1. IMDb 精确锚定（最高优先级） =====
        if imdb_id:
            res = self._resolve_by_imdb(
                imdb_id, initial_type, old_tmdb_id, queries, plat_hint, local_season_counts,
                allow_type_switch, is_rerelease=is_rerelease, explicit_seasons=explicit_seasons,
                imdb_from_nfo=imdb_from_nfo,
            )
            if res:
                return res

        # ===== 1.2 TVDB 精确锚定（动漫/美剧常见） =====
        if tvdb_id:
            res = self._resolve_by_tvdb(
                tvdb_id, initial_type, old_tmdb_id, queries, plat_hint, local_season_counts,
                is_rerelease=is_rerelease, explicit_seasons=explicit_seasons,
            )
            if res:
                return res

        # ===== 1.5 NFO / 目录自带 douban_id（L1/L2 直接跳板） =====
        if douban_id and self.meta.enabled:
            drec = self.meta.get_by_douban(douban_id)
            if drec:
                eff_type = drec.get("media_type") if allow_type_switch else initial_type
                if drec.get("tmdb_id"):
                    r = self._build_from_local(
                        drec, queries, plat_hint, local_season_counts,
                        "fixed" if not old_tmdb_id else "ok", f"L1离线豆瓣锚定({douban_id})",
                        is_rerelease=is_rerelease, explicit_seasons=explicit_seasons,
                    )
                    if r and not r.risks and not r.fatal_risks:
                        return r
                elif drec.get("imdb_id"):
                    r = self._resolve_by_imdb(
                        drec["imdb_id"], eff_type, old_tmdb_id, queries, plat_hint, local_season_counts,
                        allow_type_switch, is_rerelease=is_rerelease, explicit_seasons=explicit_seasons,
                        imdb_from_nfo=True,
                    )
                    if r and not _should_review(r):
                        return r

        # ===== 2. 按初判类型解析 =====
        res = self._resolve_for_type(
            initial_type, queries, old_tmdb_id, file_year, plat_hint, local_season_counts,
            is_rerelease=is_rerelease, explicit_seasons=explicit_seasons,
            ignore_neg_cache=ignore_neg_cache, allow_type_switch=allow_type_switch,
        )
        if res and not _should_review(res):
            return res

        # ===== 3. 对称混排兜底（movie <-> tv） =====
        if allow_type_switch and not old_tmdb_id:
            if initial_type == "movie":
                # 守卫 A：电影分支已命中有效电影候选（例如仅因同年同名歧义待复核），绝不允许转剧集劫持覆盖！
                movie_has_valid_cand = bool(
                    res is not None
                    and res.media_type == "movie"
                    and (not file_year or not res.year or abs(file_year - res.year) <= 1)
                )
                if not movie_has_valid_cand:
                    alt = self._resolve_for_type(
                        "tv", queries, None, file_year, plat_hint, local_season_counts,
                        is_rerelease=is_rerelease, explicit_seasons=explicit_seasons,
                        ignore_neg_cache=ignore_neg_cache, allow_type_switch=False,
                    )
                    if alt and not alt.risks and not alt.fatal_risks:
                        # 守卫 B：无 SP/OVA 特别篇标记且带文件年份时，禁止跨多年错配老剧（如 2021/2022 单片配给 1979/2009/2010/2014 老剧）
                        tv_yr_ok = (
                            has_sp_hint
                            or not file_year
                            or (alt.year is not None and abs(file_year - alt.year) <= 1)
                        )
                        if tv_yr_ok:
                            alt.note = f"[自动纠偏为剧集] {alt.note}"
                            # 守卫 C：裸单视频无任何季集/SP 线索时，绝不静默作为 fixed 塞进 剧集/S01/，统一标为待复核
                            if not has_tv_hint and not has_sp_hint:
                                msg = "单视频无剧集标记疑似剧集(待复核)"
                                alt.risks.append(msg)
                                alt.fatal_risks.append(msg)
                                alt.status = "review"
                            return alt
            elif initial_type == "tv" and not has_multi_ep_evidence:
                alt = self._resolve_for_type(
                    "movie", queries, None, file_year, plat_hint, None,
                    is_rerelease=is_rerelease, explicit_seasons=None,
                    ignore_neg_cache=ignore_neg_cache, allow_type_switch=False,
                )
                if alt and not alt.risks and not alt.fatal_risks:
                    alt.note = f"[自动纠偏为电影] {alt.note}"
                    return alt

        if res:
            if _should_review(res):
                res.status = "review"
            return res

        # 仅在 TMDB 确实可用且本轮无任何瞬时网络/限流/认证异常时才写入负缓存
        if (
            queries
            and self.tmdb.enabled
            and not self.tmdb.auth_failed
            and not self.tmdb.had_transient_error()
            and not ignore_neg_cache
        ):
            ck = _make_neg_cache_key(initial_type, queries, file_year)
            if ck:
                self.meta.mark_negative_cache(ck, reason="not_found", ttl_days=3)
        return None

    def _resolve_by_imdb(
        self,
        imdb_id: str,
        initial_type: str,
        old_tmdb_id: Optional[int],
        queries: list,
        plat_hint: Optional[dict],
        local_season_counts: Optional[dict],
        allow_type_switch: bool,
        is_rerelease: bool = False,
        explicit_seasons: Optional[set[int]] = None,
        imdb_from_nfo: bool = False,
    ) -> Optional[ResolvedMedia]:
        # L1: 离线主库查 IMDb
        lrec = self.meta.get_by_imdb(imdb_id, media_type=None if allow_type_switch else initial_type)
        if lrec:
            if lrec.get("tmdb_id"):
                st = "fixed" if (not old_tmdb_id or old_tmdb_id != lrec["tmdb_id"]) else "ok"
                built = self._build_from_local(
                    lrec, queries, plat_hint, local_season_counts, st, f"L1离线IMDb精确命中({imdb_id})",
                    is_rerelease=is_rerelease, explicit_seasons=explicit_seasons, score=1.0,
                )
                if built:
                    if built.fatal_risks:
                        built.status = "review"
                    return built
            self.meta.inc_stat("l2_bridge_hits")

        # L3: 在线 TMDB /find/{imdb_id}（兼容 movie_results / tv_results / tv_episode_results / tv_season_results）
        data = self.tmdb.find_imdb(imdb_id)
        if not data:
            return None
        mr = data.get("movie_results") or []
        tr = data.get("tv_results") or []
        ter = data.get("tv_episode_results") or []
        tsr = data.get("tv_season_results") or []

        tv_id = None
        if tr:
            tv_id = tr[0].get("id")
        elif ter and ter[0].get("show_id"):
            tv_id = ter[0].get("show_id")
        elif tsr and tsr[0].get("show_id"):
            tv_id = tsr[0].get("show_id")

        pick_type, pick_id = None, None
        if initial_type == "movie" and mr:
            pick_type, pick_id = "movie", mr[0]["id"]
        elif initial_type == "tv" and tv_id:
            pick_type, pick_id = "tv", tv_id
        elif allow_type_switch:
            if tv_id and not mr:
                pick_type, pick_id = "tv", tv_id
            elif mr:
                pick_type, pick_id = "movie", mr[0]["id"]

        if not pick_id:
            return None

        is_tv = (pick_type == "tv")
        d = self.tmdb.tv_details(pick_id) if is_tv else self.tmdb.movie_details(pick_id)
        if not d:
            return None
        st = "fixed" if (not old_tmdb_id or old_tmdb_id != pick_id) else "ok"
        layer = "L2_bridge" if lrec else "L3_online"
        note = f"IMDb精确匹配({imdb_id})->{pick_type}/tmdb-{pick_id}"
        res = self._finalize_from_tmdb(
            d, is_tv, queries, plat_hint, local_season_counts, st, note, layer,
            hint_douban_id=(lrec.get("douban_id") if lrec else None),
            hint_douban_zh=(lrec.get("title_douban_zh") if lrec else None),
            allow_writeback=True,
            is_anchored=(not imdb_from_nfo),
            is_rerelease=is_rerelease,
            explicit_seasons=explicit_seasons,
            score=1.0,
        )
        if res.fatal_risks:
            res.status = "review"
        return res

    def _resolve_by_tvdb(
        self,
        tvdb_id: int,
        initial_type: str,
        old_tmdb_id: Optional[int],
        queries: list,
        plat_hint: Optional[dict],
        local_season_counts: Optional[dict],
        is_rerelease: bool = False,
        explicit_seasons: Optional[set[int]] = None,
    ) -> Optional[ResolvedMedia]:
        lrec = self.meta.get_by_tvdb(tvdb_id, media_type="tv")
        if lrec and lrec.get("tmdb_id"):
            st = "fixed" if (not old_tmdb_id or old_tmdb_id != lrec["tmdb_id"]) else "ok"
            built = self._build_from_local(
                lrec, queries, plat_hint, local_season_counts, st, f"L1离线TVDB精确命中({tvdb_id})",
                is_rerelease=is_rerelease, explicit_seasons=explicit_seasons, score=1.0,
            )
            if built and not built.fatal_risks:
                return built

        data = self.tmdb.find_tvdb(tvdb_id)
        if not data:
            return None
        tr = data.get("tv_results") or []
        ter = data.get("tv_episode_results") or []
        tsr = data.get("tv_season_results") or []
        pick_id = (
            tr[0].get("id") if tr
            else (ter[0].get("show_id") if ter else (tsr[0].get("show_id") if tsr else None))
        )
        if not pick_id:
            return None
        d = self.tmdb.tv_details(pick_id)
        if not d:
            return None
        st = "fixed" if (not old_tmdb_id or old_tmdb_id != pick_id) else "ok"
        res = self._finalize_from_tmdb(
            d, True, queries, plat_hint, local_season_counts, st,
            f"TVDB精确匹配({tvdb_id})->tv/tmdb-{pick_id}", "L3_online",
            hint_douban_id=(lrec.get("douban_id") if lrec else None),
            hint_douban_zh=(lrec.get("title_douban_zh") if lrec else None),
            allow_writeback=True, is_anchored=True,
            is_rerelease=is_rerelease, explicit_seasons=explicit_seasons, score=1.0,
        )
        if res.fatal_risks:
            res.status = "review"
        return res

    def _resolve_for_type(
        self,
        media_type: str,
        queries: list[tuple[str, str, Optional[int]]],
        old_tmdb_id: Optional[int],
        file_year: Optional[int],
        plat_hint: Optional[dict],
        local_season_counts: Optional[dict[int, int]],
        is_rerelease: bool = False,
        explicit_seasons: Optional[set[int]] = None,
        ignore_neg_cache: bool = False,
        allow_type_switch: bool = False,
    ) -> Optional[ResolvedMedia]:
        is_tv = (media_type == "tv")

        # --- Step A: 验真已有 {tmdb-id}（离线缺外文别名时在线复核；亚洲 VOD 绑到冷门非亚洲旧 ID 时软核查是否有亚洲正片） ---
        old_res = None
        old_region_suspect = False
        old_ref_score = 0.0
        if old_tmdb_id:
            check_types = [media_type] + ([("movie" if is_tv else "tv")] if allow_type_switch else [])
            for ct in check_types:
                ct_is_tv = (ct == "tv")
                cand_old = None
                lrec = self.meta.get_by_tmdb(old_tmdb_id, ct)
                if lrec:
                    cand_old = self._build_from_local(
                        lrec, queries, plat_hint, local_season_counts if ct_is_tv else None,
                        "ok" if ct == media_type else "fixed",
                        f"L1离线校验原tmdb-{old_tmdb_id}" + ("" if ct == media_type else f"[跨类型->{ct}]"),
                        is_rerelease=is_rerelease, explicit_seasons=explicit_seasons if ct_is_tv else None,
                    )
                need_online_verify = (
                    cand_old is None
                    or (self.tmdb.enabled and bool(cand_old.risks or cand_old.fatal_risks))
                )
                if need_online_verify and self.tmdb.enabled:
                    d = self.tmdb.tv_details(old_tmdb_id) if ct_is_tv else self.tmdb.movie_details(old_tmdb_id)
                    if d:
                        online_old = self._finalize_from_tmdb(
                            d, ct_is_tv, queries, plat_hint, local_season_counts if ct_is_tv else None,
                            "ok" if ct == media_type else "fixed",
                            f"在线校验原tmdb-{old_tmdb_id}" + ("" if ct == media_type else f"[跨类型->{ct}]"),
                            "L3_online",
                            hint_douban_id=(lrec.get("douban_id") if lrec else None),
                            hint_douban_zh=(lrec.get("title_douban_zh") if lrec else None),
                            allow_writeback=True, is_anchored=False,
                            is_rerelease=is_rerelease, explicit_seasons=explicit_seasons if ct_is_tv else None,
                        )
                        if cand_old is None or (len(online_old.fatal_risks), len(online_old.risks)) <= (len(cand_old.fatal_risks), len(cand_old.risks)):
                            cand_old = online_old
                if cand_old and not cand_old.risks and not cand_old.fatal_risks:
                    # 亚洲 VOD 电影若原 ID 指向冷门非亚洲片（如 CATCHPLAY 文件绑了 0~20 票英文/西语/瑞典短片），
                    # 不直接短路，继续查一次 TMDB 看是否存在更匹配的亚洲正片（若无更优亚洲片仍静默保留原 ID）
                    if not ct_is_tv and plat_hint and plat_hint.get("is_asian_vod") and self.tmdb.enabled:
                        old_ol = ((cand_old.raw_tmdb or {}).get("original_language") or (lrec.get("original_language") if lrec else "") or "").lower()
                        old_votes = int((cand_old.raw_tmdb or {}).get("vote_count") or (lrec.get("tmdb_votes") if lrec else 0) or 0)
                        old_oc = _normalize_countries(
                            (cand_old.raw_tmdb or {}).get("production_countries")
                            or (lrec.get("countries") if lrec else [])
                        )
                        old_is_asian = (old_ol in ("zh", "cn", "ja", "ko", "th", "tl", "id", "vi", "ms")) or bool(
                            old_oc & {"CN", "TW", "HK", "JP", "KR", "TH", "PH", "ID", "VN", "MY", "SG"}
                        )
                        if old_ol and not old_is_asian and old_votes < 50:
                            old_region_suspect = True
                            old_res = cand_old
                            old_ref_score = 0.88 + min(math.log10(old_votes + 1) / 4.0, 1.0) * 0.05
                            break
                    return cand_old
                if ct == media_type:
                    old_res = cand_old

        # --- Step B: L1 离线主库标题检索 + 无年份歧义/跨年跨区保护 + L2 半命中跳板 ---
        l2_douban_hint = None  # (douban_id, title_zh, title_orig, year)
        l1_candidates: dict[int, tuple[float, float, ResolvedMedia, bool]] = {}
        ra_cands: dict[int, tuple[float, ResolvedMedia]] = {}  # 仅别名通道召回、待在线复核的候选（回落用）
        if queries and self.meta.enabled:
            for q, _, y in queries[:3]:
                hits = self.meta.search_title(q, year=y, media_type=media_type, limit=8)
                for rec in hits:
                    rec_titles = [
                        t for t in [
                            rec.get("title_tmdb_zh"), rec.get("title_douban_zh"),
                            rec.get("title_en"), rec.get("title_original"), rec.get("title_best_zh"),
                        ] + (rec.get("aliases") or []) if t
                    ]
                    sim = title_sim(q, rec_titles, is_tv=is_tv)
                    ry = rec.get("year")
                    yr_ok = (not y) or (not ry) or (abs(y - ry) <= 1) or (is_tv and y > ry) or (is_rerelease and sim >= 0.92)
                    if sim < 0.88 or not yr_ok:
                        continue

                    # 电影若带精确年份但离线库差 1 年，或显式地区/亚洲 VOD 与候选产地冲突，不允许在 L1/L2 直接抢跑
                    rec_ol = (rec.get("original_language") or "").lower()
                    rec_oc = _normalize_countries(rec.get("countries"))
                    rec_is_asian = (rec_ol in ("zh", "cn", "ja", "ko", "th")) or bool(rec_oc & {"CN", "TW", "HK", "JP", "KR", "TH"})
                    exact_yr_ok = (is_tv or (not y) or (ry == y))
                    region_safe = (not plat_hint or not plat_hint.get("is_asian_vod") or rec_is_asian)
                    if plat_hint and plat_hint.get("explicit_region"):
                        s_langs = plat_hint.get("strict_langs") or set()
                        s_countries = plat_hint.get("strict_countries") or set()
                        if (rec_ol or rec_oc) and not ((s_langs and rec_ol in s_langs) or (s_countries and bool(rec_oc & s_countries))):
                            region_safe = False
                    votes_safe = (is_tv or (rec.get("tmdb_votes") or 0) >= 5 or (rec.get("douban_votes") or 0) >= 50)
                    # 仅由发布别名通道（从文件名提炼）召回的候选证据偏弱：TMDB 可用时不得直接 L1 定案，
                    # 交给在线复核；在线也找不到时才回落采用（ra_cands，见 Step D 之后）。
                    via_ra = bool(rec.get("_via_release_alias")) and not (y and ry and ry == y)
                    can_shortcut = (exact_yr_ok and region_safe and votes_safe and not via_ra) or (not self.tmdb.enabled)

                    if rec.get("tmdb_id"):
                        rtid = int(rec["tmdb_id"])
                        if old_tmdb_id and rtid == old_tmdb_id:
                            continue
                        cand = self._build_from_local(
                            rec, queries, plat_hint, local_season_counts,
                            "fixed", f"L1离线标题命中({q}, sim={sim:.2f})",
                            is_rerelease=is_rerelease, explicit_seasons=explicit_seasons, score=sim,
                        )
                        if cand and not cand.risks and not cand.fatal_risks:
                            y_bonus = 0.25 if (y and ry == y) else (0.12 if (y and ry and abs(y - ry) == 1) else 0.0)
                            cl_bonus = self._cross_lingual_adjust(queries, cand.all_titles, is_tv=is_tv)
                            # 中英双名互验守卫：输入同时给出中英文名，但离线候选另一语种严重不符（如港剧《天命》撞韩剧《天命 The Fugitive of Joseon》），
                            # 严禁在 L1 离线直接定案，交由在线 TMDB 多语种联合搜索裁决！
                            cand_shortcut = can_shortcut and not (cl_bonus < 0 and self.tmdb.enabled)
                            reg_bonus = 0.10 if (plat_hint and plat_hint.get("is_asian_vod") and rec_is_asian) else 0.0
                            rec_votes = int(rec.get("tmdb_votes") or 0)
                            v_bonus = min(math.log10(rec_votes + 1) / 4.0, 1.0) * 0.05 if not is_tv else 0.0
                            rank_sc = sim * 0.75 + y_bonus + cl_bonus + reg_bonus + v_bonus
                            cand.score = rank_sc
                            if rtid not in l1_candidates or rank_sc > l1_candidates[rtid][0]:
                                l1_candidates[rtid] = (rank_sc, sim, cand, cand_shortcut, rec_votes)
                            if via_ra and not cand_shortcut and (rtid not in ra_cands or rank_sc > ra_cands[rtid][0]):
                                ra_cands[rtid] = (rank_sc, cand)
                    elif rec.get("imdb_id") and can_shortcut:
                        self.meta.inc_stat("l2_bridge_hits")
                        r = self._resolve_by_imdb(
                            rec["imdb_id"], media_type, old_tmdb_id, queries, plat_hint, local_season_counts, False,
                            is_rerelease=is_rerelease, explicit_seasons=explicit_seasons,
                        )
                        if r and not r.risks and not r.fatal_risks:
                            r_yr_ok = is_tv or (not file_year) or (not r.year) or (r.year == file_year)
                            if r_yr_ok:
                                r.note = f"L2离线IMDb跳板({rec['imdb_id']}) -> {r.note}"
                                return r
                    elif l2_douban_hint is None and rec.get("douban_id") and can_shortcut:
                        l2_douban_hint = (
                            rec.get("douban_id"),
                            rec.get("title_douban_zh") or rec.get("title_best_zh"),
                            rec.get("title_original") or rec.get("title_en"),
                            ry,
                        )

        if l1_candidates:
            ranked_l1 = sorted(l1_candidates.values(), key=lambda x: x[0], reverse=True)
            top_sc, top_sim, top_cand, top_can_shortcut, top_votes = ranked_l1[0]
            if top_can_shortcut:
                if len(ranked_l1) == 1:
                    return top_cand
                sec_sc, _, _, _, sec_votes = ranked_l1[1]
                l1_votes_dom = (
                    not is_tv
                    and bool(file_year)
                    and not (plat_hint and plat_hint.get("is_asian_vod"))
                    and top_votes >= 150
                    and top_votes >= max(sec_votes, 1) * 8
                )
                if (file_year and (top_sc - sec_sc) >= 0.06) or (top_sc - sec_sc) >= 0.12 or l1_votes_dom:
                    return top_cand
                if not self.tmdb.enabled:
                    top_cand.risks.append("无年份同名歧义(离线多候选并列)")
                    top_cand.fatal_risks.append("无年份同名歧义(离线多候选并列)")
                    top_cand.status = "review"
                    return top_cand

        # --- Step C: 负缓存检查（仅无旧 ID、离线未命中、且未开启 ignore_neg_cache 时生效） ---
        if not old_res and not l2_douban_hint and not ra_cands and not ignore_neg_cache and queries:
            ck = _make_neg_cache_key(media_type, queries, file_year)
            if ck and self.meta.is_negative_cached(ck):
                return None

        # --- Step D: L3 在线 TMDB 多语种联合搜索（融合 L2 豆瓣跳板词） ---
        search_queries = list(queries)
        if l2_douban_hint:
            self.meta.inc_stat("l2_bridge_hits")
            _, lzh, lorig, lyr = l2_douban_hint
            if lorig:
                search_queries.insert(0, (lorig, "en-US", lyr or file_year))
            if lzh:
                search_queries.insert(0, (strip_season_title(lzh) if is_tv else lzh, "zh-CN", lyr or file_year))

        if is_tv:
            sc, sim, new_tid, hit_note, is_ambig = self._search_tmdb_tv(
                search_queries, plat_hint, local_season_counts, orig_queries=queries
            )
        else:
            sc, sim, new_tid, hit_note, is_ambig = self._search_tmdb_movie(
                search_queries, plat_hint=plat_hint, orig_queries=queries
            )

        cand_res = None
        if new_tid and sc >= MATCH_THRESHOLD and new_tid != old_tmdb_id:
            nd = self.tmdb.tv_details(new_tid) if is_tv else self.tmdb.movie_details(new_tid)
            if nd:
                nty = tmdb_item_year(nd, is_tv)
                rel_years = self.tmdb.release_years(nd) if not is_tv else set()
                movie_yr_ok = (
                    is_tv
                    or (not file_year)
                    or (not nty)
                    or abs(file_year - nty) <= 1
                    or any(abs(file_year - ry) <= 1 for ry in rel_years)
                    or (is_rerelease and sim >= 0.92 and file_year >= nty)
                    or any(str(file_year) in t for t in self.tmdb.all_titles(nd, is_tv=False))
                )
                if movie_yr_ok:
                    layer = "L2_bridge" if l2_douban_hint else "L3_online"
                    ambig_msg = "同名同年歧义(多候选并列)" if file_year else "无年份同名歧义(多候选并列)"
                    ambig_list = [ambig_msg] if is_ambig else None
                    cand_res = self._finalize_from_tmdb(
                        nd, is_tv, queries, plat_hint, local_season_counts,
                        "fixed", f"在线TMDB匹配({hit_note}, sc={sc:.2f})", layer,
                        hint_douban_id=(l2_douban_hint[0] if l2_douban_hint else None),
                        hint_douban_zh=(l2_douban_hint[1] if l2_douban_hint else None),
                        allow_writeback=(not is_ambig),
                        is_anchored=False,
                        is_rerelease=is_rerelease,
                        explicit_seasons=explicit_seasons,
                        score=sc,
                        extra_fatal=ambig_list,
                    )

        # 若原 ID 存在风险，或属于“亚洲平台绑冷门非亚洲旧ID”软怀疑，比较新候选是否显著更优
        if old_res is not None:
            if old_region_suspect:
                if cand_res and not cand_res.risks and not cand_res.fatal_risks and sim >= MOVIE_FIX_MIN_SIM and sc >= old_ref_score + 0.08:
                    cand_ol = ((cand_res.raw_tmdb or {}).get("original_language") or "").lower()
                    cand_oc = _normalize_countries((cand_res.raw_tmdb or {}).get("production_countries"))
                    if cand_ol in ("zh", "cn", "ja", "ko", "th") or bool(cand_oc & {"CN", "TW", "HK", "JP", "KR", "TH"}):
                        cand_res.note = f"亚洲平台纠偏原冷门非亚洲tmdb-{old_tmdb_id} -> {cand_res.note}"
                        return cand_res
                return old_res

            if (
                cand_res
                and len(cand_res.fatal_risks) <= len(old_res.fatal_risks)
                and len(cand_res.risks) < len(old_res.risks)
                and sc >= FIX_MIN_SCORE
            ):
                if is_tv or sim >= MOVIE_FIX_MIN_SIM:
                    cand_res.note = f"修正原tmdb-{old_tmdb_id}[{';'.join(old_res.risks)}] -> {cand_res.note}"
                    if _should_review(cand_res):
                        cand_res.status = "review"
                    return cand_res
            db_res = self._resolve_via_douban_online(
                media_type, queries, plat_hint, local_season_counts,
                cur_res=old_res, is_rerelease=is_rerelease, explicit_seasons=explicit_seasons,
            )
            if db_res:
                return db_res
            if _should_review(old_res):
                old_res.status = "review"
            return old_res

        if cand_res and not cand_res.risks and not cand_res.fatal_risks:
            return cand_res

        # --- Step E: 豆瓣在线复核兜底（当 TMDB 未匹配或仍有风控风险时） ---
        db_res = self._resolve_via_douban_online(
            media_type, queries, plat_hint, local_season_counts,
            cur_res=cand_res, is_rerelease=is_rerelease, explicit_seasons=explicit_seasons,
        )
        if db_res:
            return db_res

        if cand_res:
            if _should_review(cand_res):
                cand_res.status = "review"
            return cand_res

        # --- Step F: 在线 TMDB / 豆瓣均无结果（拼音名、台标名等 TMDB 搜不到的发布名）-> 回落采用别名通道候选 ---
        if ra_cands:
            ranked_ra = sorted(ra_cands.values(), key=lambda x: x[0], reverse=True)
            top_sc, top_ra = ranked_ra[0]
            top_ra.note = f"[发布别名回落] {top_ra.note}"
            if len(ranked_ra) >= 2:
                gap = top_sc - ranked_ra[1][0]
                if not ((file_year and gap >= 0.06) or gap >= 0.12):
                    msg = "同名同年歧义(发布别名多候选并列)" if file_year else "无年份同名歧义(发布别名多候选并列)"
                    top_ra.risks.append(msg)
                    top_ra.fatal_risks.append(msg)
                    top_ra.status = "review"
            return top_ra
        return None

    def _resolve_via_douban_online(
        self,
        media_type: str,
        queries: list,
        plat_hint: Optional[dict],
        local_season_counts: Optional[dict],
        cur_res: Optional[ResolvedMedia] = None,
        is_rerelease: bool = False,
        explicit_seasons: Optional[set[int]] = None,
    ) -> Optional[ResolvedMedia]:
        """豆瓣在线复核：试算阶段禁用回写，强制用原始 queries 跑风控，仅对最终零风险胜出项执行回写。"""
        if not self.douban.enabled or not queries:
            return None
        is_tv = (media_type == "tv")
        cands = self.douban.suggest_candidates(queries, expect_tv=is_tv, plat_hint=plat_hint)
        if not cands:
            return None

        cur_tid = cur_res.tmdb_id if cur_res else None
        cur_fatal_cnt = len(cur_res.fatal_risks) if cur_res else 99
        cur_risk_cnt = len(cur_res.risks) if cur_res else 99
        best_pick = None  # (rank_key, trial, d, did, cn_title, sno)

        for cn_title, dy, regs, did, sno, db_note in cands:
            q_list = [(cn_title, "zh-CN", dy)]
            if is_tv:
                sc, sim, tid, _, _ = self._search_tmdb_tv(q_list, plat_hint, local_season_counts)
            else:
                sc, sim, tid, _, _ = self._search_tmdb_movie(q_list, plat_hint=plat_hint)
            if not tid or sim < 0.85 or sc < FIX_MIN_SCORE or tid == cur_tid:
                continue
            d = self.tmdb.tv_details(tid) if is_tv else self.tmdb.movie_details(tid)
            if not d:
                continue
            d_countries = _normalize_countries(d.get("origin_country") or d.get("production_countries"))
            d_lang = (d.get("original_language") or "").lower()
            region_ok = (not regs) or bool(regs & d_countries) or (bool(regs & {"CN", "TW", "HK"}) and d_lang in ("zh", "cn"))
            if not region_ok:
                continue

            # 关键：试算阶段传原始 queries 跑风控（杜绝豆瓣自证），且 allow_writeback=False 绝不污染主库！
            trial = self._finalize_from_tmdb(
                d, is_tv, queries, plat_hint, local_season_counts,
                "fixed", f"豆瓣复核({db_note}) -> tmdb-{tid} [sc={sc:.2f}]", "L3_online",
                hint_douban_id=did, hint_douban_zh=cn_title, douban_season_no=sno,
                allow_writeback=False,
                is_rerelease=is_rerelease, explicit_seasons=explicit_seasons, score=sc,
            )
            if trial.fatal_risks:
                continue
            bad = any(k in r for r in trial.risks for k in ("年份倒挂", "年份不符", "平台地区冲突", "中文名不符", "标题模糊"))
            if bad:
                continue
            if (len(trial.fatal_risks), len(trial.risks)) < (cur_fatal_cnt, cur_risk_cnt):
                rank_key = (-len(trial.fatal_risks), -len(trial.risks), 1 if (dy and trial.year == dy) else 0, sc)
                if best_pick is None or rank_key > best_pick[0]:
                    best_pick = (rank_key, trial, d, did, cn_title, sno)

        if not best_pick:
            return None

        _, win_res, win_d, win_did, win_cn, win_sno = best_pick
        # 延后挂载回写载荷（仅在最终定案且文件移动成功后由 executor 统一提交，绝不提前污染主库）
        if not win_res.risks and not win_res.fatal_risks and self.meta.writeback:
            votes = int(win_d.get("vote_count") or 0)
            if votes >= self.writeback_min_votes:
                ext = win_d.get("external_ids") or {}
                t_zh, t_en, t_orig = extract_tmdb_titles_by_tier(win_d, is_tv)
                ol = (win_d.get("original_language") or "").lower()
                d_countries = _normalize_countries(win_d.get("origin_country") or win_d.get("production_countries"))
                genre_names = [g.get("name") for g in (win_d.get("genres") or []) if isinstance(g, dict) and g.get("name")]
                win_res.pending_writeback = self._build_writeback_payload(
                    d=win_d, is_tv=is_tv, t_zh=t_zh,
                    db_zh=(strip_season_title(win_cn) if is_tv else win_cn),
                    t_en=t_en, t_orig=t_orig, yr=win_res.year,
                    imdb_id=win_res.imdb_id, db_id=win_did, tvdb_id=ext.get("tvdb_id"),
                    ol=ol, countries=d_countries, genre_names=genre_names,
                    locked=False, season_no=win_sno,
                )
        return win_res
