# -*- coding: utf-8 -*-
"""文件名解析、季集号/画质提取、平台线索识别、电影/剧集文件规范重命名与字幕绑定。"""

import difflib
import os
import re
import unicodedata
from datetime import datetime
from typing import Any, Optional

from .textnorm import (
    RE_HANGUL,
    RE_KANA,
    extract_sequel_num,
    norm,
    strip_diacritics,
    to_simplified,
)

# 剧集画质分类目录
Q_1080 = "1080p"
Q_2160_HDR = "2160p.hdr"
Q_2160_DV = "2160p.dv"
Q_2160_SDR = "2160p"

VIDEO_EXTS = {
    ".mkv", ".mp4", ".ts", ".m2ts", ".avi", ".wmv", ".mov",
    ".flv", ".rmvb", ".webm", ".m4v",
}
SUB_EXTS = {".srt", ".ass", ".ssa", ".sup", ".sub", ".idx", ".vtt"}
DISC_EXTS = {".iso", ".img"}
ARCHIVE_EXTS = {".rar", ".zip", ".7z"}
PROTECT_EXTS = DISC_EXTS | ARCHIVE_EXTS
DISC_DIRS = {"BDMV", "VIDEO_TS", "CERTIFICATE"}

CN_NUM = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
CN_NUM_CHARS = "零〇一二两三四五六七八九十百"


def _max_valid_year() -> int:
    return datetime.now().year + 1


def _is_valid_release_year(y: int) -> bool:
    return 1895 <= y <= _max_valid_year()


def _is_year_like_ep(val: int) -> bool:
    return 1900 <= val <= 2099


# 无条件技术/编码/平台截断词（移除易误伤真实片名的 complete/extended/unrated/uncut/remastered/friday/vision/stan/mango/hybrid/bbc/itv/internal/pal/dvd，交由上下文版 EDITION_TAIL_RE 处理）
STOP_RE = re.compile(
    r"(?i)(?<![a-z0-9])("
    r"2160[pi]|1080[pi]|720p|576[pi]|480[pi]|4k|uhd|web-?dl|webdl|webrip|blu-?ray|bdrip|brrip|bdmv|remux|hdtv|hdrip|"
    r"dvd-?rip|dvd-?remux|dvd-?scr|dvd[59]|dvdr|ntsc|sdtv|pdtv|tvrip|vhsrip|ldrip|"
    r"x26[45]|h[ .]?26[45]|hevc|avc|av1|hi10p?|hdr\d*\+?|hlg|sdr|dv|dovi|dolby|edr|10-?bit|8-?bit|"
    r"ddp?[ .]?\d|dd\+\d|e-?ac-?3|ac3|dts|hdma|aac|atmos|truehd|flac|lpcm|"
    r"proper|repack\d*|hfr|\d+fps|open[ ._-]?matte|criterion|"
    r"iqiyi|iqy|amzn|dsnp|dscp|hmax|atvp|hulu|netflix|nf|yk|youku|tx|tencent|wetv|mgtv|sohu|migu|cctv|"
    r"baha|b-global|bili|bilibili|viki|viu|viutv|mytvsuper|mytvs|tvb|hkatv|hkopentv|nowtv|"
    r"myvideo|kktv|linetv|hami|catchplay|litv|gtv|settv|ftv|ttv|ctv|pts|gagaoolala|"
    r"globoplay|tving|wavve|coupang|peacock|pcok|crav|hgtv|u-next|fod|tver|abema|wowow|nhk|at-x|bs11|"
    r"crunchyroll|funimation|hidive|vudu|itunes|pmtp|paramount|ch4|skyf1(?:hd|uhd)?"
    r")(?![a-z0-9])"
)

# 易与片名冲突的版本/制式/平台词，仅在末尾或紧跟年份/季号/技术参数时截断（保护 A Complete Unknown / Uncut Gems / Freaky Friday / Pal Joey 等）
EDITION_TAIL_RE = re.compile(
    r"(?i)(?<![a-z0-9])(?:"
    r"complete[ ._-]+(?:series|seasons?|collection|pack|boxset)|"
    r"(?:complete|extended|unrated|uncut|remastered|director'?s?[ ._-]?cut|theatrical|special[ ._-]?edition|imax|"
    r"friday|vision|stan|mango|hybrid|internal|bbc|itv|pal|secam|dvd)"
    r"(?=\s*(?:$|(?:19|20)\d{2}\b|s\d{1,2}\b|2160|1080|720|576|480|4k|uhd|ntsc|pal|secam|web|blu|bd|remux|hdtv|sdtv|pdtv|dvd|"
    r"x26|h26|hevc|avc|av1|hdr|dv\b|dovi|ddp?[ .]?\d|dd\+|ac3|dts|aac|flac|lpcm|mp3))"
    r")(?![a-z0-9])"
)

RERELEASE_HINT_RE = re.compile(
    r"(?i)(?:4k\s*修复|修复版|重映版?|remastered|re-?release|restored|criterion|imax\s*重映|anniversary)"
)

# 季范围（如 S01-S10 / S01-05 / Season 1-5），严格排除 'S2 - 05' 这类“季 + 集号”写法
SEASON_RANGE_RE = re.compile(
    r"(?i)(?<![a-z0-9])(?:"
    r"s0?\d{1,2}\s*[-~]\s*s0?\d{1,2}|"
    r"s0?\d{1,2}[-~]0?\d{1,2}|"
    r"season[ ._-]?\d{1,2}\s*[-~]\s*season[ ._-]?\d{1,2}|"
    r"season[ ._-]?\d{1,2}[-~]\d{1,2}"
    r")(?!\d)"
)

SEASON_EP_MULTI_RE = re.compile(
    r"(?i)(?<![a-z0-9])s(\d{1,4})[ ._-]*e[p]?(\d{1,4})(?:[ ._-]*(?:-|to|&)?[ ._-]*e[p]?(\d{1,4})|[-~](\d{1,4}))?(?!\d)"
)
SEASON_EP_RE = re.compile(r"(?i)(?<![a-z0-9])s(\d{1,4})[ ._-]*e[p]?(\d{1,4})(?!\d)")
STRICT_STD_SE_RE = re.compile(r"(?i)(?:^|[ ._\-\[\(])S\d{2,3}E\d{2,4}(?:$|[^0-9])")
COMPACT_SE4_RE = re.compile(r"(?i)(?<![a-z0-9])S(0[1-9]|[12]\d)(\d{2})(?=[._ \-]|$)")
SEASON_RE = re.compile(r"(?i)(?<![a-z0-9])(?:s(\d{1,4})(?![0-9])|season[ ._-]?(\d{1,4})(?!\d))")
CN_SEASON_RE = re.compile(r"第\s*([0-9]+|[" + CN_NUM_CHARS + r"]+)\s*季")
CN_EP_RE = re.compile(r"第\s*([0-9]+|[" + CN_NUM_CHARS + r"]+)\s*[集话話期回]")

# EP01-EP02 / E01（排除 WALL-E.2008 这类带连字符前缀或4位年份的误判）
EP_ONLY_RE = re.compile(
    r"(?i)(?<![a-z0-9])(?:ep[ ._-]?(\d{1,4})|(?<!-)e[ ._-]?(\d{1,3}))(?:[-~]e?p?(\d{1,4}))?(?![0-9p])"
)
XEP_RE = re.compile(r"(?i)(?<![0-9a-z])(\d{1,2})x(\d{2,3})(?![0-9])")
# 番剧横杠集号支持 1-4 位（如 One Piece - 1085、柯南 - 1100），校验时排除 1900-2099 年份
ANIME_DASH_EP_RE = re.compile(
    r"(?:\s+-\s+|\s+#)(\d{1,4})(?:v\d)?(?:\s*[-~]\s*(\d{1,4})(?:v\d)?)?(?=\s|$|\.|\[|\()"
)
# 特别篇 / OVA / OAD / 番外（映射到 S00；英文 special 必须带数字，避免误伤 Special Correspondents 等片名）
SPECIAL_DIR_RE = re.compile(r"(?i)^(?:specials?|sps?|ova|oad|oav|特典|番外篇?|特别篇|特別篇)$")
SPECIAL_RE = re.compile(
    r"(?i)(?:"
    r"(?<![a-z0-9])(?:sp|ova|oad|oav|special)[ ._-]?(\d{1,3})(?![0-9a-z])|"
    r"(?<![a-z0-9])(?:特别篇|特別篇|番外篇?)[ ._-]?(\d{0,3})(?![0-9a-z])|"
    r"(?:\s+-\s+|\s+#)(?:sp|ova|oad|oav)(?:[ ._-]?(\d{1,3}))?(?=\s|$|\.|\[|\()"
    r")"
)
# 支持 YYYY.MM.DD / YYYY-MM-DD 以及无分隔符 8 位 YYYYMMDD（常见国内综艺命名）
DATE_EP_RE = re.compile(
    r"(?<!\d)(19\d{2}|20\d{2})(?:[.\-_ ](0[1-9]|1[0-2])[.\-_ ](0[1-9]|[12]\d|3[01])|(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01]))(?!\d)"
)
YEAR_RE = re.compile(r"(?<!\d)(19\d{2}|20\d{2})(?!\d)")
CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
CJK_RUN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff][\u3400-\u4dbf\u4e00-\u9fff0-9·:：！!？?，,、\- ]*")
JA_RUN_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff0-9ー・：:！!？?\- ]*[\u3040-\u30ff][\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff0-9ー・：:！!？?\- ]*")
KO_RUN_RE = re.compile(r"[\uac00-\ud7af0-9:：！!？?\- ]*[\uac00-\ud7af][\uac00-\ud7af0-9:：！!？?\- ]*")

