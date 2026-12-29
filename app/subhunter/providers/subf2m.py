"""Subf2m 字幕库（免登录，网页解析）。"""
from __future__ import annotations

import html
import re
import urllib.parse
from typing import Any

from ..httpclient import NetworkError
from ..matcher import Candidate, title_similarity
from ..parser import MediaInfo
from ..util import clean_text, normalize_lang
from .base import DownloadResult, Provider, ProviderContext, ProviderError, has_usable_candidate

_ORDINALS = {
    1: "first", 2: "second", 3: "third", 4: "fourth", 5: "fifth", 6: "sixth", 7: "seventh",
    8: "eighth", 9: "ninth", 10: "tenth", 11: "eleventh", 12: "twelfth", 13: "thirteenth",
    14: "fourteenth", 15: "fifteenth", 16: "sixteenth", 17: "seventeenth", 18: "eighteenth",
    19: "nineteenth", 20: "twentieth",
}

_SLUG_LANG_MAP = {
    "chinese-bg-code": "zh-Hans",
    "chinese": "zh-Hans",
    "big_5_code": "zh-Hant",
    "chinese-big5": "zh-Hant",
    "english": "en",
    "english-chinese": "zh-Bi",
    "japanese": "ja",
    "korean": "ko",
}


_LABEL_LANG_MAP = {
    "chinese bg code": "zh-Hans",
    "chinese (simplified)": "zh-Hans",
    "chinese simplified": "zh-Hans",
    "big5 code": "zh-Hant",
    "chinese (traditional) bg code": "zh-Hant",
    "chinese traditional": "zh-Hant",
    "english": "en",
    "japanese": "ja",
    "korean": "ko",
}


