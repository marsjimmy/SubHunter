"""媒体文件名 / .strm / NFO 解析，以及已有字幕检测与输出命名。"""
from __future__ import annotations

import os
import re
import time
import urllib.parse
from dataclasses import dataclass, field, asdict
from typing import Any

from . import gateway

# 主流视频后缀 + .strm（飞牛影视 / Emby 等生成的媒体重定向文件）
VIDEO_EXTS = {
    ".mkv", ".mp4", ".avi", ".mov", ".wmv", ".flv", ".ts", ".m2ts", ".mts", ".rmvb",
    ".rm", ".webm", ".mpg", ".mpeg", ".vob", ".iso", ".m4v", ".3gp", ".f4v", ".divx",
    ".ogm", ".asf", ".dat", ".theora", ".ogv", ".m2v", ".mpv", ".tp", ".trp", ".evo",
    ".dvr-ms", ".wtv", ".mxf", ".3g2", ".mvb",
    # 补充常见录制/分流/移动端后缀，避免媒体库里有文件但扫描不到
    ".m2t", ".m1v", ".m2p", ".m4p", ".3gpp", ".3gpp2", ".amv", ".dvr", ".f4p",
    ".ismv", ".mod", ".nut", ".qt", ".rec", ".tod", ".vro", ".mkv3d",
}
STRM_EXTS = {".strm"}
MEDIA_EXTS = VIDEO_EXTS | STRM_EXTS
SUBTITLE_EXTS = {".srt", ".ass", ".ssa", ".sub", ".idx", ".vtt", ".sup", ".smi", ".lrc", ".sst", ".sbv"}

JUNK_DIRS = {
    "@eaDir", "#recycle", "$RECYCLE.BIN", "lost+found", "@Recycle", "@Recently-Snapshot",
    ".Trash", ".Trashes", ".Spotlight-V100", ".fseventsd", "@appdata", "@appconf",
    "@appcenter", "@apphome", "@appmeta", "@appshare", "@apptemp", "System Volume Information",
    "__MACOSX",
}

# 文件名中表示“正片结束 / 压制信息开始”的标记（按优先级找到最早出现的位置截断标题）
_TAG_PATTERN = re.compile(
    r"(?i)(?:^|(?<=[\s._\-\[\(【]))"
    r"(?:2160p|1080p|1080i|720p|576p|480p|4k|uhd|hd|sd|"
    r"bluray|blu-ray|bdrip|brrip|bdremux|bdmv|remux|"
    r"web-dl|webdl|webrip|web|hdtv|hdrip|dvdrip|dvdscr|dvd|hdcam|camrip|hdtc|tc|"
    r"x264|x265|h\.?264|h\.?265|hevc|avc|xvid|divx|av1|vp9|"
    r"hdr10\+|hdr10|hdr|dolby[ ._-]?vision|dovi|\bdv\b|sdr|"
    r"atmos|dts[ ._-]?hd|dtsx|dts|truehd|ddp|dd\+|dd5|ac3|eac3|aac|flac|lpcm|pcm|"
    r"10bit|8bit|12bit|proper|repack|internal|limited|extended|unrated|uncut|directors[ ._-]?cut|"
    r"imax|remastered|complete|collection|"
    r"国语|粤语|國語|粵語|中字|中文字幕|双语|雙語|双字|简繁|繁體|简体|高清|超清|蓝光|藍光|全集|全\d+集|完结|完結|"
    r"season[ ._-]?\d+|s\d{1,2}(?:[ ._-]?e\d{1,3})?|第[一二三四五六七八九十\d]+[季集话話期])"
    r"(?=$|[\s._\-\]】\)\]])"
)

_CN_NUMBER_CHARS = "零一二三四五六七八九十两"
_TV_PATTERNS = [
    re.compile(r"(?i)(?:^|[^a-z0-9])s(\d{1,2})[ ._-]?e(\d{1,3})(?:[^a-z0-9]|$)"),
    re.compile(r"(?i)(?:^|[^a-z0-9])(\d{1,2})x(\d{1,3})(?:[^a-z0-9]|$)"),
    re.compile(r"(?i)(?:season|series)[ ._-]?(\d{1,2})[ ._-]?(?:episode|ep\.?)[ ._-]?(\d{1,3})"),
    re.compile(r"第\s*(\d{1,2}|[零一二三四五六七八九十两]{1,3})\s*季.*?第\s*(\d{1,3}|[零一二三四五六七八九十两]{1,4})\s*[集话話期]"),
    re.compile(r"S(\d{1,2})E(\d{1,3})"),
]
_TV_EP_ONLY = [
    re.compile(r"第\s*(\d{1,3}|[零一二三四五六七八九十两]{1,4})\s*[集话話期]"),
    re.compile(r"(?i)(?:^|[^a-z0-9])episode[ ._-]?(\d{1,3})(?:[^a-z0-9]|$)"),
    re.compile(r"(?i)(?:^|[^a-z0-9])ep[ ._-]?(\d{1,3})(?:[^a-z0-9]|$)"),
    re.compile(r"(?i)(?:^|[^a-z0-9])e(\d{1,3})(?:[^a-z0-9]|$)"),
]
_SEASON_ONLY = [
    re.compile(r"(?i)(?:^|[^a-z0-9])(?:season|series|s)[ ._-]?(\d{1,2})(?:[^a-z0-9]|$)"),
    re.compile(r"第\s*(\d{1,2}|[零一二三四五六七八九十两]{1,3})\s*季"),
]
_YEAR_RE = re.compile(r"(?<![0-9])((?:19|20)\d{2})(?![0-9pPiIkK])")
_ANIME_EP_RE = re.compile(r"(?:^|[\s._])[-–]\s*(\d{1,3})(?:v\d)?(?:\s*[\[\(（【]|\s*$)")
_ANIME_COMPACT_EP_RE = re.compile(r"(?<=[A-Za-z\u3400-\u9fff])[-_]\s*(\d{1,3})(?:v\d)?(?:\s*[\[\(（【]|\s*$)")
_BRACKET_EP_RE = re.compile(r"[\[【]\s*(\d{1,3})(?:v\d)?\s*[\]】]")
_GROUP_TAIL_RE = re.compile(r"-([A-Za-z0-9][A-Za-z0-9@._]{1,24})$")
_BRACKET_GROUP_RE = re.compile(r"^\s*[\[【]([^\]】]{2,24})[\]】]")
_DOMAIN_RE = re.compile(r"(?i)(?:^|[\s._\-\[\(【])(?:www\.[a-z0-9-]+\.[a-z]{2,8}|[a-z0-9-]{2,}\.(?:com|net|org|info|xyz|top|vip|cc))(?=$|[\s._\-\]\)】])")
_GENERIC_NAMES = {
    "index", "play", "video", "stream", "watch", "movie", "episode", "ep", "main",
    "default", "source", "media", "file", "video", "vod", "playlist", "master",
}