# 域名剥离：带 http/www 前缀允许常见 TLD；裸域名严格要求 >=4 字符主体 + 安全 TLD + 右边界（防误伤 The.Conjuring / The.Mentalist / Call.Me / Kill.La.Kill）
DOMAIN_RE = re.compile(
    r"(?i)(?<![a-z0-9])(?:"
    r"(?:https?://|www\.)[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?\.(?:com|net|org|cc|tv|me|xyz|top|vip|cn|la|io|pw|info|biz|co)(?![a-z0-9])(?:/[^\s\[\]【】]*)?|"
    r"[a-z0-9][a-z0-9-]{2,29}[a-z0-9]\.(?:com|net|org|cc|xyz|top|vip|cn|pw|info|biz)(?![a-z0-9])"
    r")"
)
SITE_WATERMARK_RE = re.compile(
    r"(?i)(?:"
    r"阳光电影|電影天堂|电影天堂|高清剧集网|高清电影网|人人影视|BT之家|飘花电影网?|6v电影|片源网|龙部落|"
    r"最新电影|迅雷电影|蓝光网|茶杯狐|低端影视|音范丝|布谷TV|磁力天堂|电影港|小调网|精品电影|"
    r"韩剧TV|美剧天堂|日剧跑|追剧吧|电影下载|首发|高清首发|无水印|极速版"
    r")"
)
BRACKET_WATERMARK_RE = re.compile(
    r"[\[【][^\]】]*(?:www\.|\.(?:com|net|org|cc|tv|me|xyz|top|vip|cn)|阳光电影|电影天堂|高清剧集网|高清电影网|人人影视|BT之家|飘花|6v电影|片源网|龙部落|音范丝|布谷TV|电影港|茶杯狐)[^\]】]*[\]】]",
    re.I,
)
LEADING_CHANNEL_PREFIX_RE = re.compile(
    r"(?i)^(?:cctv(?:4k|8k|\d{1,2}\+?)?|dftv|viutv|tvb|mytvsuper|nhk|wowow|bs11|at-x|"
    r"kbs\d?|sbs|mbc|jtbc|tvn|ocn|ena|btv|jstv|zjtv|hntv|grt|pts|ftv|ttv|ctv|settv|gtv)[._\-\s]+(.+)$"
)
# 显式地区/语种类型前缀（如 "韩剧.好医生"、"韩剧：绿洲"、"日本电影 xxx"）：剥离后让中文片名干净参与检索，同时由 detect_platform_hints 保留强产地约束
LEADING_REGION_PREFIX_RE = re.compile(
    r"^(?:韩剧|韓劇|日剧|日劇|美剧|美劇|英剧|英劇|港剧|港劇|台剧|台劇|泰剧|泰劇|"
    r"国产剧|國產劇|陆剧|陸劇|内地剧|內地劇|华语剧|華語劇|"
    r"韩国电影|韓國電影|日本电影|日本電影|美国电影|美國電影|英国电影|英國電影|"
    r"香港电影|香港電影|台湾电影|台灣電影|泰国电影|泰國電影|印度电影|印度電影|菲律宾电影|菲律賓電影)"
    r"[\s.：:·_\-]+(.+)$"
)

CN_JUNK_RE = re.compile(
    r"全\s*\d+\s*[集话話期]|第\s*[0-9" + CN_NUM_CHARS + r"]+\s*[季集话話部期回]|"
    r"国语|國語|粤语|粵語|国粤|国配|台配|港配|中字|中英|双语|雙語|特效|字幕|简繁|簡繁|内封|內封|内嵌|官方|中文|"
    r"高码|高碼|杜比视界|杜比|臻彩|完结|完結|未删减|未刪減|导演剪辑版|加长版|收藏版|修复版|4K修复|重映版?|蓝光|高清|超清|版本?$"
)
RE_SEASON_STRIP = re.compile(
    r"(?i)(?:[\s:：·\-]*第[一二两三四五六七八九十0-9]{1,3}[季部篇](?:[\s\(（][^\)）]{0,12}[\)）])?|"
    r"[\s:：\-]*\bseason\s*\d{1,2}\b|[\s:：\-]*\bs0?\d{1,2}\b)$"
)
CN_TAIL_SEASON_RE = re.compile(r"^(.+?[\u3400-\u4dbf\u4e00-\u9fff])\s*([2-9]|1[0-5])$")

IMDB_ID_RE = re.compile(r"(?i)(?<![a-z0-9])(tt\d{6,9})(?!\d)")
TMDB_ID_DIR_RE = re.compile(r"(?i)(?:[\{\[\(]?\s*tmdb(?:id)?\s*[-=:]\s*(\d+)\s*[\}\]\)]?)")
TVDB_ID_DIR_RE = re.compile(r"(?i)(?:[\{\[\(]?\s*tvdb(?:id)?\s*[-=:]\s*(\d+)\s*[\}\]\)]?)")
DOUBAN_ID_DIR_RE = re.compile(r"(?i)(?:[\{\[\(]?\s*douban(?:id)?\s*[-=:]\s*(\d+)\s*[\}\]\)]?)")
TMDB_ID_NFO_RE = re.compile(
    r"(?i)<tmdbid>\s*(\d+)\s*</tmdbid>|<uniqueid[^>]*type=[\"']tmdb[\"'][^>]*>\s*(\d+)\s*</uniqueid>"
)
TVDB_ID_NFO_RE = re.compile(
    r"(?i)<tvdbid>\s*(\d+)\s*</tvdbid>|<uniqueid[^>]*type=[\"']tvdb[\"'][^>]*>\s*(\d+)\s*</uniqueid>"
)
DOUBAN_ID_NFO_RE = re.compile(
    r"(?i)<doubanid>\s*(\d+)\s*</doubanid>|<uniqueid[^>]*type=[\"']douban[\"'][^>]*>\s*(\d+)\s*</uniqueid>|douban\.com/subject/(\d+)"
)
MOVIE_SAMPLE_RE = re.compile(r"(?i)(?:^|[ ._\-\[/\\])sample(?:$|[ ._\-\]/\\])")
MOVIE_PART_RE = re.compile(r"(?i)(?:^|[ ._\-\[(])(?:cd|disc|disk|part|pt)[ ._-]?([1-9])(?=$|[ ._\-\])])")

