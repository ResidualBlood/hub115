# -*- coding: utf-8 -*-
"""
MediaInfo --Output=JSON 洗版核心摘要解析（纯函数，无 I/O）：
  - 防御式读取 General / Video / Audio / Text / Menu 轨道字段；
  - 精准识别 Dolby Vision Profile (7 FEL/MEL, 8.1, 5 等)、HDR10+、HDR10、HLG、TrueHD Atmos、DTS-HD MA、DTS:X 及中文字幕；
  - 输出统一结构供单文件洗版卡片与跨云双栏洗版对比直接消费。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

_ZH_HINT_RE = re.compile(r"(简|繁|中|国语|粤语|港|台|chs|cht|zh|chi|zho|mandarin|cantonese|sc\b|tc\b)", re.IGNORECASE)

_LANG_ZH: dict[str, str] = {
    "zh": "中文",
    "chi": "中文",
    "zho": "中文",
    "zh-cn": "简体中文",
    "zh-hans": "简体中文",
    "zh-sg": "简体中文",
    "zh-tw": "繁体中文",
    "zh-hk": "繁体中文",
    "zh-hant": "繁体中文",
    "en": "英语",
    "eng": "英语",
    "ja": "日语",
    "jpn": "日语",
    "ko": "韩语",
    "kor": "韩语",
    "fr": "法语",
    "fra": "法语",
    "fre": "法语",
    "de": "德语",
    "deu": "德语",
    "ger": "德语",
    "es": "西班牙语",
    "spa": "西班牙语",
    "ru": "俄语",
    "rus": "俄语",
    "it": "意大利语",
    "ita": "意大利语",
    "pt": "葡萄牙语",
    "por": "葡萄牙语",
    "th": "泰语",
    "tha": "泰语",
    "vi": "越南语",
    "vie": "越南语",
    "ar": "阿拉伯语",
    "ara": "阿拉伯语",
    "hi": "印地语",
    "hin": "印地语",
    "und": "未标明",
}


def _to_int(val: Any) -> int:
    try:
        if val is None or val == "":
            return 0
        return int(float(str(val).strip()))
    except (TypeError, ValueError):
        return 0


def _to_float(val: Any) -> float:
    try:
        if val is None or val == "":
            return 0.0
        return float(str(val).strip())
    except (TypeError, ValueError):
        return 0.0


def _as_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, (list, tuple)):
        return " / ".join(str(x).strip() for x in val if str(x or "").strip())
    return str(val).strip()


def _as_bool_flag(val: Any) -> bool:
    s = _as_str(val).lower()
    return s in ("yes", "true", "1", "default")


def _fmt_duration(sec: float) -> str:
    s = max(0, int(round(sec)))
    if s <= 0:
        return ""
    h = s // 3600
    m = (s % 3600) // 60
    r = s % 60
    if h > 0:
        return f"{h}h {m:02d}m {r:02d}s"
    return f"{m}m {r:02d}s"


def _lang_label(code: str, title: str = "") -> str:
    c = (code or "").strip().lower().replace("_", "-")
    if c in _LANG_ZH:
        return _LANG_ZH[c]
    base = c.split("-", 1)[0]
    if base in _LANG_ZH:
        return _LANG_ZH[base]
    return code.upper() if code else (title[:10] if title else "未知")


def _resolution_tag(w: int, h: int, scan: str = "") -> str:
    if w <= 0 and h <= 0:
        return ""
    suf = "i" if "interlaced" in (scan or "").lower() else "p"
    if w >= 7000 or h >= 4000:
        return f"8K (4320{suf})"
    if w >= 3600 or h >= 2000:
        return f"4K (2160{suf})"
    if w >= 2400 or h >= 1350:
        return f"2K (1440{suf})"
    if w >= 1800 or h >= 1000:
        return f"1080{suf}"
    if w >= 1200 or h >= 680:
        return f"720{suf}"
    if h >= 500:
        return f"576{suf}"
    if h >= 420:
        return f"480{suf}"
    return f"{w}x{h}"


def _parse_hdr(tr: Mapping[str, Any]) -> dict[str, Any]:
    hdr_fmt = _as_str(tr.get("HDR_Format"))
    hdr_prof = _as_str(tr.get("HDR_Format_Profile"))
    hdr_comp = _as_str(tr.get("HDR_Format_Compatibility"))
    transfer = _as_str(tr.get("transfer_characteristics"))
    primaries = _as_str(tr.get("colour_primaries"))
    joined = f"{hdr_fmt} {hdr_prof} {hdr_comp} {transfer}".lower()

    dv_profile = ""
    if "dolby vision" in joined or "dvhe." in joined or "dvh1." in joined or "dav1." in joined:
        m_p = re.search(r"(?:dvhe|dvh1|dav1|dvav)\.0?(\d+)(?:\.(\d+))?", hdr_prof, re.IGNORECASE)
        if m_p:
            p_num = int(m_p.group(1))
            dv_profile = f"P{p_num}"
        elif re.search(r"profile\s*(\d+(?:\.\d+)?)", hdr_prof, re.IGNORECASE):
            dv_profile = "P" + re.search(r"profile\s*(\d+(?:\.\d+)?)", hdr_prof, re.IGNORECASE).group(1)  # type: ignore[union-attr]
        else:
            dv_profile = "DV"
        if "bl+el+rpu" in hdr_prof.lower():
            if "fel" in hdr_prof.lower() or "fel" in hdr_comp.lower():
                dv_profile += " FEL"
            elif "mel" in hdr_prof.lower():
                dv_profile += " MEL"
            else:
                dv_profile += " (BL+EL+RPU)"
        elif "bl+rpu" in hdr_prof.lower() and dv_profile == "P8":
            dv_profile = "P8.1"

    hdr10_plus = ("hdr10+" in joined) or ("smpte st 2094" in joined)
    hlg = ("hlg" in joined) or ("hybrid log-gamma" in joined)
    hdr10 = (
        ("hdr10" in joined and not hdr10_plus)
        or ("smpte st 2086" in joined)
        or ("pq" in transfer.lower() and "bt.2020" in primaries.lower())
    )
    dv_compat = ""
    if dv_profile:
        if "hdr10+" in hdr_comp.lower():
            dv_compat = "HDR10+"
        elif "hdr10" in hdr_comp.lower():
            dv_compat = "HDR10"
        elif "hlg" in hdr_comp.lower():
            dv_compat = "HLG"
        elif "sdr" in hdr_comp.lower():
            dv_compat = "SDR"

    badges: list[str] = []
    if dv_profile:
        badges.append(f"Dolby Vision {dv_profile}".strip())
    if hdr10_plus:
        badges.append("HDR10+")
    elif hdr10 or dv_compat == "HDR10":
        badges.append("HDR10")
    if hlg or dv_compat == "HLG":
        badges.append("HLG")
    if not badges:
        badges.append("SDR")

    # 启发式等级用于洗版对比高亮：DV+HDR10+ > DV > HDR10+ > HDR10 > HLG > SDR
    score = 0
    if dv_profile:
        score += 40
        if "p7" in dv_profile.lower() or "fel" in dv_profile.lower():
            score += 8
    if hdr10_plus:
        score += 25
    elif hdr10 or dv_compat == "HDR10":
        score += 15
    if hlg or dv_compat == "HLG":
        score += 10

    return {
        "dv_profile": dv_profile,
        "dv_compat": dv_compat,
        "hdr10_plus": hdr10_plus,
        "hdr10": hdr10 or dv_compat == "HDR10",
        "hlg": hlg or dv_compat == "HLG",
        "badges": badges,
        "score": score,
        "raw": " · ".join(x for x in (hdr_fmt, hdr_prof, hdr_comp) if x),
    }


def _audio_score(codec_lbl: str, channels: int, bitrate: int, is_lossless: bool, is_atmos: bool, is_dtsx: bool) -> int:
    s = 0
    if is_lossless:
        s += 500
    if is_atmos or is_dtsx:
        s += 180
    s += min(16, channels) * 15
    s += min(200, bitrate // 50000)
    low = codec_lbl.lower()
    if "truehd" in low:
        s += 40
    elif "dts-hd ma" in low or "dts:x" in low:
        s += 35
    elif "pcm" in low or "flac" in low:
        s += 30
    return s


def summarize_mediainfo_json(
    raw_json: Mapping[str, Any],
    *,
    fallback_name: str = "",
    fallback_size: int = 0,
) -> dict[str, Any]:
    """将 MediaInfo CLI `--Output=JSON --Full` 的 JSON 归一化为洗版摘要字典。"""
    media = raw_json.get("media") if isinstance(raw_json, Mapping) else {}
    tracks_raw = (media.get("track") if isinstance(media, Mapping) else None) or []
    if not isinstance(tracks_raw, list):
        tracks_raw = []

    general_tr: Mapping[str, Any] = {}
    videos: list[dict[str, Any]] = []
    audios: list[dict[str, Any]] = []
    texts: list[dict[str, Any]] = []
    chapter_count = 0

    for tr in tracks_raw:
        if not isinstance(tr, Mapping):
            continue
        t_type = _as_str(tr.get("@type"))
        if t_type == "General":
            general_tr = tr
        elif t_type == "Video":
            w = _to_int(tr.get("Width"))
            h = _to_int(tr.get("Height"))
            scan = _as_str(tr.get("ScanType"))
            fps = _to_float(tr.get("FrameRate"))
            fps_mode = _as_str(tr.get("FrameRate_Mode"))
            fmt = _as_str(tr.get("Format"))
            prof = _as_str(tr.get("Format_Profile"))
            bit_depth = _to_int(tr.get("BitDepth"))
            bitrate = _to_int(tr.get("BitRate")) or _to_int(tr.get("BitRate_Nominal"))
            hdr = _parse_hdr(tr)
            codec_lbl = fmt
            if fmt.upper() == "AVC":
                codec_lbl = "H.264 / AVC"
            elif fmt.upper() == "HEVC":
                codec_lbl = "H.265 / HEVC"
            elif fmt.upper() == "AV1":
                codec_lbl = "AV1"
            videos.append(
                {
                    "id": _as_str(tr.get("ID")) or str(len(videos) + 1),
                    "width": w,
                    "height": h,
                    "resolution": f"{w}×{h}" if w and h else "",
                    "resolution_tag": _resolution_tag(w, h, scan),
                    "scan_type": scan,
                    "fps": round(fps, 3) if fps > 0 else 0.0,
                    "fps_mode": fps_mode,
                    "codec": fmt,
                    "codec_label": codec_lbl,
                    "profile": prof,
                    "bit_depth": bit_depth,
                    "bitrate": bitrate,
                    "color_space": _as_str(tr.get("ColorSpace")),
                    "chroma": _as_str(tr.get("ChromaSubsampling")),
                    "primaries": _as_str(tr.get("colour_primaries")),
                    "transfer": _as_str(tr.get("transfer_characteristics")),
                    "hdr": hdr,
                    "title": _as_str(tr.get("Title")),
                    "default": _as_bool_flag(tr.get("Default")),
                }
            )
        elif t_type == "Audio":
            fmt = _as_str(tr.get("Format"))
            comm = _as_str(tr.get("Format_Commercial_IfAny"))
            feat = _as_str(tr.get("Format_AdditionalFeatures"))
            codec_lbl = comm or (f"{fmt} {feat}".strip() if feat else fmt)
            low_all = f"{fmt} {comm} {feat}".lower()
            is_atmos = "atmos" in low_all or "joc" in low_all
            is_dtsx = "dts:x" in low_all or "xll x" in low_all
            is_lossless = (
                "truehd" in low_all
                or "dts-hd ma" in low_all
                or "xll" in low_all
                or "flac" in low_all
                or "pcm" in low_all
                or "mlp" in low_all
                or "alac" in low_all
                or "lossless" in _as_str(tr.get("Compression_Mode")).lower()
            )
            ch = _to_int(tr.get("Channels"))
            ch_layout = _as_str(tr.get("ChannelLayout"))
            br = _to_int(tr.get("BitRate"))
            sr = _to_int(tr.get("SamplingRate"))
            lang = _as_str(tr.get("Language"))
            title = _as_str(tr.get("Title"))
            audios.append(
                {
                    "id": _as_str(tr.get("ID")) or str(len(audios) + 1),
                    "format": fmt,
                    "commercial": comm,
                    "features": feat,
                    "codec_label": codec_lbl,
                    "channels": ch,
                    "channels_str": f"{ch}ch" if ch else "",
                    "channel_layout": ch_layout,
                    "bitrate": br,
                    "sampling_rate": sr,
                    "language": lang,
                    "language_label": _lang_label(lang, title),
                    "title": title,
                    "default": _as_bool_flag(tr.get("Default")),
                    "forced": _as_bool_flag(tr.get("Forced")),
                    "is_lossless": is_lossless,
                    "is_atmos": is_atmos,
                    "is_dtsx": is_dtsx,
                    "score": _audio_score(codec_lbl, ch, br, is_lossless, is_atmos, is_dtsx),
                }
            )
        elif t_type == "Text":
            fmt = _as_str(tr.get("Format"))
            codec_id = _as_str(tr.get("CodecID"))
            lang = _as_str(tr.get("Language"))
            title = _as_str(tr.get("Title"))
            sub_lbl = fmt
            low_f = f"{fmt} {codec_id}".lower()
            if "pgs" in low_f:
                sub_lbl = "PGS (SUP)"
            elif "ass" in low_f:
                sub_lbl = "ASS"
            elif "utf-8" in low_f or "srt" in low_f or "subrip" in low_f:
                sub_lbl = "SRT"
            elif "vobsub" in low_f:
                sub_lbl = "VobSub"
            is_zh = (
                lang.lower().startswith(("zh", "chi", "zho"))
                or bool(_ZH_HINT_RE.search(title))
            )
            texts.append(
                {
                    "id": _as_str(tr.get("ID")) or str(len(texts) + 1),
                    "format": fmt,
                    "codec_label": sub_lbl or fmt,
                    "language": lang,
                    "language_label": _lang_label(lang, title),
                    "title": title,
                    "default": _as_bool_flag(tr.get("Default")),
                    "forced": _as_bool_flag(tr.get("Forced")),
                    "is_chinese": is_zh,
                }
            )
        elif t_type == "Menu":
            extra = tr.get("extra")
            if isinstance(extra, Mapping):
                chapter_count += sum(1 for k in extra.keys() if re.match(r"^_\d{2}_\d{2}_\d{2}", str(k)))
            elif chapter_count == 0:
                chapter_count += 1

    dur_sec = _to_float(general_tr.get("Duration"))
    file_size = _to_int(general_tr.get("FileSize")) or int(fallback_size or 0)
    overall_br = _to_int(general_tr.get("OverallBitRate"))
    if overall_br <= 0 and file_size > 0 and dur_sec > 0:
        overall_br = int((file_size * 8) / dur_sec)

    v0 = videos[0] if videos else None
    best_aud = max(audios, key=lambda a: a["score"]) if audios else None
    zh_subs = [t for t in texts if t["is_chinese"]]

    # 顶栏高信息密度洗版徽章
    badges: list[dict[str, str]] = []
    if v0:
        if v0["resolution_tag"]:
            badges.append({"label": v0["resolution_tag"], "tone": "blue"})
        c_txt = v0["codec_label"]
        if v0["bit_depth"]:
            c_txt = f"{c_txt} {v0['bit_depth']}-bit"
        if c_txt:
            badges.append({"label": c_txt, "tone": "cyan"})
        for hb in v0["hdr"]["badges"]:
            tone = "purple" if "Dolby Vision" in hb else ("amber" if "HDR" in hb or "HLG" in hb else "gray")
            badges.append({"label": hb, "tone": tone})
        if v0["fps"]:
            badges.append({"label": f"{v0['fps']:g} fps", "tone": "gray"})
    if best_aud:
        a_txt = best_aud["codec_label"]
        if best_aud["channels_str"]:
            a_txt = f"{a_txt} {best_aud['channels_str']}"
        tone = "green" if (best_aud["is_lossless"] or best_aud["is_atmos"] or best_aud["is_dtsx"]) else "gray"
        badges.append({"label": a_txt, "tone": tone})
    if zh_subs:
        badges.append({"label": f"内封中字 ×{len(zh_subs)}", "tone": "green"})
    elif texts:
        badges.append({"label": f"内封字幕 ×{len(texts)}", "tone": "gray"})

    general = {
        "name": fallback_name,
        "format": _as_str(general_tr.get("Format")),
        "size": file_size,
        "duration_sec": round(dur_sec, 2),
        "duration_text": _fmt_duration(dur_sec),
        "overall_bitrate": overall_br,
        "title": _as_str(general_tr.get("Title") or general_tr.get("Movie")),
        "chapters": chapter_count,
    }

    return {
        "general": general,
        "videos": videos,
        "audios": audios,
        "texts": texts,
        "badges": badges,
        "best_audio": (
            f"{best_aud['codec_label']} {best_aud['channels_str']}".strip() if best_aud else ""
        ),
        "best_audio_score": int(best_aud["score"]) if best_aud else 0,
        "has_lossless_audio": any(a["is_lossless"] for a in audios),
        "has_atmos_audio": any(a["is_atmos"] or a["is_dtsx"] for a in audios),
        "zh_sub_count": len(zh_subs),
        "sub_count": len(texts),
    }


__all__ = ["summarize_mediainfo_json"]