@dataclass
class MediaInfo:
    title: str = ""
    alt_title: str = ""
    aliases: list[str] = field(default_factory=list)
    year: int | None = None
    season: int | None = None
    episode: int | None = None
    is_tv: bool = False
    resolution: str = ""
    source: str = ""
    group_name: str = ""
    raw_title: str = ""
    strm_url: str = ""
    from_nfo: dict[str, Any] = field(default_factory=dict)

    def search_titles(self, prefer: str = "") -> list[str]:
        """返回用于字幕站搜索的标题列表（去重，可按语言脚本排序）。

        prefer: "latin" 英文/拉丁标题优先；"cjk" 中文标题优先；空字符串保持主标题→备选→别名顺序。
        """
        raw = [self.title, self.alt_title, *(self.aliases or [])]
        out: list[str] = []
        seen: set[str] = set()
        for item in raw:
            t = str(item or "").strip()
            if not t:
                continue
            t = t.replace("_", " ")
            t = re.sub(r"\.+", " ", t)
            t = re.sub(r"\s+", " ", t).strip(" ._-\t")
            if not t:
                continue
            key = t.casefold()
            if key in seen:
                continue
            seen.add(key)
            out.append(t)
        if prefer == "latin":
            out.sort(key=lambda t: 1 if has_cjk(t) else 0)
        elif prefer == "cjk":
            out.sort(key=lambda t: 0 if has_cjk(t) else 1)
        return out[:4]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def has_cjk(text: str) -> bool:
    return bool(re.search(r"[\u3400-\u9fff]", text or ""))