INTERNAL_DIR_RE = re.compile(
    r"(?i)^(?:"
    r"s\d{1,4}(?:$|[ ._-].*)|"
    r"season[ ._-]*\d{1,4}(?:$|[ ._-].*)|"
    r"specials?|sps?|ova|oad|oav|nc|ncop\d*|nced\d*|extras?|bonus|featurettes?|特典|番外篇?|特别篇|特別篇|"
    r"subs?|subtitles?|fonts?|bdmv|certificate|video_ts|menus?|proof|scans?|sample|trailers?|"
    r"deleted[ ._-]?scenes|behind[ ._-]?the[ ._-]?scenes|interviews?|shorts?|other|ost|art|posters?|壁纸|海报|幕后|"
    r"1080[pi]|2160p(?:\.(?:hdr|dv))?|720p|4k|uhd|hdr|dv|remux|"
    r"(?:cd|disc|disk|dvd|vol\.?|part)[ ._-]*\d{1,2}|"
    r"第\s*[0-9零〇一二两三四五六七八九十百]+\s*[季部](?:$|[\s._\-].*)"
    r")$"
)
EXTRA_DIR_RE = re.compile(
    r"(?i)^(?:sample|trailers?|featurettes?|extras?|behind[ ._]the[ ._]scenes|"
    r"deleted[ ._]scenes|nc|ncop\d*|nced\d*|creditless|menus?|promos?|"
    r"花絮|预告|特辑|彩蛋|pv\d*)$"
)
_EXTRA_FILE_STRICT_RE = re.compile(
    r"(?i)(?:^|[ ._\-\[])(sample|ncop\d*|nced\d*|creditless|pv\d*)(?:$|[ ._\-\]])"
)
_EXTRA_FILE_LOOSE_RE = re.compile(
    r"(?i)(?:^|[ ._\-\[])(sample|trailers?|featurettes?|extras?|behind[ ._]the[ ._]scenes|"
    r"deleted[ ._]scenes|ncop\d*|nced\d*|creditless|menus?|promos?|"
    r"花絮|预告|特辑|彩蛋|pv\d*)(?:$|[ ._\-\]])"
)
_TECH_INNER_RE = re.compile(
    r"(?i)(?:(?<![a-z0-9])(?:"
    r"2160p|1080[pi]|720p|576p|480p|4k|uhd|web-?dl|webdl|webrip|blu-?ray|bdrip|remux|"
    r"x26[45]|h[ .]?26[45]|hevc|avc|av1|hi10p?|10-?bit|8-?bit|aac|flac|dts|ddp|atmos|truehd|"
    r"dual[ ._-]?audio|english[ ._-]?dub|repack\d*|proper|hybrid|hdr\d*|dovi|sdr|hlg|"
    r"u-next|amzn|dsnp|dscp|atvp|hmax|wavve|peacock|hgtv|crav|bilibili|tvb|kktv|wetv"
    r")(?![a-z0-9])|"
    r"^(?:bd|web|dual|multi|subbed|dubbed|raw|cr|nf|dv|hdr|hfr|60fps)$)"
)
_INVISIBLE_CHARS_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff\u2421\x00-\x1f\x7f]")
_SPECIAL_SPACES_RE = re.compile(r"[\u00a0\u2000-\u200a\u3000]")
_KANA_RE = RE_KANA
_KANA_HANGUL_RE = re.compile(r"[\u3041-\u3096\u30a1-\u30fa\uac00-\ud7af]")
_NON_LATIN_RE = re.compile(r"[^\x00-\u024f\u1e00-\u1eff\u2000-\u206f]")
_STRIP_CN_BRACKET_RE = re.compile(r"^[\[【]([^\]】]*[\u3400-\u4dbf\u4e00-\u9fff][^\]】]*)[\]】][ ._-]*(.+)$")
_STRIP_CN_TAG_RE = re.compile(r"[\[【\(（][^\]】\)）]*[\u3400-\u4dbf\u4e00-\u9fff][^\]】\)）]*[\]】\)）]")
_STRIP_CN_NO_TITLE_RE = re.compile(
    r"^(?:CCTV\.?Lu\.?Tian\.?Dian\.?Ying\.?Yuan|"
    r"S\d{1,2}[._ -]?E[Pp]?\d{1,4}|"
    r"(?:19|20)\d\d[ ._-]+(?:S\d|1080|2160|720|480|BluRay|Blu-ray|WEB|HDTV|DVD|REMUX)|"
    r"(?:1080|2160|720|480)[pi]|Blu-?Ray|WEB-?DL|WEBRip|HDTV|DVDRip|REMUX)",
    re.I,
)
_STRIP_CN_TECH_TOK_RE = re.compile(
    r"^(?:1080[pi]|2160p|720p|480p|4K|UHD|HD|BD|DVD|WEB|HDTV|BluRay|Blu-ray|REMUX|Ultra|V\d+|S\d{1,2}[._-]?E[Pp]?\d{1,4}|"
    r"Repack|Proper|Extended|Uncut|Remastered|HDR10\+?|HDR|HLG|SDR|DV|DoVi|\d+Audios?|"
    r"x264|x265|H264|H265|HEVC|AVC|AV1|AAC|AC3|DTS|TrueHD|Atmos|FLAC|LPCM|DDP|DD)$",
    re.I,
)
_TECH_SPLIT_RE = re.compile(
    r"(?:^|[ ._\-\[\(])(?:2160p|1080[pi]|720p|576p|480p|UHD|Blu-?Ray|BDRip|WEB-?DL|WEBRip|HDTV|DVDRip|REMUX|HEVC|AVC|AV1|x26[45]|H\.?26[45]|DTS|TrueHD|Atmos|LPCM|FLAC)(?:$|[ ._\-\]\)])",
    re.I,
)


def cn2int(s: str) -> int:
    if s.isdigit():
        return int(s)
    total = 0
    if "百" in s:
        a, _, s = s.partition("百")
        total += CN_NUM.get(a, 1) * 100
    if "十" in s:
        a, _, b = s.partition("十")
        total += (CN_NUM.get(a, 1) if a else 1) * 10
        s = b
    v = 0
    for ch in s:
        v = v * 10 + CN_NUM.get(ch, 0)
    return total + v


def _valid_season(val: Any) -> bool:
    try:
        v = int(val)
        return (0 <= v <= 250) or (1950 <= v <= 2099)
    except (TypeError, ValueError):
        return False


def strip_ext(name: str) -> str:
    root, ext = os.path.splitext(name)
    return root if ext.lower() in VIDEO_EXTS | SUB_EXTS else name


def _extract_date_ep(text: str) -> tuple[Optional[re.Match], Optional[str]]:
    m = DATE_EP_RE.search(text)
    if not m:
        return None, None
    yr = int(m.group(1))
    if not _is_valid_release_year(yr):
        return None, None
    mm = m.group(2) or m.group(4)
    dd = m.group(3) or m.group(5)
    return m, f"{m.group(1)}-{mm}-{dd}"


def _iter_ep_only(text: str):
    """迭代合法的 EP01/E01 匹配（过滤 1900-2099 年份误判，如 WALL-E.2008）。"""
    for m in EP_ONLY_RE.finditer(text):
        g1 = m.group(1) or m.group(2)
        if not g1:
            continue
        v1 = int(g1)
        if _is_year_like_ep(v1):
            continue
        g2 = m.group(3)
        v2 = int(g2) if g2 else None
        if v2 is not None and _is_year_like_ep(v2):
            v2 = None
        yield m, v1, v2


def _iter_anime_dash_ep(text: str):
    """迭代合法的番剧横杠集号（支持 1-4 位如 1085，过滤 1900-2099 年份）。"""
    for m in ANIME_DASH_EP_RE.finditer(text):
        v1 = int(m.group(1))
        if _is_year_like_ep(v1):
            continue
        v2 = int(m.group(2)) if m.group(2) else None
        if v2 is not None and _is_year_like_ep(v2):
            v2 = None
        yield m, v1, v2


def strip_season_title(title: Optional[str]) -> Optional[str]:
    if not title:
        return None
    s = RE_SEASON_STRIP.sub("", title.strip()).strip()
    return s or title.strip()


def is_valid_zh_title(nm: Optional[str], orig_lang: str = "") -> bool:
    nm = (nm or "").strip()
    if not nm or not CJK_RE.search(nm):
        return False
    if _KANA_HANGUL_RE.search(nm) and (orig_lang in ("ja", "ko") or not re.search(r"[\u4e00-\u9fff]{2,}", nm)):
        return False
    return True


def is_latin_title(nm: Optional[str]) -> bool:
    nm = (nm or "").strip()
    return bool(nm and re.search(r"[A-Za-z0-9]", nm) and not _NON_LATIN_RE.search(nm))


def _token_set_sim(a: str, b: str) -> float:
    """词序无关的词袋相似度（解决 Gabai Granny vs Granny Gabai 这类英文译名词序颠倒）。"""
    ta = [t for t in re.split(r"[^0-9a-z]+", strip_diacritics(a or "").lower()) if t and t not in ("the", "a", "an", "of")]
    tb = [t for t in re.split(r"[^0-9a-z]+", strip_diacritics(b or "").lower()) if t and t not in ("the", "a", "an", "of")]
    if len(ta) < 2 or len(tb) < 2:
        return 0.0
    if sorted(ta) == sorted(tb):
        return 0.95
    sa, sb = set(ta), set(tb)
    inter = len(sa & sb)
    union = len(sa | sb)
    return (inter / union) * 0.90 if union else 0.0


def title_sim(query: str, titles: list[str], is_tv: bool = False) -> float:
    """统一繁简/去变音相似度比对，内置词序无关词袋匹配、括注引号别名拆解与续集序号守卫。"""
    q = norm(query)
    if not q:
        return 0.0
    q_base, q_seq = extract_sequel_num(query)
    # 拆解 TMDB 英文译名中的括注/引号副名，如 'Yamazaki Ichimon ... (or "The Y-Team")' -> 追加 'The Y-Team'
    expanded_titles: list[str] = []
    for t in titles:
        if not t:
            continue
        expanded_titles.append(t)
        for qm in re.findall(r'["“]([^"”]{3,60})["”]', str(t)):
            expanded_titles.append(qm)
    best = 0.0
    for t in expanded_titles:
        nt = norm(t)
        if not nt:
            continue
        raw_sim = 1.0 if nt == q else max(
            difflib.SequenceMatcher(None, q, nt).ratio(),
            _token_set_sim(query, t),
        )
        if raw_sim > 0.50 and raw_sim < 1.0:
            t_base, t_seq = extract_sequel_num(t)
            if q_seq is not None and t_seq is not None and q_seq != t_seq:
                if q_base and t_base and difflib.SequenceMatcher(None, q_base, t_base).ratio() >= 0.72:
                    raw_sim = min(raw_sim, 0.50)
            elif (q_seq is None) != (t_seq is None):
                seq_val = q_seq if q_seq is not None else t_seq
                if seq_val is not None and seq_val >= 2 and q_base and t_base:
                    if difflib.SequenceMatcher(None, q_base, t_base).ratio() >= 0.72:
                        if not is_tv:
                            raw_sim = min(raw_sim, 0.50)
                        elif q_seq is None and t_seq is not None:
                            raw_sim = min(raw_sim, 0.65)
        best = max(best, raw_sim)
    return best


