"""字幕候选建模与匹配评分。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, asdict
from difflib import SequenceMatcher
from typing import Any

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


def _episode_info(text: str) -> dict[str, Any]:
    """从候选文本中提取季集信息。"""
    out: dict[str, Any] = {"pairs": set(), "episodes": set(), "seasons": set(), "pack": False}
    if not text:
        return out
    low = text.lower()
    for m in re.finditer(r"(?i)s(\d{1,2})[ ._-]?e(\d{1,3})", low):
        out["pairs"].add((int(m.group(1)), int(m.group(2))))
    for m in re.finditer(r"(?i)(?:^|[^a-z0-9])(\d{1,2})x(\d{1,3})(?:[^a-z0-9]|$)", low):
        out["pairs"].add((int(m.group(1)), int(m.group(2))))
    for m in re.finditer(r"(?i)s(\d{1,2})(?![ ._-]?e\d)", low):
        out["seasons"].add(int(m.group(1)))
    for m in re.finditer(r"(?i)season[ ._-]?(\d{1,2})", low):
        out["seasons"].add(int(m.group(1)))
    for m in re.finditer(r"第\s*(\d{1,2})\s*季", text):
        out["seasons"].add(int(m.group(1)))
    for m in re.finditer(r"第\s*(\d{1,3})\s*[集话話期]", text):
        out["episodes"].add(int(m.group(1)))
    for m in re.finditer(r"(?i)(?:^|[^a-z0-9])ep[ ._-]?(\d{1,3})(?:[^a-z0-9]|$)", low):
        out["episodes"].add(int(m.group(1)))
    if re.search(r"(?i)complete|season[ ._-]?\d+[ ._-]?(?:complete|pack)|全集|全\d+集|整季|全季|合集|season\s*pack|full[ ._-]?season|s\d{1,2}\s*$", low):
        out["pack"] = True
    return out


def _year_tokens(text: str) -> set[int]:
    return {int(m.group(1)) for m in re.finditer(r"(?<![0-9])((?:19|20)\d{2})(?![0-9pPiI])", text or "")}


def title_similarity(a: str, b: str) -> float:
    na, nb = normalize_title(a), normalize_title(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    if len(na) >= 2 and len(nb) >= 2 and (na in nb or nb in na):
        shorter, longer = (na, nb) if len(na) <= len(nb) else (nb, na)
        ratio = len(shorter) / max(len(longer), 1)
        return 0.86 + 0.12 * ratio if ratio >= 0.4 else 0.80
    seq = SequenceMatcher(None, na, nb).ratio()
    ta = set(re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]", na))
    tb = set(re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]", nb))
    jac = len(ta & tb) / max(len(ta | tb), 1) if (ta and tb) else 0.0
    result = max(seq, jac * 1.05)  # 轻微提升分词重叠
    # 纯英文标题正常应至少共享一个单词；完全没有共同词时，字符级偶然相似不能算匹配
    if re.fullmatch(r"[a-z0-9 ]+", na) and re.fullmatch(r"[a-z0-9 ]+", nb):
        words_a = set(re.findall(r"[a-z0-9]+", str(a or "").lower()))
        words_b = set(re.findall(r"[a-z0-9]+", str(b or "").lower()))
        if words_a and words_b and not (words_a & words_b) and seq < 0.8:
            result = min(result, seq * 0.6)
    return result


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
        if cand.year:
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
            years = _year_tokens(full_text)
            if media.year in years:
                year_score = 16.0
            elif years and all(abs(y - media.year) > 1 for y in years):
                year_score = -6.0
        score += year_score
        detail["year"] = year_score

    # ---- 剧集 / 电影 ----
    episode_score = 0.0
    if media.is_tv:
        target_s = media.season if media.season is not None else 1
        target_e = media.episode
        if target_e is None:
            # 手动搜索可以只填季数，不能把空集数当成数字格式化。
            if media.season is not None and cand.season is not None and media.season != cand.season:
                return reject("季数不符")
            if cand.is_tv is False:
                return reject("目标是剧集，候选是电影字幕")
            if cand.season is not None and media.season == cand.season:
                episode_score = 8.0
        elif cand.season is not None and cand.episode is not None:
            if int(cand.season) != int(target_s) or int(cand.episode) != int(target_e):
                return reject(f"季集不符（S{cand.season:02d}E{cand.episode:02d} ≠ S{target_s:02d}E{target_e:02d}）")
            episode_score = 30.0
        else:
            info = _episode_info(full_text)
            pairs = info["pairs"]
            episodes = info["episodes"]
            seasons = info["seasons"]
            matched_pair = any(s == target_s and e == target_e for s, e in pairs)
            matched_ep_only = (not pairs) and (target_e in episodes)
            if matched_pair or matched_ep_only:
                if pairs and seasons and target_s not in seasons and not matched_pair:
                    return reject("季数不符")
                episode_score = 30.0
            elif pairs or episodes:
                # 明确标出了其他集数 -> 拒绝
                return reject(f"季集不符（应为 S{target_s:02d}E{target_e:02d}）")
            elif info["pack"] or target_s in seasons:
                if seasons and target_s not in seasons:
                    return reject("季数不符")
                episode_score = 8.0  # 整季包，需解包后再挑对应集
                detail["pack"] = True
            else:
                return reject("未标明集数，无法确认对应剧集")
        score += episode_score
        detail["episode"] = episode_score
    else:
        if cand.is_tv is True:
            return reject("目标是电影，候选是剧集字幕")
        if cand.season is not None or cand.episode is not None:
            return reject("目标是电影，候选标明了季集")
        info = _episode_info(full_text)
        if info["pairs"]:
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
    # 双语字幕本身对中文用户更友好：当作简中首选顺位时，如果首选是简中给足分数
    if cand.language == "zh-Bi" and languages and languages[0] in ("zh-Hans", "zh-Hant", "zh-Bi"):
        lang_score = max(lang_score, 26.0 + (6.0 if prefer_bilingual else 0.0))
    score += lang_score
    detail["language"] = lang_score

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