def _norm_spaces(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip(" ._-\t")


def _derive_alt_title(title: str) -> str:
    """当中英文片名混在同一个标题里时，拆出另一语言部分作为备选标题。"""
    if not title:
        return ""
    text = _norm_spaces(title)
    if not has_cjk(text):
        return ""
    cjk_parts = re.findall(r"[\u3400-\u9fff0-9]+", text)
    latin_parts = re.findall(r"[A-Za-z][A-Za-z0-9'&:,.!?]*", text)
    cjk = " ".join(p for p in cjk_parts if p)
    latin = " ".join(latin_parts).strip(" ,.-")
    if cjk and latin and len(latin) >= 3:
        # 标题里中文在前、英文在后时，英文部分就是备选标题
        return latin
    if cjk and cjk != text:
        return cjk
    return ""


def _extract_quality(stem: str) -> tuple[str, str, str]:
    low = stem.lower()
    resolution = ""
    for pat, val in (
        (r"2160p|4k|uhd", "2160p"),
        (r"1080p", "1080p"),
        (r"1080i", "1080i"),
        (r"720p", "720p"),
        (r"576p", "576p"),
        (r"480p", "480p"),
    ):
        if re.search(r"(?<![a-z0-9])" + pat + r"(?![a-z0-9])", low):
            resolution = val
            break
    source = ""
    for pat, val in (
        (r"remux|bdremux", "remux"),
        (r"blu-?ray|bdrip|brrip|bdmv", "bluray"),
        (r"web-?dl", "webdl"),
        (r"webrip|web-?rip|web", "web"),
        (r"hdtv", "hdtv"),
        (r"dvdrip|dvdscr|dvd", "dvd"),
        (r"hdcam|camrip|hdtc", "cam"),
    ):
        if re.search(r"(?<![a-z0-9])" + pat + r"(?![a-z0-9])", low):
            source = val
            break
    group = ""
    m = _GROUP_TAIL_RE.search(stem)
    if m:
        candidate = m.group(1)
        # 排除把分辨率/编码误当组名的情况
        if not re.fullmatch(r"(?i)\d+p|h\.?26[45]|hevc|x26[45]", candidate):
            group = candidate
    if not group:
        m = _BRACKET_GROUP_RE.search(stem)
        if m:
            group = m.group(1).strip()
    return resolution, source, group


def _to_int_token(token: str) -> int | None:
    text = str(token or "").strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    cn = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
    if all(ch in _CN_NUMBER_CHARS for ch in text):
        if "十" in text:
            left, right = text.split("十", 1)
            tens = 1 if not left else cn.get(left)
            ones = 0 if not right else cn.get(right)
            if tens is None or ones is None:
                return None
            return tens * 10 + ones
        if len(text) == 1:
            return cn.get(text)
    return None


def _year_positions(stem: str) -> list[tuple[int, int]]:
    """返回可当作年份的 (位置, 年份) 列表。

    标题开头就是年份数字（如电影《1917》《2012》）时跳过该数字；
    但《1917.2019》里第二个 2019 前面已有数字 1917，仍应识别为年份。
    """
    out: list[tuple[int, int]] = []
    for m in _YEAR_RE.finditer(stem or ""):
        before = stem[: m.start()]
        if not re.search(r"[\u3400-\u9fffA-Za-z0-9]", before):
            continue
        year = int(m.group(1))
        if 1900 <= year <= time.localtime().tm_year + 2:
            out.append((m.start(), year))
    return out


def _find_year(stem: str) -> int | None:
    found = _year_positions(stem)
    return found[0][1] if found else None


def _bracket_is_noise(text: str) -> bool:
    s = (text or "").strip()
    if not s:
        return True
    if re.fullmatch(r"(?i)\d{1,3}(?:v\d)?", s):
        return True
    if re.fullmatch(r"(?i)(?:19|20)\d{2}", s):
        return True
    if re.fullmatch(r"(?i)(?:8k|4k|2k|uhd|\d{3,4}[pi]|1080i|hdr(?:10\+?)?|dovi|dv|sdr|10bit|8bit|12bit)", s):
        return True
    if re.fullmatch(r"(?i)x26[45]|h\.?26[45]|hevc|avc|av1|aac\d*(?:\.\d)?|ac3|eac3|ddp?\d*(?:\.\d)?|flac|lpcm|dts(?:[-. ]?hd)?(?:\s*ma)?", s):
        return True
    if re.fullmatch(r"(?i)(?:web[-. ]?dl|webrip|bluray|bdrip|remux|hdtv|dvdrip)", s):
        return True
    if re.fullmatch(r"(?i)s\d{1,2}(?:[ ._-]?e\d{1,3})?|episode[ ._-]?\d{1,3}|ep[ ._-]?\d{1,3}|第\s*\d+\s*[集话話期]|season[ ._-]*\d+", s):
        return True
    if re.fullmatch(r"(?i)chs|cht|gb|big5|sc|tc|eng|jpn|jp|kor|kr|zh", s):
        return True
    if re.fullmatch(r"(?i)(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|net|org|info|xyz|top|vip|cc)", s):
        return True
    if re.search(r"(?i)字幕|字幕组|字幕組|压制|壓制|发布|發布|搬运|搬運|简繁|簡繁|简中|繁中|簡中|繁中|简体|繁体|簡體|繁體|中字|双语|雙語|高清|超清|蓝光|藍光|全集|完结|完結", s) and len(s) <= 24:
        return True
    return False


def _looks_release_group_token(text: str) -> bool:
    s = (text or "").strip()
    if not s or len(s) > 24:
        return False
    if re.search(r"(?i)字幕|组$|組$|压制|发布|搬运|fansub|subs?|team|group|studio|rip|house|raws?|屋$|社$|坊$|团$", s):
        return True
    if re.fullmatch(r"[A-Za-z0-9@._\- ]{2,24}", s) and not re.fullmatch(r"(?i)rec|vhs|hdr|uhd|4k|s\d+e\d+", s):
        return True
    return False


def _strip_leading_bracket_groups(stem: str) -> str:
    """去掉文件名开头的发布组/画质标签，如 [SubGroup][Title] -> Title。"""
    text = (stem or "").lstrip()
    if not text.startswith(("[", "【")):
        return stem
    rest = text
    consumed = False
    while rest and rest[0] in "[【":
        m = re.match(r"^[\[【]([^\]】]*)[\]】]\s*", rest)
        if not m:
            break
        inner = m.group(1).strip()
        if not (_looks_release_group_token(inner) or _bracket_is_noise(inner)):
            break
        rest = rest[m.end():]
        consumed = True
    if consumed and rest and re.search(r"[0-9A-Za-z\u3400-\u9fff]", rest):
        # 后面若只是续集数字（如 [REC] 2）则不要误删片名
        if re.fullmatch(r"[\d\s._\-]+", rest.strip()):
            return stem
        return rest.lstrip()
    return stem


def _clean_title_text(text: str) -> str:
    t = _DOMAIN_RE.sub(" ", text or "")

    def repl(m: re.Match[str]) -> str:
        inner = m.group(1).strip()
        if not inner or _bracket_is_noise(inner):
            return " "
        return " " + inner + " "

    t = re.sub(r"[\[【]([^\]】]*)[\]】]", repl, t)
    t = re.sub(r"[\s._\-\(\[【]+$", "", t)
    t = re.sub(r"^[\s._\-\]】\)]+", "", t)
    return _norm_spaces(t)


def _bracket_only_media_title(stem: str) -> str:
    """处理整段都由方括号组成的动画命名，如 [SubGroup][葬送的芙莉莲][01][1080p]。"""
    text = (stem or "").strip()
    if not text.startswith(("[", "【")):
        return ""
    outside = re.sub(r"[\[【][^\]】]*[\]】]", " ", text)
    if re.sub(r"[\s._\-]+", "", outside):
        return ""
    segments = re.findall(r"[\[【]\s*([^\]】]*?)\s*[\]】]", text)
    meaningful = [seg for seg in segments if seg and not _bracket_is_noise(seg)]
    if not meaningful:
        return ""
    # 典型结构 [字幕组][片名][集数][画质]：第一个通常是发布组，其余合并为片名
    cand = " ".join(meaningful[1:]) if len(meaningful) >= 2 else meaningful[0]
    cand = _clean_title_text(cand)
    return cand if cand and not _title_is_weak(cand) else ""


def _parse_season_from_folder(folder_name: str) -> int | None:
    if not folder_name:
        return None
    text = folder_name.strip()
    for pat in (
        re.compile(r"(?i)^season[ ._-]*(\d{1,2})$"),
        re.compile(r"(?i)^s(\d{1,2})$"),
        re.compile(r"(?i)^series[ ._-]*(\d{1,2})$"),
        re.compile(r"^第\s*(\d{1,2})\s*季$"),
    ):
        m = pat.search(text)
        if m:
            return int(m.group(1))
    m = re.search(r"(?i)\bseason[ ._-]*(\d{1,2})\b", text)
    if m:
        return int(m.group(1))
    return None


def _strip_ext(name: str) -> tuple[str, str]:
    stem, ext = os.path.splitext(name)
    return stem, ext.lower()


def _clean_title_before(stem: str, cut_index: int) -> str:
    title = stem[:cut_index]
    title = re.sub(r"[\s._\-\(\[【]+$", "", title)
    title = re.sub(r"^[\s._\-\]】\)]+", "", title)
    title = title.replace("_", " ").strip()
    return _clean_title_text(_norm_spaces(title))


def parse_media_name(
    filename: str,
    *,
    parent_dir: str = "",
    strm_url: str = "",
    nfo: dict[str, Any] | None = None,
) -> MediaInfo:
    """解析媒体文件名，得到用于字幕搜索的结构化信息。"""
    nfo = nfo or {}
    base = os.path.basename(filename)
    stem, ext = _strip_ext(base)
    is_strm = ext == ".strm"

    working_stem = stem
    # ① .strm 文件名过于通用时，尝试使用 URL 中的文件名
    if is_strm and strm_url and _is_generic_stem(stem):
        url_name = _name_from_url(strm_url)
        if url_name and not _is_generic_stem(url_name):
            working_stem = _strip_ext(url_name)[0]

    raw_title = working_stem
    info = MediaInfo(raw_title=raw_title, strm_url=strm_url)

    parent_name = os.path.basename(parent_dir.rstrip("/\\")) if parent_dir else ""
    folder_season = _parse_season_from_folder(parent_name)
    folder_title = ""
    if folder_season is not None and parent_dir:
        grand = os.path.dirname(parent_dir.rstrip("/\\"))
        folder_title = os.path.basename(grand) if grand else ""
    folder_title_clean = _clean_folder_title(folder_title) if folder_title else ""
    if folder_title_clean and _alias_key(folder_title_clean) in _GENERIC_ALIAS_KEYS:
        folder_title_clean = ""
    parent_clean = _clean_folder_title(parent_name) if parent_name else ""
    if parent_clean and _alias_key(parent_clean) in _GENERIC_ALIAS_KEYS:
        parent_clean = ""

    # ② 电视剧集数识别
    season = episode = None
    for pat in _TV_PATTERNS:
        m = pat.search(working_stem)
        if not m:
            continue
        s_val, e_val = _to_int_token(m.group(1)), _to_int_token(m.group(2))
        if s_val is None or e_val is None:
            continue
        if 0 <= s_val <= 60 and 0 < e_val <= 999:
            season, episode = s_val, e_val
            break

    leading_anime = bool(re.match(r"^\s*[\[【]", working_stem))
    # 仅在明确的季目录/NFO 标记下启用带空格或连字符的集数猜测，避免把《Apollo 13》《Catch-22》误判成剧集
    folder_hint_tv = folder_season is not None or bool(nfo.get("is_tv"))

    # 动画/剧集命名的 “ - 01 ”“Show-01”“Show 01” 形式
    if season is None and episode is None:
        for pat in (_ANIME_EP_RE, _ANIME_COMPACT_EP_RE):
            m = pat.search(working_stem)
            if not m:
                continue
            if pat is _ANIME_COMPACT_EP_RE:
                if not folder_hint_tv:
                    continue
            elif not (folder_hint_tv or leading_anime):
                continue
            ep_val = _to_int_token(m.group(1))
            if ep_val is not None and 0 < ep_val <= 999:
                episode = ep_val
                season = folder_season if folder_season is not None else 1
                break
    if season is None and episode is None:
        # [SubGroup][Title][01][1080p]
        m = _BRACKET_EP_RE.search(working_stem)
        if m and (folder_hint_tv or leading_anime):
            ep_val = _to_int_token(m.group(1))
            if ep_val is not None and 0 < ep_val <= 999:
                episode = ep_val
                season = folder_season if folder_season is not None else 1
        if episode is None and folder_hint_tv:
            m = re.search(r"(?<![0-9A-Za-z])[ ._](\d{1,3})(?:v\d)?(?:\s*[\[\(（【]|\s*$)", working_stem)
            if m:
                ep_val = _to_int_token(m.group(1))
                if ep_val is not None and 0 < ep_val <= 999:
                    episode = ep_val
                    season = folder_season if folder_season is not None else 1
    if season is None and episode is None:
        # 纯集数文件名：Season 01/01.mkv、Show (2016)/01.mkv
        m = re.fullmatch(r"\s*(?:第\s*)?(\d{1,3}|[零一二三四五六七八九十两]{1,4})\s*(?:[话話期]|集)?\s*(?:v\d+)?\s*", working_stem, re.I)
        if m and (folder_hint_tv or (bool(parent_clean) and folder_season is None)):
            ep_val = _to_int_token(m.group(1))
            if ep_val is not None and 0 < ep_val <= 999:
                episode = ep_val
                season = folder_season if folder_season is not None else 1
    if episode is None:
        for pat in _TV_EP_ONLY:
            m = pat.search(working_stem)
            if not m:
                continue
            ep_val = _to_int_token(m.group(1))
            if ep_val is None or not (0 < ep_val <= 999):
                continue
            episode = ep_val
            season = folder_season if folder_season is not None else (season if season is not None else 1)
            break
    if season is None and folder_season is not None and episode is not None:
        season = folder_season

    # NFO 补全
    if season is None and nfo.get("season") is not None:
        try:
            season = int(nfo.get("season"))
        except (TypeError, ValueError):
            season = None
    if episode is None and nfo.get("episode") is not None:
        try:
            episode = int(nfo.get("episode"))
        except (TypeError, ValueError):
            episode = None

    is_tv = bool(episode is not None and (season is not None or nfo.get("is_tv") or folder_season is not None))
    if nfo.get("is_tv") and episode is None and nfo.get("episode") is not None:
        try:
            episode = int(nfo.get("episode"))
        except (TypeError, ValueError):
            episode = None
        is_tv = episode is not None
    if season is not None and episode is not None:
        is_tv = True

    # ③ 标题提取：支持 [SubGroup][片名][01][1080p] 等动画命名
    bracket_title = _bracket_only_media_title(working_stem)
    if bracket_title:
        title = bracket_title
    else:
        title_source = _strip_leading_bracket_groups(working_stem)
        cut_candidates: list[int] = []
        year_positions = _year_positions(title_source)
        if year_positions:
            cut_candidates.append(year_positions[0][0])
        m_tag = _TAG_PATTERN.search(title_source)
        if m_tag:
            cut_candidates.append(m_tag.start())
        if episode is not None and is_tv:
            ep_pos = None
            for pat in (
                r"(?i)s\d{1,2}[ ._-]?e\d{1,3}",
                r"(?i)(?:^|[^a-z0-9])(?:\d{1,2}x\d{1,3})(?:[^a-z0-9]|$)",
                r"第\s*(?:\d{1,2}|[零一二三四五六七八九十两]{1,3})\s*[季集话話期]",
                r"(?i)(?:^|[^a-z0-9])(?:episode|ep|e)[ ._-]?\d{1,3}(?:[^a-z0-9]|$)",
            ):
                mm = re.search(pat, title_source)
                if mm:
                    pos = mm.start()
                    ep_pos = pos if ep_pos is None else min(ep_pos, pos)
            for pat in (_ANIME_EP_RE, _ANIME_COMPACT_EP_RE, _BRACKET_EP_RE):
                mm = pat.search(title_source)
                if not mm:
                    continue
                if pat is _ANIME_COMPACT_EP_RE and not folder_hint_tv:
                    continue
                if pat is _BRACKET_EP_RE and not (folder_hint_tv or leading_anime):
                    continue
                ep_pos = mm.start() if ep_pos is None else min(ep_pos, mm.start())
            if ep_pos is not None:
                cut_candidates.append(ep_pos)
        if cut_candidates:
            title = _clean_title_before(title_source, min(cut_candidates))
        else:
            title = _clean_title_text(title_source)

    # 去掉标题中残留的单独年份括号等
    title = re.sub(r"[\(\[（【]\s*(?:19|20)\d{2}\s*[\)\]）】]", "", title).strip(" ._-")
    title = _clean_title_text(title)

    def _usable_fallback(text: str) -> str:
        cleaned = _clean_title_text(text or "")
        if not cleaned or _title_is_weak(cleaned):
            return ""
        if _alias_key(cleaned) in _GENERIC_ALIAS_KEYS:
            return ""
        return cleaned

    # 标题为空 / 太泛（例如 01.mkv、Episode 03.mkv）时，用剧集文件夹名或 NFO 片名
    if _title_is_weak(title):
        fallback = ""
        if nfo.get("showtitle"):
            fallback = _usable_fallback(str(nfo["showtitle"]))
        if not fallback and folder_title_clean:
            fallback = _usable_fallback(folder_title_clean)
        if not fallback and nfo.get("title"):
            fallback = _usable_fallback(str(nfo["title"]))
        if not fallback and parent_clean and folder_season is None:
            fallback = _usable_fallback(parent_clean)
        if fallback:
            title = fallback

    # ④ 年份
    year_found = _year_positions(working_stem)
    year = year_found[0][1] if year_found else None
    if year is None and nfo.get("year"):
        try:
            y = int(str(nfo["year"])[:4])
            if 1900 <= y <= time.localtime().tm_year + 2:
                year = y
        except (TypeError, ValueError):
            pass
    if year is None and folder_title:
        fy = _find_year(folder_title)
        if fy:
            year = fy
    if year is None and parent_name and folder_season is None:
        fy = _find_year(parent_name)
        if fy:
            year = fy

    resolution, source, group = _extract_quality(working_stem)
    alt_title = _derive_alt_title(title)
    if not alt_title:
        for key in ("originaltitle", "original_title", "showtitle"):
            val = str(nfo.get(key) or "").strip()
            if val and val.lower() != title.lower():
                alt_title = val
                break

    original_title = title
    # 电视剧目录名有时比文件名中的标题更准确（如 “01.mkv” 位于 “怪奇物语 (2016)/Season 01/”）
    if is_tv and folder_title_clean:
        ft = folder_title_clean
        fyear = _find_year(folder_title)
        if _title_is_weak(title) or (_title_title_ratio(title, ft) < 0.5 and ft):
            title = ft
            alt_title = _derive_alt_title(ft) or alt_title
            if year is None and fyear:
                year = fyear

    title = re.sub(r"(?<=[A-Za-z0-9])\.(?=[A-Za-z0-9])", " ", title)
    title = re.sub(r"\s+", " ", title).strip()
    alt_title = re.sub(r"(?<=[A-Za-z0-9])\.(?=[A-Za-z0-9])", " ", alt_title)
    alt_title = re.sub(r"\s+", " ", alt_title).strip()

    # 收集中英文/NFO/目录别名，字幕库搜索和匹配打分都会用到
    alias_candidates: list[str] = [title, alt_title, original_title]
    if is_tv:
        for key in ("showtitle", "originaltitle", "original_title"):
            val = str(nfo.get(key) or "").strip()
            if val:
                alias_candidates.append(val)
        if folder_title:
            alias_candidates.append(_clean_folder_title(folder_title))
        if parent_name and folder_season is None:
            cleaned_parent = _clean_folder_title(parent_name)
            if cleaned_parent:
                alias_candidates.append(cleaned_parent)
    else:
        for key in ("title", "originaltitle", "original_title", "showtitle"):
            val = str(nfo.get(key) or "").strip()
            if val:
                alias_candidates.append(val)
        if parent_name:
            cleaned_parent = _clean_folder_title(parent_name)
            if cleaned_parent and (
                _find_year(parent_name) is not None or _alias_key(cleaned_parent) not in _GENERIC_ALIAS_KEYS
            ):
                alias_candidates.append(cleaned_parent)
        if folder_title:
            alias_candidates.append(_clean_folder_title(folder_title))

    aliases: list[str] = []
    seen_alias_keys: set[str] = set()
    for base_title in (title, alt_title):
        key = _alias_key(base_title)
        if key:
            seen_alias_keys.add(key)
    for cand in alias_candidates:
        for variant in _title_variants(cand):
            if not _valid_alias(variant):
                continue
            key = _alias_key(variant)
            if not key or key in seen_alias_keys:
                continue
            seen_alias_keys.add(key)
            aliases.append(variant)
            if len(aliases) >= 8:
                break
        if len(aliases) >= 8:
            break
    if not alt_title and aliases:
        for a in aliases:
            if _other_language(title, a):
                alt_title = a
                break

    info.title = title.strip()
    info.alt_title = alt_title.strip()
    info.aliases = aliases
    info.year = year
    info.season = season if is_tv else None
    info.episode = episode if is_tv else None
    info.is_tv = bool(is_tv)
    info.resolution = resolution
    info.source = source
    info.group_name = group
    info.from_nfo = dict(nfo)
    return info

def _title_title_ratio(a: str, b: str) -> float:
    from difflib import SequenceMatcher
    from .util import normalize_title

    na, nb = normalize_title(a), normalize_title(b)
    if not na or not nb:
        return 0.0
    return SequenceMatcher(None, na, nb).ratio()


def _title_is_weak(title: str) -> bool:
    t = (title or "").strip()
    if len(t) < 2:
        return True
    if re.fullmatch(r"(?i)[\d\s._\-]+", t):
        # 《1917》《2012》这类纯数字电影片名不应被当成弱标题
        if re.fullmatch(r"(?:19|20)\d{2}", t):
            return False
        return True
    if re.fullmatch(r"(?i)(?:s\d+e\d+|e\d+|ep\d+|episode\s*\d+|第?\d+[集话話期]?)", t):
        return True
    return False


def _clean_folder_title(folder_name: str) -> str:
    name = (folder_name or "").strip().replace("_", " ")
    if not name:
        return ""
    bracket = _bracket_only_media_title(name)
    if bracket:
        return _norm_spaces(bracket)
    name = _strip_leading_bracket_groups(name)
    name = _DOMAIN_RE.sub(" ", name)
    name = re.sub(r"[\(\[（【]\s*(?:19|20)\d{2}\s*[\)\]）】]", "", name)
    name = re.sub(r"(?i)\s*(?:season[ ._-]*\d+|s\d{1,2}|第\s*[0-9一二三四五六七八九十]+\s*季)$", "", name)
    # 目录名里带年份/质量标记时，截掉标记后面的部分（例如「星际穿越 2014 1080p」）
    cut: int | None = None
    m_tag = _TAG_PATTERN.search(name)
    if m_tag and m_tag.start() >= 2 and re.search(r"[\u3400-\u9fffA-Za-z]", name[: m_tag.start()]):
        cut = m_tag.start()
    for m in _YEAR_RE.finditer(name):
        if re.search(r"[\u3400-\u9fffA-Za-z]", name[: m.start()]):
            pos = m.start()
            if cut is None or pos < cut:
                cut = pos
            break
    if cut is not None:
        candidate = name[:cut].rstrip(" ._-")
        if candidate:
            name = candidate
    return _norm_spaces(name)


_GENERIC_ALIAS_KEYS = {
    "movie", "movies", "film", "films", "tv", "tvshow", "tvshows", "show", "shows",
    "series", "video", "videos", "media", "download", "downloads", "subtitle", "subtitles",
    "season", "complete", "unknown", "anime", "电影", "电视剧", "剧集", "视频", "媒体",
    "下载", "字幕", "动画", "动漫", "影视", "影片", "合集",
}


def _alias_key(text: str) -> str:
    return re.sub(r"[^0-9a-z\u3400-\u9fff]+", "", str(text or "").casefold())


def _valid_alias(text: str) -> bool:
    t = str(text or "").strip(" ._-")
    if len(t) < 2 or len(t) > 100:
        return False
    key = _alias_key(t)
    if not key or key in _GENERIC_ALIAS_KEYS:
        return False
    if re.fullmatch(r"\d+", key):
        return False
    return bool(re.search(r"[0-9a-zA-Z\u3400-\u9fff]", t))


def _title_variants(text: str) -> list[str]:
    """把标题拆成完整标题、中文部分、英文部分等候选，便于多语言字幕库搜索。"""
    base = _clean_folder_title(text)
    if not base:
        return []
    raw_variants = [
        base,
        re.sub(r"(?<=[A-Za-z0-9])\.(?=[A-Za-z0-9])", " ", base),
        re.sub(r"\.+", " ", base),
    ]
    cjk_parts = re.findall(r"[\u3400-\u9fff0-9]+", base)
    latin_parts = re.findall(r"[A-Za-z][A-Za-z0-9'&:,.!?]*", base)
    cjk = " ".join(p for p in cjk_parts if p).strip(" ,.-")
    latin = " ".join(latin_parts).strip(" ,.-")
    if cjk and latin:
        raw_variants.extend([cjk, latin])
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_variants:
        t = re.sub(r"\s+", " ", item).strip(" ._-")
        if not t:
            continue
        key = t.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(t)
    return out


def _other_language(a: str, b: str) -> bool:
    ab, bb = has_cjk(a), has_cjk(b)
    if ab != bb:
        return True
    if not ab and bool(re.search(r"[A-Za-z]", b)) and bool(re.search(r"[A-Za-z]", a)):
        return bool(_alias_key(a)) and _alias_key(a) != _alias_key(b)
    return False


def add_title_aliases(media: MediaInfo, values: list[str], *, limit: int = 8) -> list[str]:
    """把多个候选标题整理成去重后的别名列表，必要时同步补全 alt_title。"""
    seen: set[str] = set()
    for item in [media.title, media.alt_title, *(media.aliases or [])]:
        key = _alias_key(item)
        if key:
            seen.add(key)
    added: list[str] = []
    for cand in values or []:
        if len(media.aliases) >= limit:
            break
        for variant in _title_variants(cand):
            if not _valid_alias(variant):
                continue
            key = _alias_key(variant)
            if not key or key in seen:
                continue
            if len(media.aliases) >= limit:
                break
            seen.add(key)
            media.aliases.append(variant)
            added.append(variant)
    if not media.alt_title and added:
        for alias in added:
            if _other_language(media.title, alias):
                media.alt_title = alias
                break
        if not media.alt_title:
            media.alt_title = added[0]
    return added


def _is_generic_stem(stem: str) -> bool:
    s = (stem or "").strip().lower()
    if not s:
        return True
    if s in _GENERIC_NAMES:
        return True
    if re.fullmatch(r"\d{1,4}", s):
        return True
    return False


def _name_from_url(url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(url.strip())
        names: list[str] = []
        path = urllib.parse.unquote(parsed.path or "")
        base = os.path.basename(path.rstrip("/"))
        if base.lower().endswith(".strm"):
            base = base[:-5]
        names.append(base)
        # 播放器直链常见的文件名放在查询参数里（如 ?name=xxx.mkv 或 ?file=/a/b.mkv）
        qs = urllib.parse.parse_qs(parsed.query or "")
        for key in ("name", "file", "filename", "title", "path", "movie", "video"):
            for val in qs.get(key, []):
                item = os.path.basename(urllib.parse.unquote(str(val)).rstrip("/"))
                if item.lower().endswith(".strm"):
                    item = item[:-5]
                if item:
                    names.append(item)
        for name in names:
            if name and not _is_generic_stem(os.path.splitext(name)[0]):
                return name
        return names[0] if names else ""
    except Exception:
        return ""


def read_strm_file(path: str) -> str:
    """读取 .strm 文件中的目标地址（忽略空行和 # 注释）。"""
    try:
        with open(path, "rb") as fh:
            raw = fh.read(8192)
    except OSError:
        return ""
    text = raw.decode("utf-8", errors="ignore")
    for line in text.splitlines():
        line = line.strip().lstrip("\ufeff")
        if not line or line.startswith("#"):
            continue
        return line
    return ""


def _parse_nfo_file(path: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    try:
        with open(path, "rb") as fh:
            raw = fh.read(512 * 1024)
    except OSError:
        return out
    text = raw.decode("utf-8", errors="ignore")
    if not text.strip():
        return out

    def pick(tag: str) -> str:
        m = re.search(rf"<{tag}[^>]*>\s*(.*?)\s*</{tag}>", text, re.S | re.I)
        if not m:
            return ""
        val = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", m.group(1), flags=re.S)
        val = re.sub(r"<[^>]+>", " ", val)
        return re.sub(r"\s+", " ", val).strip()

    for key in ("title", "originaltitle", "showtitle", "year", "season", "episode", "premiered", "aired", "releasedate"):
        val = pick(key)
        if val:
            out[key] = val
    # uniqueid / imdb
    m = re.search(r"<uniqueid[^>]*type=[\"']([^\"']+)[\"'][^>]*>\s*([^<]+)", text, re.I)
    if m:
        out[f"{m.group(1).lower()}_id"] = m.group(2).strip()
    m = re.search(r"<imdbid>\s*(tt\d+)", text, re.I) or re.search(r"<id>\s*(tt\d+)", text, re.I)
    if m:
        out["imdb_id"] = m.group(1)
    m = re.search(r"<tmdbid>\s*(\d+)", text, re.I)
    if m:
        out["tmdb_id"] = m.group(1)

    # 数值化
    for key in ("year", "season", "episode"):
        if key in out:
            m = re.search(r"\d+", str(out[key]))
            if m:
                try:
                    out[key] = int(m.group(0))
                except ValueError:
                    out.pop(key, None)
            else:
                out.pop(key, None)
    if out.get("season") is not None or out.get("episode") is not None or "showtitle" in out:
        out["is_tv"] = True
    # aired 日期兜底年份
    if "year" not in out:
        for key in ("premiered", "aired", "releasedate"):
            m = re.search(r"((?:19|20)\d{2})", str(out.get(key) or ""))
            if m:
                out["year"] = int(m.group(1))
                break
    return out


def _existing_file_ci(directory: str, filename: str) -> str:
    """大小写不敏感地查找目录下的文件（fnOS/Linux 默认区分大小写）。"""
    if not directory:
        return ""
    direct = os.path.join(directory, filename)
    if os.path.isfile(direct):
        return direct
    target = filename.casefold()
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.is_file() and entry.name.casefold() == target:
                    return entry.path
    except OSError:
        pass
    return ""


def read_nfo_for(media_path: str) -> dict[str, Any]:
    """读取同名 NFO / movie.nfo / tvshow.nfo，合并为提示信息。"""
    directory = os.path.dirname(media_path) or "."
    stem = os.path.splitext(os.path.basename(media_path))[0]
    merged: dict[str, Any] = {}
    parent = os.path.dirname(directory)
    candidates = [
        _existing_file_ci(directory, stem + ".nfo"),
        _existing_file_ci(directory, "tvshow.nfo"),
        _existing_file_ci(parent, "tvshow.nfo"),
        _existing_file_ci(directory, "movie.nfo"),
        _existing_file_ci(directory, "season.nfo"),
    ]
    # 对电视剧：tvshow 提供剧名/年份，单集 nfo 提供集标题/季集
    episode_nfo: dict[str, Any] = {}
    tvshow_nfo: dict[str, Any] = {}
    movie_nfo: dict[str, Any] = {}
    season_nfo: dict[str, Any] = {}
    seen: set[str] = set()
    for cand in candidates:
        if not cand or not os.path.isfile(cand) or not gateway.can_access(cand):
            continue
        norm_cand = os.path.normcase(os.path.realpath(cand))
        if norm_cand in seen:
            continue
        seen.add(norm_cand)
        data = _parse_nfo_file(cand)
        if not data:
            continue
        base = os.path.basename(cand).lower()
        if base == "tvshow.nfo":
            tvshow_nfo.update(data)
        elif base == "movie.nfo":
            movie_nfo.update(data)
        elif base == "season.nfo":
            season_nfo.update(data)
        else:
            episode_nfo.update(data)
    merged.update(season_nfo)
    merged.update(tvshow_nfo)
    merged.update(movie_nfo)
    # 同名 nfo：可能是单集信息（带 season/episode/showtitle），也可能是电影信息（带 title/originaltitle）
    is_episode = bool(episode_nfo and (episode_nfo.get("is_tv") or tvshow_nfo))
    if season_nfo and ("season" in season_nfo or season_nfo.get("is_tv")):
        is_episode = True
    showtitle = episode_nfo.get("showtitle") or tvshow_nfo.get("title")
    if not showtitle and not season_nfo:
        showtitle = merged.get("title")
    for key in ("season", "episode", "title", "aired"):
        if key in episode_nfo:
            merged[key] = episode_nfo[key]
    if episode_nfo and not is_episode:
        # 同名电影 NFO：同时保留 title 与 originaltitle 作为中英文别名
        if episode_nfo.get("originaltitle"):
            merged["originaltitle"] = episode_nfo["originaltitle"]
        if episode_nfo.get("title"):
            merged["title"] = episode_nfo["title"]
    if movie_nfo:
        # movie.nfo 的 title 是电影名
        merged["title"] = movie_nfo.get("title", merged.get("title", ""))
        if movie_nfo.get("originaltitle"):
            merged["originaltitle"] = movie_nfo["originaltitle"]
    if tvshow_nfo or is_episode:
        merged["is_tv"] = True
        if showtitle:
            merged["showtitle"] = showtitle
    return merged


def build_media_info(path: str) -> MediaInfo:
    """根据实际媒体文件路径解析媒体信息（自动处理 .strm 与 NFO）。"""
    base = os.path.basename(path)
    stem, ext = _strip_ext(base)
    directory = os.path.dirname(path)
    nfo = read_nfo_for(path)
    strm_url = ""
    if ext == ".strm":
        strm_url = read_strm_file(path)
    info = parse_media_name(base, parent_dir=directory, strm_url=strm_url, nfo=nfo)
    return info


def find_existing_subtitles(media_path: str) -> list[str]:
    """检测媒体同目录下已存在的同名字幕文件（含 xxx.zh.srt 等语言后缀）。"""
    directory = os.path.dirname(media_path) or "."
    base = os.path.basename(media_path)
    stem = os.path.splitext(base)[0]
    found: list[str] = []
    try:
        entries = os.scandir(directory)
    except OSError:
        return found
    with entries:
        for entry in entries:
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
            except OSError:
                continue
            name = entry.name
            low = name.lower()
            if not any(low.endswith(ext) for ext in SUBTITLE_EXTS):
                continue
            if name.startswith(stem + ".") or os.path.splitext(name)[0] == stem:
                found.append(entry.path)
    found.sort()
    return found


def subtitle_format_of(filename: str) -> str:
    ext = os.path.splitext(filename)[1].lower().lstrip(".")
    if ext in ("srt", "ass", "ssa", "sub", "idx", "sup", "vtt", "smi", "smi", "sami"):
        return "smi" if ext == "sami" else ext
    if ext in ("lrc",):
        return "lrc"
    return ext or "srt"


def valid_naming_template(template: str) -> bool:
    """只接受界面列出的变量，防止把格式说明或路径当成文件名。"""
    if not template.endswith(".{ext}") or len(template) > 120:
        return False
    literal = re.sub(r"\{(?:name|lang|title|provider|ext)\}", "", template)
    return not re.search(r"[{}\\/\x00-\x1f]", literal)


def output_subtitle_path(
    media_path: str,
    language: str,
    fmt: str,
    naming: str = "lang",
    template: str = "{name}.{lang}.{ext}",
    provider: str = "",
    title: str = "",
) -> str:
    """根据命名规则生成字幕输出路径。"""
    from .util import lang_short

    directory = os.path.dirname(media_path)
    stem = os.path.splitext(os.path.basename(media_path))[0]
    ext = (fmt or "srt").lower().lstrip(".")
    if ext in ("sub", "idx") and fmt:
        ext = fmt
    lang = lang_short(language)
    if naming == "same":
        filename = f"{stem}.{ext}"
    elif naming == "custom" and valid_naming_template(template):
        filename = template.format(
            name=stem, lang=lang, ext=ext, provider=provider, title=(title or "").replace("/", " "),
        )
    else:
        filename = f"{stem}.{lang}.{ext}"
    filename = filename.replace("/", "_").replace("\x00", "")
    return os.path.join(directory, filename)


def is_excluded_name(filename: str, keywords: list[str] | None = None) -> bool:
    low = filename.lower()
    words = [w for w in re.split(r"[\s._\-\[\]\(\)]+", low) if w]
    for kw in keywords or []:
        k = str(kw or "").strip().lower()
        if not k:
            continue
        if any(ch in k for ch in " 中文"):
            if k in low:
                return True
        elif k in words or (len(k) >= 5 and k in low):
            return True
    return False


def is_junk_dir(name: str) -> bool:
    return not name or name.startswith(".") or name in JUNK_DIRS


def media_kind(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    if ext in STRM_EXTS:
        return "strm"
    if ext in VIDEO_EXTS:
        return "video"
    return ""


# 兼容旧命名
parse_media = parse_media_name