def safe_name(s: str) -> str:
    s = _INVISIBLE_CHARS_RE.sub("", s)
    s = _SPECIAL_SPACES_RE.sub(" ", s)
    table = {"/": "／", "\\": "＼", ":": "：", "*": "＊", "?": "？", '"': "＂", "<": "＜", ">": "＞", "|": "｜"}
    s = "".join(table.get(c, c) for c in s)
    return re.sub(r"\s+", " ", s).strip(" .")


def human_size(n: int) -> str:
    val = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024 or unit == "TB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{val:.1f} TB"


def strip_site_watermarks(name: str) -> str:
    """剥离国内下载站域名、带域名括号标签、OPS 风格 || 音字标签前缀与常见水印前缀。"""
    s = BRACKET_WATERMARK_RE.sub(" ", name)
    s = DOMAIN_RE.sub(" ", s)
    s = SITE_WATERMARK_RE.sub(" ", s)
    # 处理如 "寰亚||富贵兵团||国粤双语/内嵌中英The.Fortune.Code.1990..." / "珠影||乡情||国语无字||Call..."
    if "||" in s and CJK_RE.search(s):
        segs = s.split("||")
        cleaned_segs: list[str] = []
        audio_sub_re = re.compile(
            r"^(?:国粤双语|国语|粤语|双语|多语|无字|简繁中字|简繁|中英|中字|繁字|简字|内封|内嵌|软字幕?|硬字幕?|特效字幕|字幕|SRT|ASS|SUP|[/／\\])+$",
            re.I,
        )
        studio_prefix_re = re.compile(r"^(?:珠影|西影|上影|长影|北影|寰亚|寰宇|美亚|天映|利星|邵氏|嘉禾|永盛|新艺城|德宝|安乐)$")
        for idx, seg in enumerate(segs):
            st = seg.strip()
            if not st:
                continue
            if idx == 0 and studio_prefix_re.match(st):
                continue
            if idx < len(segs) - 1 and audio_sub_re.match(st):
                continue
            # 末段可能将 "国粤双语/内嵌中英" 直接粘贴在英文片名前，剥离前缀音字标签
            if idx == len(segs) - 1:
                st = re.sub(
                    r"^(?:(?:国语|粤语|国粤双语|双语|多语|无字|中字|中英|简繁|繁字|简字|内封|内嵌|软字幕?|硬字幕?|SRT|ASS|SUP|[/／\\])+(?=[A-Za-z0-9]))",
                    "",
                    st,
                    flags=re.I,
                )
            cleaned_segs.append(st)
        if cleaned_segs:
            s = " ".join(cleaned_segs)
    return s


def strip_leading_groups(name: str) -> str:
    """剥离番剧/PT 开头的 [SubsPlease] / 【字幕组】 及 CCTV4K./ViuTV. 台标前缀（防误剥 [REC] 2007 或 [片名].S01E01）。"""
    cur = name.strip()
    stripped_layers = 0
    while stripped_layers < 2:
        m = re.match(r"^\s*[\[【]([^\]】]{1,48})[\]】]\s*(.+)$", cur)
        if not m:
            break
        inner, rest = m.group(1).strip(), m.group(2).strip()
        # 若剩余部分直接是年份、季集号或技术参数（如 [REC] 2007、[Maji de ...].S01E01），括号内本身就是片名，绝不剥离
        rest_head = re.sub(r"[\[\]【】()（）._]", " ", rest).strip()
        if (
            re.match(r"^(?:19|20)\d{2}\b", rest_head)
            or STOP_RE.match(rest_head)
            or SEASON_EP_RE.match(rest_head)
            or SEASON_RE.match(rest_head)
            or COMPACT_SE4_RE.match(rest_head)
            or XEP_RE.match(rest_head)
            or CN_SEASON_RE.match(rest_head)
            or CN_EP_RE.match(rest_head)
            or re.match(r"(?i)^ep?[ ._-]?\d{1,4}\b", rest_head)
        ):
            break
        has_group_kw = bool(
            DOMAIN_RE.search(inner)
            or SITE_WATERMARK_RE.search(inner)
            or re.search(r"(?i)(字幕|压制|壓製|搬运|搬運|raws?|subs?|web|bd|rip|tv|组|組|社|堂|坊|联盟|聯盟|出品)", inner)
        )
        is_group = ((not CJK_RE.search(inner)) and stripped_layers == 0) or has_group_kw
        if is_group and len(norm(rest)) >= 2:
            cur = rest
            stripped_layers += 1
        else:
            break

    # 剥离开头台标前缀（如 CCTV4K. / DFTV. / ViuTV. / TVB.）或显式地区前缀（如 韩剧. / 日剧：），要求剩余部分仍含真实片名
    for pref_re in (LEADING_REGION_PREFIX_RE, LEADING_CHANNEL_PREFIX_RE):
        m_ch = pref_re.match(cur)
        if m_ch:
            rest_ch = m_ch.group(1).strip()
            rest_head = re.sub(r"[\[\]【】()（）._]", " ", rest_ch).strip()
            if (
                len(norm(rest_head)) >= 2
                and not re.match(r"^(?:19|20)\d{2}\b", rest_head)
                and not re.match(r"(?i)^specials?(?:$|\s+(?:(?:19|20)\d{2}\b|s\d|ep?\d|\d{1,3}\b|1080|2160|720|4k|web|hdtv))", rest_head)
                and not STOP_RE.match(rest_head)
                and not SEASON_EP_RE.match(rest_head)
            ):
                cur = rest_ch
    return cur


def strip_tech_brackets(name: str) -> str:
    """剥离 [66862B61] CRC32 及 (2160p NF WEB-DL ...) 等技术参数括号块。"""
    def _repl(m):
        inner = m.group(1).strip()
        if re.fullmatch(r"[0-9A-Fa-f]{8}", inner):
            return " "
        if _TECH_INNER_RE.search(inner):
            return " "
        return m.group(0)
    return re.sub(r"[\[\(]([^\]\)]+)[\]\)]", _repl, name)


