"""字幕候选建模与匹配评分。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, asdict
from difflib import SequenceMatcher
from typing import Any

from .episodes import markers
from .parser import MediaInfo
from .util import normalize_title

# 满分基准（常规电影：标题 40 + 年份 20 + 组 12 + 分辨率 5 + 片源 4 + 首选语言 26 + 双语 6 + 热度 5）
RAW_FULL = 118.0


@dataclass
class Candidate:
    provider: str
    uid: str
    title: str = ""
    release_name: str = ""
    release_names: list[str] = field(default_factory=list)
    language: str = "other"
    language_label: str = ""
    fmt: str = "srt"
    page_url: str = ""
    downloads: int = 0
    uploader: str = ""
    size: int = 0
    year: int | None = None
    season: int | None = None
    episode: int | None = None
    is_tv: bool | None = None
    ref: dict[str, Any] = field(default_factory=dict)
    note: str = ""
    score: float = 0.0
    score_detail: dict[str, Any] = field(default_factory=dict)
    reject_reason: str = ""

    def search_text(self) -> str:
        parts = [self.title, self.release_name] + list(self.release_names or [])
        return " ".join(p for p in parts if p)

    def public_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("ref", None)
        return d


_EPISODE_RANGE_RE = re.compile(
    # S01E01-E12 / S01E01-12 / E01-E12 / E01-12 / 1x01-1x12 / 第1-12集 等合集跨度写法
    r"(?:s(?P<s1>\d{1,2})[ ._-]*)?(?:e(?:p|pisode)?[ ._-]*)(?P<a1>\d{1,4})\s*[-~–—]\s*"
    r"(?:(?:s(?P<s2>\d{1,2})[ ._-]*)?(?:e(?:p|pisode)?[ ._-]*))?(?P<b1>\d{1,4})(?![\dpPiI])"
    r"|(?<![a-z0-9])(?P<sx1>\d{1,2})x(?P<ax>\d{1,4})\s*[-~–—]\s*(?:(?P<sx2>\d{1,2})x)?(?P<bx>\d{1,4})(?![\dpPiI])"
    r"|第\s*(?P<cn1>\d{1,4})\s*[-~–—至到]\s*(?P<cn2>\d{1,4})\s*[集话話]",
    re.I,
)


def _episode_info(text: str) -> dict[str, Any]:
    """从候选文本中提取季集信息。"""
    out: dict[str, Any] = {"pairs": set(), "episodes": set(), "seasons": set(), "pack": False, "ranges": set()}
    if not text:
        return out
    low = text.lower()
    for mark in markers(text):
        if mark.season is not None and mark.episode is not None:
            out["pairs"].add((mark.season, mark.episode))
        elif mark.season is not None:
            out["seasons"].add(mark.season)
        elif mark.episode is not None:
            out["episodes"].add(mark.episode)
    for m in _EPISODE_RANGE_RE.finditer(text):
        if m.group("a1") is not None:
            s1 = int(m.group("s1")) if m.group("s1") else None
            s2 = int(m.group("s2")) if m.group("s2") else s1
            start, end = int(m.group("a1")), int(m.group("b1"))
        elif m.group("ax") is not None:
            s1 = s2 = int(m.group("sx1"))
            if m.group("sx2") and int(m.group("sx2")) != s1:
                continue
            start, end = int(m.group("ax")), int(m.group("bx"))
        else:
            s1 = s2 = None
            start, end = int(m.group("cn1")), int(m.group("cn2"))
        if (s1 is not None and s1 > 99) or (s2 is not None and s2 > 99) or s2 != s1:
            continue
        if start < 1 or end > 999 or end <= start or end - start > 200:
            continue
        out["ranges"].add((s1, start, end))
        out["pack"] = True
    if re.search(r"(?i)complete|season[ ._-]?\d+[ ._-]?(?:complete|pack)|全集|[全共]\s*\d+\s*集|整季|全季|合集|season\s*pack|full[ ._-]?season|s\d{1,2}\s*$", low):
        out["pack"] = True
    return out


def _year_tokens(text: str) -> set[int]:
    return {int(m.group(1)) for m in re.finditer(r"(?<![0-9])((?:19|20)\d{2})(?![0-9pPiI])", text or "")}


_RELEASE_SUFFIX_RE = re.compile(
    r"^(?:19\d{2}|20\d{2}|\d{3,4}[pi]|4k|uhd|hdr(?:10)?|dovi|dv|sdr|bluray|blu ray|bdrip|brrip|bdremux|remux|"
    r"web|web dl|webdl|webrip|hdtv|dvd|dvdrip|dvdscr|x26[45]|h 26[45]|hevc|avc|av1|xvid|divx|"
    r"10bit|8bit|12bit|proper|repack|internal|extended|unrated|remastered|imax|complete|"
    r"aac|ac3|eac3|ddp|dd|dts|truehd|flac|lpcm|atmos|"
    r"s\d{1,2}|e\d{1,4}|ep\d{1,4}|episode|season|multi|dual)\b"
)


def title_similarity(a: str, b: str) -> float:
    na, nb = normalize_title(a), normalize_title(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    # 单字片名只匹配独立词及其后的年份、季集、画质，避免“她”误中“她的故事”。
    if len(na) == 1:
        return 0.95 if re.match(rf"^{re.escape(na)} (?:19\d\d|20\d\d|s\d|ep?\d|第|1080p|2160p|720p|4k)", nb) else 0.0
    ascii_pair = bool(re.fullmatch(r"[a-z0-9 ]+", na) and re.fullmatch(r"[a-z0-9 ]+", nb))
    fuzzy_cap = 1.0
    if len(na) >= 2 and len(nb) >= 2 and (na in nb or nb in na):
        shorter, longer = (na, nb) if len(na) <= len(nb) else (nb, na)
        # 英文/数字标题的包含关系必须落在完整单词边界上，避免 “Up” 误中 “Superman”。
        if not ascii_pair or f" {shorter} " in f" {longer} ":
            allow = True
            if ascii_pair and shorter.isalpha() and len(shorter) <= 3:
                if longer.startswith(shorter + " "):
                    rest = longer[len(shorter):].strip()
                else:
                    rest = longer.replace(shorter, " ", 1).strip()
                # 2-3 个字母的短片名只有后面紧跟年份/画质等发布信息时才算同一作品，
                # 避免 “Up” 误中 “Up in the Air”、“Her” 误中 “Her Story”。
                allow = bool(_RELEASE_SUFFIX_RE.match(rest))
            if allow:
                ratio = len(shorter) / max(len(longer), 1)
                if ascii_pair and shorter.isdigit() and ratio < 0.5:
                    # 《1917》《300》等数字片名：后面接年份/画质时视为同一作品。
                    return 0.95
                return 0.86 + 0.12 * ratio if ratio >= 0.4 else 0.80
            fuzzy_cap = 0.45
        elif ascii_pair:
            # 只在单词内部出现的包含（如 “Coco” 与 “Cocoon”）不能直接按包含关系给高分。
            fuzzy_cap = 0.45
    seq = SequenceMatcher(None, na, nb).ratio()
    ta = set(re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]", na))
    tb = set(re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]", nb))
    jac = len(ta & tb) / max(len(ta | tb), 1) if (ta and tb) else 0.0
    result = max(seq, jac * 1.05)  # 轻微提升分词重叠
    # 纯英文标题正常应至少共享一个单词；完全没有共同词时，字符级偶然相似不能算匹配
    if ascii_pair:
        words_a = set(re.findall(r"[a-z0-9]+", str(a or "").lower()))
        words_b = set(re.findall(r"[a-z0-9]+", str(b or "").lower()))
        if words_a and words_b and not (words_a & words_b) and seq < 0.8:
            result = min(result, seq * 0.6)
    return min(result, fuzzy_cap)


def _lang_rank(lang: str, languages: list[str]) -> tuple[int, bool]:
    """返回 (优先顺位, 是否按双语匹配)。-1 表示不接受。"""
    langs = [l for l in languages if l in ("zh-Hans", "zh-Hant", "zh-Bi", "en", "ja", "ko", "other")]
    if lang == "zh-Bi":
        for idx, l in enumerate(langs):
            if l in ("zh-Hans", "zh-Hant", "zh-Bi"):
                return idx, True
        return -1, False
    if lang in ("zh-Hans", "zh-Hant") and lang not in langs and "zh-Bi" in langs:
        return langs.index("zh-Bi"), False
    if lang in langs:
        return langs.index(lang), False
    return -1, False


def score_candidate(
    media: MediaInfo,
    cand: Candidate,
    languages: list[str],
    *,
    prefer_bilingual: bool = True,
) -> Candidate:
    """给候选打分（0-100），不满足硬条件时 score=-1 并写入 reject_reason。"""
    detail: dict[str, Any] = {}

    def reject(reason: str) -> Candidate:
        cand.score = -1.0
        cand.reject_reason = reason
        cand.score_detail = detail
        return cand

    # ---- 标题 ----
    texts = [cand.title, cand.release_name] + list(cand.release_names or [])
    cand_title = (cand.title or "").strip()
    if not cand_title:
        cand_title = re.sub(r"[._]+", " ", cand.release_name or "").strip()
    media_titles: list[str] = []
    for mt in [media.title, media.alt_title, *(getattr(media, "aliases", []) or [])]:
        mt = (mt or "").strip()
        if mt and mt not in media_titles:
            media_titles.append(mt)
    # 片名本身包含的数字（如《1917》《Blade Runner 2049》）不是发布年份，判断年份冲突时排除。
    title_years: set[int] = set()
    for mt in media_titles:
        title_years |= _year_tokens(mt)
    ts = max((title_similarity(mt, cand_title) for mt in media_titles), default=0.0)
    # 有些结果标题不完整，但发布名里包含片名/别名
    for t in texts[:4]:
        if not t:
            continue
        best = max((title_similarity(mt, t) for mt in media_titles), default=0.0)
        if best > ts:
            ts = best
        if ts >= 0.99:
            break
    if ts < 0.5:
        return reject(f"片名不匹配（相似度 {ts:.2f}）")
    score = 40.0 * ts
    detail["title"] = round(40.0 * ts, 1)
    detail["title_similarity"] = round(ts, 2)

    full_text = " ".join(t for t in texts if t)
    low_text = full_text.lower()

    # ---- 年份 ----
    year_score = 0.0
    if media.year:
        # 首播年份与单集播出年份可能相差数年，仍须检查季集。
        if media.is_tv and cand.year and int(cand.year) != media.year:
            year_score = 0.0
        elif cand.year:
            diff = abs(int(cand.year) - int(media.year))
            if diff == 0:
                year_score = 20.0
            elif diff == 1:
                year_score = 6.0
            elif diff <= 2:
                year_score = 0.0
            else:
                return reject(f"年份不符（{cand.year} ≠ {media.year}）")
        else:
            years = _year_tokens(full_text) - title_years
            if media.year in years:
                year_score = 16.0
            elif not media.is_tv and years and all(abs(y - media.year) > 1 for y in years):
                # 候选发布名里明确出现了其它年份（如《Dune》2021 遇到 Dune.1984），不能再自动下载
                listed = "/".join(str(y) for y in sorted(years))
                return reject(f"年份不符（{listed} ≠ {media.year}）")
        score += year_score
        detail["year"] = year_score

    # ---- 剧集 / 电影 ----
    episode_score = 0.0
    if media.is_tv:
        target_s = media.season if media.season is not None else 1
        target_e = media.episode
        if cand.is_tv is False:
            return reject("目标是剧集，候选是电影字幕")
        if media.season is not None and cand.season is not None and media.season != cand.season:
            return reject("季数不符")
        if target_e is not None and cand.episode is not None and target_e != cand.episode:
            return reject("集数不符")
        info = _episode_info(full_text)
        pairs, episodes, seasons = info["pairs"], info["episodes"], info["seasons"]
        if cand.season is not None:
            seasons.add(cand.season)
        if cand.episode is not None:
            episodes.add(cand.episode)
        # SubDL 只展示部分包内文件名，真正的集号在解包后核对。
        full_season = bool((cand.ref or {}).get("full_season"))
        range_hit = any((rs is None or rs == target_s) and a <= target_e <= b for rs, a, b in info["ranges"])
        if target_e is None or full_season:
            marked = seasons | {s for s, _ in pairs}
            if media.season is not None and marked and target_s not in marked:
                return reject("季数不符")
            if full_season or target_s in marked:
                episode_score = 8.0
        elif range_hit:
            # 如 S01E01-E12 这类合集跨度：目标集在范围内，按整季包处理
            episode_score = 8.0
            detail["pack"] = True
        elif pairs:
            if (target_s, target_e) not in pairs:
                return reject(f"季集不符（应为 S{target_s:02d}E{target_e:02d}）")
            episode_score = 30.0
            detail["exact_episode"] = len(pairs) == 1 and not info["pack"] and not (episodes - {target_e})
        elif seasons and target_s not in seasons:
            return reject("季数不符")
        elif episodes:
            if target_e not in episodes:
                return reject("集数不符")
            episode_score = 30.0
            detail["exact_episode"] = seasons == {target_s} and len(episodes) == 1 and not info["pack"]
        elif info["pack"] or target_s in seasons:
            episode_score = 8.0
            detail["pack"] = True
        else:
            return reject("未标明集数，无法确认对应剧集")
        if target_e is not None and (full_season or info["pack"] or len(pairs) > 1 or len(episodes) > 1):
            detail["pack"] = True
        score += episode_score
        detail["episode"] = episode_score
    else:
        if cand.is_tv is True:
            return reject("目标是电影，候选是剧集字幕")
        if cand.season is not None or cand.episode is not None:
            return reject("目标是电影，候选标明了季集")
        info = _episode_info(full_text)
        if info["pairs"] or info["episodes"] or info["seasons"]:
            return reject("目标是电影，候选是剧集字幕")

    # ---- 发布组 / 分辨率 / 片源 ----
    if media.group_name and len(media.group_name) >= 2:
        if media.group_name.lower() in low_text:
            score += 12.0
            detail["group"] = 12.0
    if media.resolution:
        if media.resolution.lower() in low_text or (media.resolution == "2160p" and ("4k" in low_text or "uhd" in low_text)):
            score += 5.0
            detail["resolution"] = 5.0
    if media.source:
        src_variants = {
            "bluray": ("bluray", "blu-ray", "bdrip", "brrip", "bdremux"),
            "remux": ("remux",),
            "webdl": ("web-dl", "webdl"),
            "web": ("webrip", "web-rip", "web"),
            "hdtv": ("hdtv",),
            "dvd": ("dvdrip", "dvd"),
            "cam": ("hdcam", "camrip"),
        }.get(media.source, (media.source,))
        if any(v in low_text for v in src_variants):
            score += 4.0
            detail["source"] = 4.0

    # ---- 语言 ----
    rank, is_bi = _lang_rank(cand.language, languages)
    if rank < 0:
        return reject(f"语言不在偏好列表（{cand.language_label or cand.language}）")
    lang_score = 26.0 if rank == 0 else (15.0 if rank == 1 else 6.0)
    if is_bi and prefer_bilingual:
        lang_score += 6.0
    score += lang_score
    detail["language"] = lang_score
    detail["language_rank"] = rank

    # ---- 热度（最多 5 分） ----
    pop = 0.0
    if cand.downloads:
        pop = min(5.0, (cand.downloads ** 0.5) * 0.35)
    score += pop
    if pop:
        detail["popularity"] = round(pop, 1)

    cand.score = round(max(0.0, min(100.0, score / RAW_FULL * 100.0)), 1)
    detail["raw"] = round(score, 1)
    cand.score_detail = detail
    cand.reject_reason = ""
    return cand


def rank_candidates(
    media: MediaInfo,
    candidates: list[Candidate],
    languages: list[str],
    *,
    prefer_bilingual: bool = True,
) -> tuple[list[Candidate], list[Candidate]]:
    """返回 (有效候选按分数降序, 被拒绝候选)。"""
    accepted: list[Candidate] = []
    rejected: list[Candidate] = []
    for cand in candidates:
        try:
            scored = score_candidate(media, cand, languages, prefer_bilingual=prefer_bilingual)
        except Exception as exc:  # 单个候选异常不影响整体
            cand.score = -1.0
            cand.reject_reason = f"评分异常：{exc}"
            rejected.append(cand)
            continue
        if scored.score >= 0:
            accepted.append(scored)
        else:
            rejected.append(scored)
    accepted.sort(key=lambda c: (c.score, c.downloads or 0), reverse=True)
    return accepted, rejected


def strong_match(media: MediaInfo, cand: Candidate, threshold: int) -> bool:
    """首选语言且片名与年份或季集可靠时才提前尝试。"""
    detail = cand.score_detail
    if cand.score < max(75, threshold) or detail.get("language_rank") != 0:
        return False
    if detail.get("title_similarity", 0) < 0.9:
        return False
    if media.is_tv:
        return bool(detail.get("exact_episode") and not detail.get("pack"))
    return detail.get("year", 0) >= 16


def media_from_query(
    title: str,
    year: int | None = None,
    is_tv: bool = False,
    season: int | None = None,
    episode: int | None = None,
    alt_title: str = "",
) -> MediaInfo:
    return MediaInfo(
        title=title.strip(),
        alt_title=(alt_title or "").strip(),
        year=year,
        is_tv=bool(is_tv),
        season=season if is_tv else None,
        episode=episode if is_tv else None,
    )
