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

_TV_PATTERNS = [
    re.compile(r"(?i)(?:^|[^a-z0-9])s(\d{1,2})[ ._-]?e(\d{1,3})(?:[^a-z0-9]|$)"),
    re.compile(r"(?i)(?:^|[^a-z0-9])(\d{1,2})x(\d{1,3})(?:[^a-z0-9]|$)"),
    re.compile(r"(?i)(?:season|series)[ ._-]?(\d{1,2})[ ._-]?(?:episode|ep\.?)[ ._-]?(\d{1,3})"),
    re.compile(r"第\s*(\d{1,2})\s*季.*?第\s*(\d{1,3})\s*[集话話期]"),
    re.compile(r"S(\d{1,2})E(\d{1,3})"),
]
_TV_EP_ONLY = [
    re.compile(r"第\s*(\d{1,3})\s*[集话話期]"),
    re.compile(r"(?i)(?:^|[^a-z0-9])ep[ ._-]?(\d{1,3})(?:[^a-z0-9]|$)"),
    re.compile(r"(?i)(?:^|[^a-z0-9])e(\d{1,3})(?:[^a-z0-9]|$)"),
]
_SEASON_ONLY = [
    re.compile(r"(?i)(?:^|[^a-z0-9])(?:season|series|s)[ ._-]?(\d{1,2})(?:[^a-z0-9]|$)"),
    re.compile(r"第\s*(\d{1,2})\s*季"),
]
_YEAR_RE = re.compile(r"(?<![0-9])((?:19|20)\d{2})(?![0-9pPiIkK])")
_ANIME_EP_RE = re.compile(r"(?:^|\s)-\s*(\d{1,3})(?:v\d)?(?:\s*[\[\(]|$)")
_GROUP_TAIL_RE = re.compile(r"-([A-Za-z0-9][A-Za-z0-9@._]{1,24})$")
_BRACKET_GROUP_RE = re.compile(r"^\s*[\[【]([^\]】]{2,24})[\]】]")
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


def _find_year(stem: str) -> int | None:
    for m in _YEAR_RE.finditer(stem):
        before = stem[: m.start()]
        # 标题开头就是一个年份数字（如电影《1917》《2012》）时不能当作年份
        if not re.search(r"[\u3400-\u9fffA-Za-z]", before):
            continue
        year = int(m.group(1))
        if 1900 <= year <= time.localtime().tm_year + 2:
            return year
    return None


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
    return _norm_spaces(title)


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
    if is_strm and strm_url:
        if _is_generic_stem(stem):
            url_name = _name_from_url(strm_url)
            if url_name and not _is_generic_stem(url_name):
                working_stem = _strip_ext(url_name)[0]

    raw_title = working_stem
    info = MediaInfo(raw_title=raw_title, strm_url=strm_url)

    # ② 电视剧集数识别
    season = episode = None
    tv_text = working_stem
    for pat in _TV_PATTERNS:
        m = pat.search(tv_text)
        if m:
            try:
                s, e = int(m.group(1)), int(m.group(2))
            except (TypeError, ValueError):
                continue
            if 0 <= s <= 60 and 0 < e <= 999:
                season, episode = s, e
                break

    folder_season = None
    parent_name = os.path.basename(parent_dir.rstrip("/\\")) if parent_dir else ""
    folder_season = _parse_season_from_folder(parent_name)
    folder_title = ""
    if folder_season is not None and parent_dir:
        grand = os.path.dirname(parent_dir.rstrip("/\\"))
        folder_title = os.path.basename(grand) if grand else ""

    # 动画/剧集命名的 “ - 01 ” 形式：只在目录带季信息或 NFO 表明是剧集时启用
    if season is None and episode is None:
        folder_hint_tv = folder_season is not None or bool(nfo.get("is_tv"))
        m = _ANIME_EP_RE.search(working_stem)
        if m and (folder_hint_tv or re.match(r"^\s*[\[【]", working_stem)):
            episode = int(m.group(1))
            season = folder_season if folder_season is not None else 1
    if episode is None:
        for pat in _TV_EP_ONLY:
            m = pat.search(working_stem)
            if m:
                episode = int(m.group(1))
                season = folder_season if folder_season is not None else (season if season is not None else 1)
                break
    if season is None and folder_season is not None and episode is not None:
        season = folder_season

    # NFO 补全
    if season is None and nfo.get("season") is not None:
        season = nfo.get("season")
    if episode is None and nfo.get("episode") is not None:
        episode = nfo.get("episode")

    is_tv = bool(episode is not None and (season is not None or nfo.get("is_tv") or folder_season is not None))
    if nfo.get("is_tv") and episode is None and nfo.get("episode") is not None:
        episode = nfo.get("episode")
        is_tv = True
    if season is not None and episode is not None:
        is_tv = True

    # ③ 标题截断：找最早的“年份 / 质量标记 / 剧集标记 / 中文标签”位置
    cut_candidates: list[int] = []
    for m in _YEAR_RE.finditer(working_stem):
        before = working_stem[: m.start()]
        if re.search(r"[\u3400-\u9fffA-Za-z]", before):
            year_cand = int(m.group(1))
            if 1900 <= year_cand <= time.localtime().tm_year + 2:
                cut_candidates.append(m.start())
                break
    m_tag = _TAG_PATTERN.search(working_stem)
    if m_tag:
        cut_candidates.append(m_tag.start())
    if season is not None and episode is not None:
        for m in re.finditer(r"(?i)s\d{1,2}[ ._-]?e\d{1,3}|第\s*\d{1,2}\s*[季集话話期]|\b\d{1,2}x\d{1,3}\b", working_stem):
            cut_candidates.append(m.start())
            break
    if cut_candidates:
        cut = min(cut_candidates)
        title = _clean_title_before(working_stem, cut)
    else:
        title = _norm_spaces(re.sub(r"[\[【][^\]】]*[\]】]", " ", working_stem))
        title = _clean_title_before(title + " ", len(title) + 1)

    # 去掉标题中残留的单独年份括号等
    title = re.sub(r"[\(\[（【]\s*(?:19|20)\d{2}\s*[\)\]）】]", "", title).strip(" ._-")

    # 标题为空 / 太泛（例如 01.mkv、S01E01.mkv）时，用剧集文件夹名或 NFO 片名
    if _title_is_weak(title):
        fallback = ""
        if nfo.get("showtitle"):
            fallback = str(nfo["showtitle"])
        elif folder_title:
            fallback = _clean_folder_title(folder_title)
        elif nfo.get("title"):
            fallback = str(nfo["title"])
        elif parent_name and folder_season is None:
            fallback = _clean_folder_title(parent_name)
        if fallback:
            title = fallback

    # ④ 年份
    year = _find_year(working_stem)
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

    resolution, source, group = _extract_quality(working_stem)
    alt_title = _derive_alt_title(title)
    if not alt_title:
        for key in ("originaltitle", "original_title", "showtitle"):
            val = str(nfo.get(key) or "").strip()
            if val and val.lower() != title.lower():
                alt_title = val
                break

    # 电视剧目录名有时比文件名中的标题更准确（如 “01.mkv” 位于 “怪奇物语 (2016)/Season 01/”）
    if is_tv and folder_title:
        ft = _clean_folder_title(folder_title)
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
    alias_candidates: list[str] = [title, alt_title]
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
    for base in (title, alt_title):
        key = _alias_key(base)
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
        return True
    if re.fullmatch(r"(?i)(?:s\d+e\d+|e\d+|ep\d+|episode\s*\d+|第?\d+[集话話期]?)", t):
        return True
    return False