def parse_release(raw: str) -> dict[str, Any]:
    """从视频文件名/目录名解析：英文名、中文名、日韩原名、括注别名、年份、季、重映/特别篇提示。"""
    name = unicodedata.normalize("NFKC", strip_ext(raw))
    is_rerelease = bool(RERELEASE_HINT_RE.search(name))
    name = TMDB_ID_DIR_RE.sub(" ", name)
    name = TVDB_ID_DIR_RE.sub(" ", name)
    name = DOUBAN_ID_DIR_RE.sub(" ", name)
    name = strip_site_watermarks(name)
    name = strip_leading_groups(name)
    name = strip_tech_brackets(name)

    alt_en = []
    for pm in re.finditer(r"\(([^()]{3,60})\)", name):
        inner = pm.group(1).strip()
        if not re.fullmatch(r"(?:19|20)\d{2}|[A-Z]{2,3}", inner) and re.search(r"[a-zA-Z]{2,}", inner):
            alt_en.append(inner)

    s = re.sub(r"[\[\]【】()（）{}《》]", " ", name)
    s = re.sub(r"[._]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()

    cut = len(s)
    if re.match(
        r"(?i)^(?:"
        r"\d{1,3}\s*[集话話期回](?:\b|[\s「【\(\-\—_]|$)|"
        r"第\s*[0-9零〇一二两三四五六七八九十百千]+\s*[集话話期回]|"
        r"s\d{1,2}\s*e\d{1,4}(?:\b|[\s\.\-_])|"
        r"ep?\s*\d{1,4}(?:\b|[\s\.\-_「【])"
        r")",
        s,
    ):
        cut = 0

    date_pos = None
    if cut > 0:
        m_date, _ = _extract_date_ep(s)
        if m_date and m_date.start() > 0:
            date_pos = m_date.start()
            cut = min(cut, date_pos)

        for rx in (
            STOP_RE, EDITION_TAIL_RE, SEASON_RANGE_RE, SEASON_EP_RE, COMPACT_SE4_RE,
            SEASON_RE, CN_EP_RE, XEP_RE, SPECIAL_RE,
        ):
            for m in rx.finditer(s):
                if m.start() > 0:
                    if rx in (SEASON_EP_RE, SEASON_RE):
                        g = [x for x in m.groups() if x]
                        if g and not _valid_season(g[0]):
                            continue
                    cut = min(cut, m.start())
                    break

        for m, _, _ in _iter_ep_only(s):
            if m.start() > 0:
                cut = min(cut, m.start())
                break

        for m, _, _ in _iter_anime_dash_ep(s):
            if m.start() > 0:
                cut = min(cut, m.start())
                break

    head = s[:cut]
    # 处理中文季号（如「超級小怪獸第三季.Super.Monsters.2019」或「第一季.Shadow.and.Bone」）：
    # 若中文季号后紧跟英文片名则仅剥离季号字样以保留后续英文名；否则按常规截断。
    m_cns = CN_SEASON_RE.search(head)
    if m_cns:
        tail_after = YEAR_RE.sub(" ", head[m_cns.end():])
        if re.search(r"[a-zA-Z]{2,}", tail_after):
            head = (head[:m_cns.start()] + " " + head[m_cns.end():]).strip()
            head = re.sub(r"\s+", " ", head)
        elif m_cns.start() > 0:
            cut = min(cut, m_cns.start())
            head = s[:cut]
    head = re.sub(r"\s+(?:-\s*)?(?:0\d|\d{2}v\d)\s*$", "", head)

    # 年份提取：限定合理发行年上限（防 Blade Runner 2049 被当发行年），兼容重映双年（Titanic 1997 3D 2012）与前置年份（2023 奥本海默）
    year = None
    year_matches = [m for m in YEAR_RE.finditer(head) if _is_valid_release_year(int(m.group(1)))]
    if len(year_matches) >= 2:
        # 若后一个年份前出现 3D/修复/重映/Remastered 等标记，取前一个真实上映年
        between = head[year_matches[-2].end():year_matches[-1].start()]
        if re.search(r"(?i)\b(?:3d|sbs|hsbs|remaster|repack|hybrid|restored)\b|修复|重映", between):
            if head[:year_matches[-2].start()].strip(" -"):
                year = int(year_matches[-2].group(1))
                head = head[:year_matches[-2].start()]

    if year is None:
        for m in reversed(year_matches):
            if head[:m.start()].strip(" -"):
                year = int(m.group(1))
                head = head[:m.start()]
                break

    # 兼容网盘常见的年份前置格式（如 2023.奥本海默.Oppenheimer.2160p）
    if year is None and year_matches and year_matches[0].start() == 0:
        rest_after = head[year_matches[0].end():].strip(" -")
        if len(norm(rest_after)) >= 2:
            year = int(year_matches[0].group(1))
            head = rest_after

    if year is None and date_pos is None:
        for m in YEAR_RE.finditer(s[cut:]):
            yv = int(m.group(1))
            if _is_valid_release_year(yv):
                year = yv
                break

    # 提取季号（排除 S01-S10 季范围）
    season = None
    s_no_range = SEASON_RANGE_RE.sub(" ", s)
    m = SEASON_RE.search(s_no_range)
    if m:
        g = [x for x in m.groups() if x]
        if g and _valid_season(g[0]):
            season = int(g[0])
    if season is None:
        m = CN_SEASON_RE.search(name)
        if m:
            season = cn2int(m.group(1))

    # 中文名提取（已剔除站点水印与垃圾词）
    cn = ""
    cleaned_head = CN_JUNK_RE.sub(" ", head)
    cn_runs = []
    for run in CJK_RUN_RE.findall(cleaned_head):
        run = run.strip(" ·:：,，-")
        if len(CJK_RE.findall(run)) >= 2:
            cn_runs.append(run)
    if cn_runs:
        # 若无假名混入，取最长段（多段等长倾向靠后的真实片名而非前缀杂词）
        cn_runs.sort(key=lambda r: (len(CJK_RE.findall(r)), len(r)))
        cn = cn_runs[-1]
    if not cn:
        m_single_cn = re.match(r"^\s*([\u3400-\u4dbf\u4e00-\u9fff])(?:\s+[a-zA-Z]|\s*$)", cleaned_head)
        if m_single_cn:
            cn = m_single_cn.group(1)

    # 检测中文名尾部数字季号（如 庆余年2 -> base=庆余年, tail_season=2）
    cn_base = ""
    cn_tail_season = None
    if cn:
        m_ts = CN_TAIL_SEASON_RE.match(cn)
        if m_ts:
            cn_base = m_ts.group(1).strip()
            cn_tail_season = int(m_ts.group(2))

    # 日文假名 / 韩文谚文原生片名提取（避免 君の名は。 / 기생충 变成空查询）
    native: list[tuple[str, str]] = []
    if RE_KANA.search(head):
        ja_cands = [r.strip(" ·:：,，-") for r in JA_RUN_RE.findall(head) if len(r.strip()) >= 2]
        if ja_cands:
            ja_best = max(ja_cands, key=len)
            native.append((ja_best, "ja-JP"))
            # 如果包含日文假名，cn 不应误截其中汉字片段冒充中文名
            if cn and cn in ja_best and RE_KANA.search(ja_best):
                cn = ""
                cn_base = ""
                cn_tail_season = None
    if RE_HANGUL.search(head):
        ko_cands = [r.strip(" ·:：,，-") for r in KO_RUN_RE.findall(head) if len(r.strip()) >= 2]
        if ko_cands:
            native.append((max(ko_cands, key=len), "ko-KR"))

    # 英文名提取（有年份锚定时放行 1 字符/1 数字片名如 9 / M / X）
    en = CJK_RE.sub(" ", head)
    en = re.sub(r"[\u3040-\u30ff\uac00-\ud7af]", " ", en)
    en = re.sub(r"[·：:！？，、]", " ", en)
    en = re.sub(r"\s+", " ", en).strip(" -+&")
    en_norm = norm(en)
    if re.search(r"[a-zA-Z]", en):
        if len(en_norm) < 2 and not (year and len(en_norm) == 1):
            en = ""
    elif en.isdigit():
        if not ((len(en) >= 2 and not en.startswith("0")) or (year and len(en) == 1)):
            en = ""
    else:
        en = ""

    main_en_no_paren = ""
    if alt_en:
        stripped_name = re.sub(r"\([^()]{3,60}\)", " ", name)
        stripped_s = re.sub(r"\s+", " ", re.sub(r"[\[\]【】()（）{}《》._]", " ", stripped_name)).strip()
        sc = len(stripped_s)
        for rx in (STOP_RE, EDITION_TAIL_RE, SEASON_RANGE_RE, SEASON_EP_RE, SEASON_RE, SPECIAL_RE, YEAR_RE):
            m2 = rx.search(stripped_s)
            if m2 and m2.start() > 0:
                if rx is YEAR_RE and not _is_valid_release_year(int(m2.group(1))):
                    continue
                sc = min(sc, m2.start())
        cand = re.sub(r"\s+", " ", CJK_RE.sub(" ", stripped_s[:sc])).strip(" -+&")
        if cand and norm(cand) != norm(en) and len(norm(cand)) >= 2:
            main_en_no_paren = cand

    return {
        "en": en,
        "cn": cn,
        "cn_base": cn_base,
        "cn_tail_season": cn_tail_season,
        "native": native,
        "alt_en": ([main_en_no_paren] if main_en_no_paren else []) + alt_en,
        "year": year,
        "season": season,
        "is_rerelease": is_rerelease,
    }


def build_queries(sample_names: list[str]) -> list[tuple[str, str, Optional[int]]]:
    queries: list[tuple[str, str, Optional[int]]] = []
    seen = set()
    for n in sample_names:
        info = parse_release(n)
        en_cands = []
        for x in re.split(r"(?i)\s+a\s?k\s?a\s+", info["en"]):
            x = x.strip()
            if x:
                en_cands.append((x, info["year"]))
                if info["year"] and re.search(rf"(?i){re.escape(x.split()[-1])}[ ._]+{info['year']}(?!\d)", n):
                    en_cands.append((f"{x} {info['year']}", None))
                m_cc = re.match(r"^(.+?)\s+(?:US|UK|AU|NZ|CA|IL|FR|DE|ES|IT|JP|KR|CN|TW|HK)$", x, re.I)
                if m_cc and len(norm(m_cc.group(1))) >= 3:
                    en_cands.append((m_cc.group(1).strip(), info["year"]))
                # 兼容分部电影首部带尾部罗马数字 I（如 Happy Hour I -> 补充搜索 Happy Hour）
                m_rom1 = re.match(r"^(.+?)\s+I$", x)
                if m_rom1 and len(norm(m_rom1.group(1))) >= 4:
                    en_cands.append((m_rom1.group(1).strip(), info["year"]))
        for ax in info.get("alt_en") or []:
            if ax and all(ax != c[0] for c in en_cands):
                en_cands.append((ax, info["year"]))

        cand_list: list[tuple[str, str, Optional[int]]] = []
        if info["cn"]:
            cand_list.append((info["cn"], "zh-CN", info["year"]))
            if info.get("cn_base"):
                cand_list.append((info["cn_base"], "zh-CN", info["year"]))
        for nat_t, nat_lang in info.get("native") or []:
            cand_list.append((nat_t, nat_lang, info["year"]))
        cand_list.extend((x, "en-US", y) for x, y in en_cands)

        for q, lang, qy in cand_list:
            key = (norm(q), lang, qy)
            if q and key not in seen:
                seen.add(key)
                queries.append((q, lang, qy))
    return queries


def merge_queries_with_dir_year(
    queries: list[tuple[str, str, Optional[int]]], dir_name: str
) -> list[tuple[str, str, Optional[int]]]:
    """视频文件名缺年份/简写时，继承目录名中的年份、中文名与英文/原生片名。"""
    d_info = parse_release(dir_name)
    dy = d_info.get("year")
    if not queries:
        return build_queries([dir_name])
    out = []
    seen = set()
    for q, lang, y in queries:
        ny = y if y is not None else dy
        k = (norm(q), lang, ny)
        if k not in seen:
            seen.add(k)
            out.append((q, lang, ny))
    # 目录中文名（优先级高）
    if d_info.get("cn"):
        k = (norm(d_info["cn"]), "zh-CN", dy)
        if k not in seen:
            seen.add(k)
            out.insert(0, (d_info["cn"], "zh-CN", dy))
        if d_info.get("cn_base"):
            kb = (norm(d_info["cn_base"]), "zh-CN", dy)
            if kb not in seen:
                seen.add(kb)
                out.insert(1, (d_info["cn_base"], "zh-CN", dy))
    # 目录原生日/韩名与英文名（追加到后面，解决 bb.s01e01.mkv 场景简写丢失目录片名的问题）
    for nat_t, nat_lang in d_info.get("native") or []:
        kn = (norm(nat_t), nat_lang, dy)
        if kn not in seen:
            seen.add(kn)
            out.append((nat_t, nat_lang, dy))
    if d_info.get("en"):
        ke = (norm(d_info["en"]), "en-US", dy)
        if ke not in seen:
            seen.add(ke)
            out.append((d_info["en"], "en-US", dy))
    for ax in d_info.get("alt_en") or []:
        ka = (norm(ax), "en-US", dy)
        if ax and ka not in seen:
            seen.add(ka)
            out.append((ax, "en-US", dy))
    return out


def parse_air_date(filename: str) -> Optional[str]:
    name = unicodedata.normalize("NFKC", strip_ext(filename))
    if SEASON_EP_RE.search(name) or XEP_RE.search(name) or any(True for _ in _iter_ep_only(name)):
        return None
    _, dt = _extract_date_ep(name)
    return dt


def has_strong_tv_episode_signal(filename: str) -> bool:
    """判断单个文件名是否带有明确剧集季/集特征（排除电影分段 CD1/Part1 及 WALL-E.2008）。"""
    raw = unicodedata.normalize("NFKC", strip_ext(filename))
    name = strip_tech_brackets(strip_leading_groups(strip_site_watermarks(raw)))
    if MOVIE_PART_RE.search(name) and not SEASON_EP_RE.search(name):
        return False
    if SEASON_EP_RE.search(name) or XEP_RE.search(name) or CN_EP_RE.search(name):
        return True
    m = COMPACT_SE4_RE.search(name)
    if m and 1 <= int(m.group(2)) <= 60:
        return True
    if any(True for _ in _iter_ep_only(name)) or any(True for _ in _iter_anime_dash_ep(name)):
        return True
    if SPECIAL_RE.search(name):
        return True
    _, dt = _extract_date_ep(name)
    if dt:
        return True
    return False


def parse_episodes(filename: str) -> tuple[Optional[int], list[int]]:
    """返回 (season or None, [ep1, ep2, ...])，支持双集 S01E01-E02、番剧 - 1085、特别篇 SP01/OVA -> S00。"""
    raw = unicodedata.normalize("NFKC", strip_ext(filename))
    name = strip_tech_brackets(strip_leading_groups(strip_site_watermarks(raw)))

    m = SEASON_EP_MULTI_RE.search(name)
    if m and _valid_season(m.group(1)):
        s = int(m.group(1))
        eps = set()
        for mm in SEASON_EP_MULTI_RE.finditer(name):
            if _valid_season(mm.group(1)) and int(mm.group(1)) == s:
                e1 = int(mm.group(2))
                e2_str = mm.group(3) or mm.group(4)
                if e2_str:
                    e2 = int(e2_str)
                    if e1 < e2 <= e1 + 6:
                        eps.update(range(e1, e2 + 1))
                        continue
                eps.add(e1)
        return s, sorted(eps)

    m = XEP_RE.search(name)
    if m:
        return int(m.group(1)), [int(m.group(2))]

    m = COMPACT_SE4_RE.search(name)
    if m and 1 <= int(m.group(2)) <= 60:
        return int(m.group(1)), [int(m.group(2))]

    # 特别篇 SP / OVA / OAD / 番外 -> 强制归入 S00
    m_sp = SPECIAL_RE.search(name)
    if m_sp:
        sp_num_str = next((g for g in m_sp.groups() if g), None)
        return 0, ([int(sp_num_str)] if sp_num_str and sp_num_str.isdigit() else [])

    season = None
    m = CN_SEASON_RE.search(name)
    if m:
        season = cn2int(m.group(1))
    m = CN_EP_RE.search(name)
    if m:
        return season, [cn2int(m.group(1))]

    if season is None:
        s_no_range = SEASON_RANGE_RE.sub(" ", name)
        m = SEASON_RE.search(s_no_range)
        if m:
            g = [x for x in m.groups() if x]
            if g and _valid_season(g[0]):
                season = int(g[0])

    for _, e1, e2 in _iter_ep_only(name):
        if e2 is not None and e1 < e2 <= e1 + 6:
            return season, list(range(e1, e2 + 1))
        return season, [e1]

    for _, e1, e2 in _iter_anime_dash_ep(name):
        if e2 is not None and e1 < e2 <= e1 + 6:
            return season, list(range(e1, e2 + 1))
        return season, [e1]

    _, dt = _extract_date_ep(name)
    if dt:
        return season, []

    t = SEASON_RANGE_RE.sub(" ", name)
    t = SEASON_RE.sub(" ", t)
    t = re.sub(r"[\[\]【】()（）._]", " ", t)
    t = STOP_RE.sub(" ", t)
    t = YEAR_RE.sub(" ", t)
    t = re.sub(r"\d\s\d(?!\d)", " ", t)
    nums = [int(n) for n in re.findall(r"(?<![0-9a-zA-Z])(\d{1,4})(?![0-9a-zA-Z])", t) if not _is_year_like_ep(int(n))]
    if nums:
        return season, [nums[-1]]
    return season, []


def detect_quality(text: str) -> tuple[bool, str]:
    """纯文件名/路径判定剧集画质子目录（1080p / 2160p / 2160p.hdr / 2160p.dv）。"""
    t = (text or "").lower()
    is4k = bool(re.search(r"(?<![a-z0-9])(2160p|4k|uhd)(?![a-z0-9])", t))
    if not is4k:
        return False, Q_1080
    if re.search(r"(?<![a-z0-9])(dv|dovi|dolby[ ._-]?vision)(?![a-z])", t):
        return True, Q_2160_DV
    if re.search(r"(?<![a-z0-9])(hdr|hlg)", t):
        return True, Q_2160_HDR
    return True, Q_2160_SDR


def has_resolution(text: str) -> bool:
    return bool(re.search(r"(?i)(?<![a-z0-9])(2160p|1080[pi]|720p|576p|480p|4k|uhd)(?![a-z0-9])", text or ""))


def is_extra(rel: str) -> bool:
    parts = rel.replace("\\", "/").split("/")
    for d in parts[:-1]:
        if EXTRA_DIR_RE.match(d.strip()):
            return True
    stem = os.path.splitext(parts[-1])[0]
    if SEASON_EP_RE.search(stem) or XEP_RE.search(stem):
        return bool(_EXTRA_FILE_STRICT_RE.search(stem))
    return bool(_EXTRA_FILE_LOOSE_RE.search(stem))


def normalize_series_ep_filename(
    filename: str,
    season_num: Optional[int] = None,
    ep_num: Optional[int] = None,
    force_ep: bool = False,
) -> str:
    """将剧集文件名规范化为 Emby 严格可识别的 SxxEyy（支持多集 EP01-EP02 -> S01E01-E02 及绝对集号强制覆写）。"""
    filename = _INVISIBLE_CHARS_RE.sub("", filename)
    stem, ext = os.path.splitext(filename)
    s = _SPECIAL_SPACES_RE.sub(" ", stem)

    # 绝对集号经 TMDB 映射为季内集号时（force_ep=True），强制写入映射后的 SxxEyy，避免保留旧的 EP1085
    if force_ep and season_num is not None and ep_num is not None:
        mapped_tag = f"S{int(season_num):02d}E{int(ep_num):02d}"
        s_rep, cnt = re.subn(
            r"(?i)(?<![A-Za-z0-9])(?:S\d{1,2}[._ -]*)?E[Pp]?\d{1,4}(?=[._ \-]|$)",
            mapped_tag,
            s,
            count=1,
        )
        if cnt > 0 and STRICT_STD_SE_RE.search(s_rep):
            return s_rep + ext
        return f"{mapped_tag} - {s.strip()}{ext}"

    if STRICT_STD_SE_RE.search(stem) and not _SPECIAL_SPACES_RE.search(stem):
        return filename
    s = re.sub(
        r"(?i)(?<![A-Za-z0-9])S(\d{1,2})S\1E[Pp]?(\d{1,4})(?![0-9])",
        lambda m: f"S{int(m.group(1)):02d}E{int(m.group(2)):02d}",
        s,
    )
    s2 = re.sub(
        r"(?i)(?<![A-Za-z0-9])S(\d{1,2})[._ -]*E[Pp]?(\d{1,4})(?![0-9])",
        lambda m: f"S{int(m.group(1)):02d}E{int(m.group(2)):02d}",
        s,
    )
    if not STRICT_STD_SE_RE.search(s2):
        s2 = re.sub(
            r"(?i)(?<![A-Za-z0-9])S(0[1-9]|[12]\d)(\d{2})(?=[._ \-]|$)",
            lambda m: f"S{int(m.group(1)):02d}E{int(m.group(2)):02d}",
            s2,
        )
    if not STRICT_STD_SE_RE.search(s2) and season_num is not None:
        # 优先处理连播双集 EP01-EP02 / E01-E02 -> S01E01-E02
        s2 = re.sub(
            r"(?i)(?<![A-Za-z0-9])E[Pp]?(\d{1,4})[-~]E?[Pp]?(\d{1,4})(?=[._ \-]|$)",
            lambda m: f"S{int(season_num):02d}E{int(m.group(1)):02d}-E{int(m.group(2)):02d}",
            s2,
            count=1,
        )
    if not STRICT_STD_SE_RE.search(s2) and season_num is not None:
        s2 = re.sub(
            r"(?i)(?<![A-Za-z0-9])E[Pp]?(\d{1,4})(?=[._ \-]|$)",
            lambda m: (
                m.group(0)
                if _is_year_like_ep(int(m.group(1)))
                else f"S{int(season_num):02d}E{int(m.group(1)):02d}"
            ),
            s2,
            count=1,
        )
    if STRICT_STD_SE_RE.search(s2):
        return s2 + ext
    if season_num is not None and ep_num is not None:
        return f"S{int(season_num):02d}E{int(ep_num):02d} - {s.strip()}{ext}"
    return s + ext


def strip_chinese_keep_english(filename: str) -> str:
    """去除视频文件名中的冗余中文前缀与标签，保留英文发行名（纯中文或含日文假名时不误伤）。"""
    stem, ext = os.path.splitext(filename)
    if not CJK_RE.search(stem) or _KANA_RE.search(stem):
        return filename
    s = stem

    # 剥离 OPS 风格 "发行商||片名||国粤双语/内封SRT简繁中字||English.Title..." 或 "||国粤双语/内嵌中英English.Title..." 前缀
    if "||" in s and CJK_RE.search(s):
        m_pipe = re.match(
            r"^(?:[^|]+\|\|)+(?:(?:国粤双语|国语|粤语|双语|多语|无字|简繁中字|简繁|中英|中字|繁字|简字|内封|内嵌|软字幕?|硬字幕?|特效字幕|字幕|SRT|ASS|SUP|SUB|[/／\\])+)?([A-Za-z0-9].+)$",
            s,
            flags=re.I,
        )
        if m_pipe:
            cand_rest = m_pipe.group(1).strip().lstrip("._-| ")
            if cand_rest and len(re.findall(r"[A-Za-z]", cand_rest)) >= 4 and not _STRIP_CN_NO_TITLE_RE.match(cand_rest):
                s = cand_rest

    while True:
        m = _STRIP_CN_BRACKET_RE.match(s)
        if not m:
            break
        rest = m.group(2).strip().lstrip("._- ")
        first_tok = re.split(r"[ ._-]+", rest)[0] if rest else ""
        if rest and not _STRIP_CN_NO_TITLE_RE.match(rest) and len(re.findall(r"[A-Za-z]", rest)) >= 3 and not _STRIP_CN_TECH_TOK_RE.match(first_tok):
            s = rest
        else:
            break

    if CJK_RE.search(s):
        m2 = re.match(
            r"^([0-9]*[\u3400-\u4dbf\u4e00-\u9fff][\u3400-\u4dbf\u4e00-\u9fff0-9：:·\-－—！？、，&＋+~《》「」【】\s]*?(?:[.\s_-]+(?:19|20)\d{2})?)[.\s_-]+((?:[0-9]+[.\s_-]+)?[A-Za-z][^\u3400-\u4dbf\u4e00-\u9fff]+)$",
            s,
        )
        if m2:
            rest = m2.group(2).strip().lstrip("._- ")
            first_tok = re.split(r"[ ._-]+", rest)[0] if rest else ""
            pre_tech = re.split(
                r"(?:^|[ ._-])(?:(?:19|20)\d\d|1080[pi]|2160p|720p|480p|Blu-?Ray|WEB-?DL|WEBRip|HDTV|DVDRip)(?:$|[ ._-])",
                rest, maxsplit=1, flags=re.I,
            )[0]
            words = [w for w in re.split(r"[ ._-]+", pre_tech) if re.search(r"[A-Za-z]", w) and not _STRIP_CN_TECH_TOK_RE.match(w)]
            if len(re.findall(r"[A-Za-z]", rest)) >= 4 and not _STRIP_CN_NO_TITLE_RE.match(rest) and not _STRIP_CN_TECH_TOK_RE.match(first_tok) and words and sum(len(w) for w in words) >= 2:
                s = rest

    if CJK_RE.search(s):
        s_clean = _STRIP_CN_TAG_RE.sub("", s)
        s_clean = re.sub(r"[.]{2,}", ".", s_clean)
        s_clean = re.sub(r" - \.", " - ", s_clean).strip(" ._-")
        if s_clean and len(re.findall(r"[A-Za-z]", s_clean)) >= 4:
            s = s_clean

    if CJK_RE.search(s) and len(re.findall(r"[A-Za-z]", s)) >= 4:
        s_clean = re.sub(r"[\u3400-\u4dbf\u4e00-\u9fff]+", " ", s)
        s_clean = re.sub(r"[：·、，！？《》「」【】（）]+", " ", s_clean)
        s_clean = re.sub(r"\[\s*\]|\(\s*\)", " ", s_clean)
        s_clean = re.sub(r"\s{2,}", " ", s_clean).replace(" .", ".").replace(". ", ".")
        s_clean = re.sub(r"\.{2,}", ".", s_clean).strip(" ._-")
        s_clean = re.sub(r"^([A-Za-z0-9\-]{2,})\.\1\.", r"\1.", s_clean)
        first_tok = re.split(r"[ ._-]+", s_clean)[0] if s_clean else ""
        pre_tech = re.split(
            r"(?:^|[ ._-])(?:(?:19|20)\d\d|1080[pi]|2160p|720p|480p|UHD|Blu-?Ray|REMUX|WEB-?DL|WEBRip|HDTV|DVDRip)(?:$|[ ._-])",
            s_clean, maxsplit=1, flags=re.I,
        )[0]
        words = [w for w in re.split(r"[ ._-]+", pre_tech) if re.search(r"[A-Za-z]", w) and not _STRIP_CN_TECH_TOK_RE.match(w)]
        if (s_clean and not _STRIP_CN_NO_TITLE_RE.match(s_clean)
                and not _STRIP_CN_TECH_TOK_RE.match(first_tok)
                and words and sum(len(w) for w in words) >= 2):
            s = s_clean

    return (s + ext) if s and s != stem else filename


def align_movie_filename_year(filename: str, auth_year: Optional[int], title_hints: tuple = ()) -> str:
    """以权威年份为准对齐电影文件名中的发行年份，并智能保护片名内嵌年份（如 1900 / 2049 / 1984）。"""
    filename = _INVISIBLE_CHARS_RE.sub("", filename)
    filename = _SPECIAL_SPACES_RE.sub(" ", filename)
    if not auth_year:
        return filename
    ty = int(auth_year)
    stem, ext = os.path.splitext(filename)
    matches = [
        m for m in YEAR_RE.finditer(stem)
        if not re.match(r"(?i)\s*[x×]\s*\d{3,4}", stem[m.end():])
        and not re.search(r"(?i)\d{3,4}\s*[x×]\s*$", stem[:m.start()])
    ]
    if not matches:
        return filename

    title_years = set()
    for t in (title_hints or ()):
        if t:
            for ym in YEAR_RE.findall(str(t)):
                title_years.add(int(ym))

    tech_m = _TECH_SPLIT_RE.search(stem)
    tech_pos = tech_m.start() if tech_m else len(stem)
    cands = [m for m in matches if m.start() <= tech_pos + 2]

    if any(int(m.group(1)) == ty for m in matches):
        dup_m = re.search(rf"(?<!\d)({ty})([.\s_-]+)((?:19|20)\d{{2}})(?=[.\s_-]|$)", stem[:tech_pos + 2])
        if dup_m and int(dup_m.group(3)) != ty and int(dup_m.group(3)) not in title_years:
            after = stem[dup_m.end():dup_m.end() + 8].lower()
            if not after.startswith((".cut", " cut", "-cut")):
                return stem[:dup_m.start(2)] + stem[dup_m.end():] + ext
        return filename

    if not cands:
        return filename

    chosen = None
    for m in reversed(cands):
        yv = int(m.group(1))
        if yv in title_years:
            same_y = [x for x in cands if int(x.group(1)) == yv]
            if len(same_y) >= 2 and m is same_y[-1]:
                chosen = m
                break
            continue
        chosen = m
        break

    if chosen is None:
        last_m = cands[-1]
        sep = " " if (" " in stem[:last_m.end()] and "." not in stem[:last_m.end()]) else "."
        return stem[:last_m.end()] + sep + str(ty) + stem[last_m.end():] + ext

    return stem[:chosen.start()] + str(ty) + stem[chosen.end():] + ext


def detect_platform_hints(text: str) -> dict[str, Any]:
    """根据显式地区前缀及流媒体平台/压制组关键词提取地区、语种与播出网络提示。"""
    raw = text or ""
    low = raw.lower()
    langs, countries, networks = set(), set(), set()
    strict_langs, strict_countries = set(), set()
    is_asian_vod = False
    is_strict_zh = False
    explicit_region = False
    label = ""

    # 0. 显式中文地区/语种类型标签（强产地约束：韩剧 / 日剧 / 美剧 / 英剧 / 港剧 / 台剧 / 泰剧 / 国产剧 等）
    _bound_l = r"(?:^|[\s/\\.\[\]【】()（）_:\-：·])"
    _bound_r = r"(?=[\s/\\.\[\]【】()（）_:\-：·]|$)"
    for pat, r_langs, r_countries, r_label, r_asian in (
        (r"(?:韩剧|韓劇|韩国电影|韓國電影)", {"ko"}, {"KR"}, "显式韩区标签", True),
        (r"(?:日剧|日劇|日本电影|日本電影)", {"ja"}, {"JP"}, "显式日区标签", True),
        (r"(?:美剧|美劇|美国电影|美國電影)", {"en"}, {"US"}, "显式美区标签", False),
        (r"(?:英剧|英劇|英国电影|英國電影)", {"en"}, {"GB"}, "显式英区标签", False),
        (r"(?:港剧|港劇|香港电影|香港電影)", {"cn", "zh"}, {"HK"}, "显式港区标签", True),
        (r"(?:台剧|台劇|台湾电影|台灣電影)", {"zh", "cn"}, {"TW"}, "显式台区标签", True),
        (r"(?:泰剧|泰劇|泰国电影|泰國電影)", {"th"}, {"TH"}, "显式泰区标签", True),
        (r"(?:国产剧|國產劇|陆剧|陸劇|内地剧|內地劇|华语剧|華語劇)", {"zh", "cn"}, {"CN"}, "显式国产标签", True),
        (r"(?:印度电影|印度電影)", {"hi", "ta", "te", "ml", "kn", "bn"}, {"IN"}, "显式印区标签", False),
        (r"(?:菲律宾电影|菲律賓電影)", {"tl", "en"}, {"PH"}, "显式菲区标签", True),
    ):
        if re.search(_bound_l + pat + _bound_r, raw):
            langs.update(r_langs)
            countries.update(r_countries)
            strict_langs.update(r_langs)
            strict_countries.update(r_countries)
            explicit_region = True
            if r_asian:
                is_asian_vod = True
            label = r_label
            break

    if re.search(r"(?<![a-z0-9])(tving|wavve|coupang|tvn|jtbc|sbs|kbs|mbc|ocn|ena)(?![a-z0-9])", low):
        langs.add("ko")
        countries.add("KR")
        is_asian_vod = True
        label = label or "韩区平台"
    elif re.search(r"(?<![a-z0-9])(u-next|fod|tver|abema|wowow|nhk|at-x|bs11|crunchyroll)(?![a-z0-9])", low):
        langs.add("ja")
        countries.add("JP")
        is_asian_vod = True
        label = label or "日区平台"
    elif re.search(r"(?<![a-z0-9])(mytvsuper|mytvs|tvb|viutv|hkatv|hkopentv|nowtv)(?![a-z0-9])", low):
        langs.update({"cn", "zh"})
        countries.update({"HK", "CN", "TW"})
        is_asian_vod = True
        is_strict_zh = True
        label = label or "港区平台"
    elif re.search(r"(?<![a-z0-9])(friday|myvideo|kktv|linetv|hami|catchplay|litv|gtv|settv|ftv|ttv|ctv|pts|gagaoolala)(?![a-z0-9])", low):
        langs.update({"zh", "cn", "ko", "ja", "th"})
        countries.update({"TW", "CN", "HK", "KR", "JP", "TH"})
        is_asian_vod = True
        if re.search(r"(?<![a-z0-9])(litv|settv|ftv|ttv|ctv|pts)(?![a-z0-9])", low):
            is_strict_zh = True
        label = label or "台区平台"
    elif re.search(r"(?<![a-z0-9])(iqiyi|iqy|youku|yk|mgtv|tencent|tx|wetv|bili|bilibili|cctv|mango|sohu|migu|viu)(?![a-z0-9])", low):
        langs.update({"zh", "cn", "ko", "ja", "th"})
        countries.update({"CN", "TW", "HK", "KR", "JP", "TH"})
        is_asian_vod = True
        if re.search(r"(?<![a-z0-9])(iqiyi|iqy|youku|mgtv|tencent|cctv|mango|sohu|migu)(?![a-z0-9])", low):
            is_strict_zh = True
        label = label or "华语/亚洲平台"

    for rx, net in (
        (r"(?<![a-z0-9])(apple[ ._-]?tv\+?|atvp)(?![a-z0-9])", "apple"),
        (r"(?<![a-z0-9])(disney\+?|dsnp)(?![a-z0-9])", "disney"),
        (r"(?<![a-z0-9])(netflix|nf)(?![a-z0-9])", "netflix"),
        (r"(?<![a-z0-9])(peacock|pcok)(?![a-z0-9])", "peacock"),
        (r"(?<![a-z0-9])(hulu)(?![a-z0-9])", "hulu"),
        (r"(?<![a-z0-9])(hmax|hbo)(?![a-z0-9])", "hbo"),
        (r"(?<![a-z0-9])(amzn|amazon)(?![a-z0-9])", "amazon"),
    ):
        if re.search(rx, low):
            networks.add(net)

    return {
        "langs": langs,
        "countries": countries,
        "strict_langs": strict_langs,
        "strict_countries": strict_countries,
        "explicit_region": explicit_region,
        "networks": networks,
        "is_asian_vod": is_asian_vod,
        "is_strict_zh": is_strict_zh,
        "label": label,
    }


def parse_nfo_text_ids(txt: str) -> tuple[Optional[str], Optional[int], Optional[int], Optional[int]]:
    """从单个 NFO 文本内容解析 (imdb_id, tmdb_id, douban_id, tvdb_id)，自动跳过单集/季级 NFO。"""
    if not txt:
        return None, None, None, None
    head_low = txt[:2048].lower()
    if "<episodedetails" in head_low:
        return None, None, None, None
    if "<season" in head_low and "<tvshow" not in head_low and "<movie" not in head_low:
        return None, None, None, None
    imdb = tmdb = douban = tvdb = None
    m = IMDB_ID_RE.search(txt)
    if m:
        imdb = m.group(1).lower()
    m = TMDB_ID_NFO_RE.search(txt)
    if m:
        val = int(m.group(1) or m.group(2))
        if val > 0:
            tmdb = val
    m = DOUBAN_ID_NFO_RE.search(txt)
    if m:
        val = int(m.group(1) or m.group(2) or m.group(3))
        if val > 0:
            douban = val
    m = TVDB_ID_NFO_RE.search(txt)
    if m:
        val = int(m.group(1) or m.group(2))
        if val > 0:
            tvdb = val
    return imdb, tmdb, douban, tvdb


def sort_nfo_paths(nfo_paths: list[str]) -> list[str]:
    """按层级优先级排序 NFO：tvshow.nfo/movie.nfo > 普通 NFO > season.nfo。"""
    def _nfo_prio(path: str) -> tuple[int, int, str]:
        bn = os.path.basename(path).lower()
        depth = path.replace("\\", "/").count("/")
        if bn in ("tvshow.nfo", "movie.nfo"):
            return (0, depth, bn)
        if bn == "season.nfo":
            return (2, depth, bn)
        return (1, depth, bn)

    return sorted(nfo_paths, key=_nfo_prio)


def read_nfo_ids(nfo_paths: list[str]) -> tuple[Optional[str], Optional[int], Optional[int], Optional[int]]:
    """
    按层级优先级从 NFO 文件提取 (imdb_id, tmdb_id, douban_id, tvdb_id)。
    优先读取 tvshow.nfo / movie.nfo，自动跳过 <episodedetails> 单集 NFO，防止单集 ID 劫持整部剧。
    """
    imdb = tmdb = douban = tvdb = None
    for p in sort_nfo_paths(nfo_paths):
        try:
            with open(p, "r", encoding="utf-8", errors="ignore") as fp:
                txt = fp.read(65536)
        except OSError:
            continue
        i2, t2, d2, tv2 = parse_nfo_text_ids(txt)
        imdb = imdb or i2
        tmdb = tmdb or t2
        douban = douban or d2
        tvdb = tvdb or tv2
        if imdb and tmdb and douban and tvdb:
            break
    return imdb, tmdb, douban, tvdb


def match_sidecar(sub_path: str, video_paths: list[str]) -> Optional[str]:
    """外挂字幕归属：同目录且文件名以视频主名开头（取最长匹配）。"""
    sdir = os.path.normcase(os.path.dirname(sub_path))
    sbase = os.path.basename(sub_path).lower()
    best = None
    best_len = -1
    for vp in video_paths:
        if os.path.normcase(os.path.dirname(vp)) != sdir:
            continue
        vstem = os.path.splitext(os.path.basename(vp))[0].lower()
        if (sbase == vstem or sbase.startswith(vstem + ".") or sbase.startswith(vstem + "_")) and len(vstem) > best_len:
            best = vp
            best_len = len(vstem)
    return best