class Subf2mProvider(Provider):
    id = "subf2m"
    name = "Subf2m"
    rate_limit = 1.0

    # ------------------------------------------------------------------
    def _search_entries(self, query: str) -> list[dict[str, Any]]:
        path = "/subtitles/searchbytitle?query=" + urllib.parse.quote(query)
        resp = self.get(path)
        if resp.status == 404:
            return []
        self.ensure_ok(resp, "Subf2m 搜索")
        text = resp.text
        if "Just a moment" in text or "cf-chl" in text:
            raise ProviderError("Subf2m 触发了 Cloudflare 防护，请稍后再试或配置代理", kind="blocked", retryable=True)
        entries: list[dict[str, Any]] = []
        # 结果列表：<div class="title"> <a href="/subtitles/slug">Title (Year) </a> </div>
        for m in re.finditer(r'<div class="title">\s*<a href="(/subtitles/[^"]+)"[^>]*>(.*?)</a>', text, re.S):
            href = html.unescape(m.group(1))
            label = clean_text(re.sub(r"<[^>]+>", " ", m.group(2)))
            if not label:
                continue
            year = None
            ym = re.search(r"\((\d{4})\)\s*$", label)
            if ym:
                year = int(ym.group(1))
                label = label[: ym.start()].strip()
            slug = href[len("/subtitles/"):].strip("/")
            entries.append({"slug": slug, "path": href, "title": label, "year": year})
        return entries

    def search(self, media: MediaInfo, ctx: ProviderContext) -> list[Candidate]:
        queries: list[str] = []
        base_titles = media.search_titles(prefer="latin")[:4]
        if not base_titles:
            return []
        if media.is_tv:
            season = media.season if media.season is not None else 1
            ordinal = _ORDINALS.get(season, f"Season {season}")
            for t in base_titles[:4]:
                queries.append(f"{t} {ordinal} season")
            if season > 20:
                queries.append(f"{base_titles[0]} Season {season}")
        else:
            for t in base_titles[:4]:
                queries.append(t)

        for query in queries:
            try:
                entries = self._search_entries(query)
            except ProviderError:
                raise
            except NetworkError as exc:
                raise ProviderError(str(exc), kind="network", retryable=True) from exc
            if not entries:
                continue
            best = self._pick_entry(entries, media)
            if not best:
                continue
            target_slug, target_entry = best
            # 抓取影片/季页面
            try:
                page = self.ensure_ok(self.get(target_entry["path"]), "Subf2m 获取字幕列表")
            except NetworkError as exc:
                raise ProviderError(str(exc), kind="network", retryable=True) from exc
            found = self._parse_items(page.text, target_entry, media, ctx)
            if found and has_usable_candidate(media, found, ctx.languages):
                return found
        return []

    def _pick_entry(self, entries: list[dict[str, Any]], media: MediaInfo) -> tuple[str, dict[str, Any]] | None:
        titles = media.search_titles(prefer="latin") or media.search_titles()
        scored: list[tuple[float, dict[str, Any]]] = []
        season = media.season if media.season is not None else 1
        ordinal = _ORDINALS.get(season, f"season {season}")
        for entry in entries:
            et = entry["title"]
            # 去掉 “ - First Season” / “ Season 1” 等后缀再比较片名
            core = re.sub(r"(?i)\s*[-–:]\s*(?:the\s+)?(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|eleventh|twelfth|\d+(?:st|nd|rd|th)?|twentieth)\s+season\b.*$", "", et).strip()
            core = re.sub(r"(?i)\s*[-–:]\s*season\s*\d+.*$", "", core).strip()
            sim = max((title_similarity(t, core) for t in titles), default=0.0)
            if sim < 0.62:
                continue
            score = sim * 100
            if entry.get("year"):
                if media.year:
                    diff = abs(entry["year"] - media.year)
                    if diff == 0:
                        score += 15
                    elif diff > 2 and media.is_tv:
                        score -= 20
            if media.is_tv:
                et_low = et.lower()
                if re.search(rf"\b(?:{ordinal})\s+season\b|\bseason\s*{season}\b|\bs{season:02d}\b", et_low):
                    score += 60
                else:
                    # 季数不匹配的条目直接跳过
                    if re.search(r"\bseason\b", et_low):
                        continue
                    if re.search(r"episode\s*\d+", et_low):
                        # 单集条目：保留但低优先（其字幕列表只包含该集）
                        score -= 15
                    if re.search(r"(?i)movie|best moments|minisodes|no half measures|parody", et_low):
                        continue
            scored.append((score, entry))
        if not scored:
            return None
        scored.sort(key=lambda x: x[0], reverse=True)
        best = scored[0][1]
        return best["slug"], best

    def _parse_items(self, html_text: str, entry: dict[str, Any], media: MediaInfo, ctx: ProviderContext) -> list[Candidate]:
        # 按 <li class='item 分割每个字幕项
        positions = [m.start() for m in re.finditer(r"<li class='item", html_text)]
        cands: list[Candidate] = []
        wanted = set(ctx.languages)
        for idx, pos in enumerate(positions):
            end = positions[idx + 1] if idx + 1 < len(positions) else len(html_text)
            block = html_text[pos:end]
            m_link = re.search(r"href='(/subtitles/[^']+?/(\d+))'", block) or re.search(r'href="(/subtitles/[^\"]+?/(\d+))"', block)
            if not m_link:
                continue
            download_path, sub_id = m_link.group(1), m_link.group(2)
            m_lang = re.search(r"<span class='language[^']*'>\s*([^<]+?)\s*</span>", block)
            lang_label = clean_text(m_lang.group(1)) if m_lang else ""
            # 语言优先用链接里的语言 slug 判断；未知语种归为 other，避免误判成中文/英文
            lang_slug = download_path.strip("/").split("/")[-2] if download_path.count("/") >= 4 else ""
            slug_low = lang_slug.lower()
            if slug_low in _SLUG_LANG_MAP:
                language = _SLUG_LANG_MAP[slug_low]
            elif lang_slug:
                language = _LABEL_LANG_MAP.get(lang_label.strip().lower(), "other")
            else:
                language = normalize_lang(lang_label)
            if wanted and language not in wanted:
                # 双语结果：若未偏好双语但接受简/繁中，也保留（评分阶段处理）
                if not (language == "zh-Bi" and ("zh-Hans" in wanted or "zh-Hant" in wanted)):
                    continue
            releases = []
            m_rel = re.search(r"<ul class='scrolllist'>(.*?)</ul>", block, re.S)
            if m_rel:
                for rm in re.finditer(r"<li>(.*?)</li>", m_rel.group(1), re.S):
                    rel = clean_text(re.sub(r"<[^>]+>", " ", rm.group(1)))
                    if rel:
                        releases.append(rel)
            if not releases:
                releases = [entry["title"]]
            uploader = ""
            m_up = re.search(r'<a href="/u/\d+">\s*([^<]+?)\s*</a>', block)
            if m_up:
                uploader = clean_text(m_up.group(1))
            note = ""
            m_note = re.search(r"</b>\s*<p>(.*?)</p>", block, re.S)
            if m_note:
                note = clean_text(re.sub(r"<[^>]+>", " ", m_note.group(1)))
            cands.append(Candidate(
                provider=self.id,
                uid=f"subf2m:{sub_id}",
                title=entry["title"],
                release_name=releases[0] if releases else "",
                release_names=releases[:12],
                language=language,
                language_label=lang_label or language,
                fmt="srt",
                page_url=self.client().url(download_path),
                uploader=uploader,
                note=note[:200],
                ref={"download_path": download_path, "sub_id": sub_id, "lang_slug": lang_slug},
            ))
        return cands

    # ------------------------------------------------------------------
    def download(self, cand: Candidate) -> DownloadResult:
        path = (cand.ref or {}).get("download_path")
        if not path:
            raise ProviderError("缺少下载地址", kind="download")
        try:
            resp = self.ensure_ok(self.get(path.rstrip("/") + "/download"), "Subf2m 下载")
        except NetworkError as exc:
            raise ProviderError(str(exc), kind="network", retryable=True) from exc
        if not resp.data:
            raise ProviderError("Subf2m 返回空文件", kind="download")
        if resp.data[:512].lstrip().lower().startswith((b"<html", b"<!doctype")):
            raise ProviderError("未收到字幕文件，请稍后重试", kind="blocked")
        cd = resp.header("content-disposition")
        filename = ""
        if cd:
            fm = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', cd)
            if fm:
                filename = urllib.parse.unquote(fm.group(1))
        if not filename:
            filename = f"subf2m_{cand.ref.get('sub_id', 'sub')}.zip"
        return DownloadResult(filename=filename, data=resp.data, language=cand.language)

    def test(self) -> dict[str, Any]:
        try:
            entries = self._search_entries("Inception")
            if not entries:
                return {"ok": False, "message": "连接正常，未找到测试字幕"}
            return {"ok": True, "message": f"连接正常，找到 {len(entries)} 部影片"}
        except ProviderError as exc:
            return {"ok": False, "message": exc.message}
        except Exception as exc:
            return {"ok": False, "message": f"测试失败：{exc}"}