def _clean_folder_title(folder_name: str) -> str:
    name = (folder_name or "").strip().replace("_", " ")
    if not name:
        return ""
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


def read_nfo_for(media_path: str) -> dict[str, Any]:
    """读取同名 NFO / movie.nfo / tvshow.nfo，合并为提示信息。"""
    directory = os.path.dirname(media_path) or "."
    stem = os.path.splitext(os.path.basename(media_path))[0]
    merged: dict[str, Any] = {}
    candidates = [os.path.join(directory, stem + ".nfo")]
    # 剧集目录中常见的 season.nfo / tvshow.nfo
    parent = os.path.dirname(directory)
    candidates += [
        os.path.join(directory, "tvshow.nfo"),
        os.path.join(parent, "tvshow.nfo") if parent else "",
        os.path.join(directory, "movie.nfo"),
    ]
    # 对电视剧：tvshow 提供剧名/年份，单集 nfo 提供集标题/季集
    episode_nfo: dict[str, Any] = {}
    tvshow_nfo: dict[str, Any] = {}
    movie_nfo: dict[str, Any] = {}
    seen: set[str] = set()
    for cand in candidates:
        if not cand or cand in seen or not os.path.isfile(cand) or not gateway.can_access(cand):
            continue
        seen.add(cand)
        data = _parse_nfo_file(cand)
        if not data:
            continue
        base = os.path.basename(cand).lower()
        if base == "tvshow.nfo":
            tvshow_nfo.update(data)
        elif base == "movie.nfo":
            movie_nfo.update(data)
        else:
            episode_nfo.update(data)
    merged.update(tvshow_nfo)
    merged.update(movie_nfo)
    # 同名 nfo：可能是单集信息（带 season/episode/showtitle），也可能是电影信息（带 title/originaltitle）
    is_episode = bool(episode_nfo and (episode_nfo.get("is_tv") or tvshow_nfo))
    showtitle = episode_nfo.get("showtitle") or tvshow_nfo.get("title") or merged.get("title")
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
