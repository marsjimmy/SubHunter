"""SubtitleCat 字幕库（免登录，网页解析，提供 SRT 直链）。"""
from __future__ import annotations

import html
import re
import time
import urllib.parse
from typing import Any

from ..episodes import markers
from ..httpclient import NetworkError
from ..matcher import Candidate, title_similarity
from ..parser import MediaInfo
from ..util import clean_text, normalize_lang
from .base import DownloadResult, Provider, ProviderContext, ProviderError, has_usable_candidate, language_wanted

_SUFFIX_LANG = {
    "en": "en", "eng": "en", "zh-cn": "zh-Hans", "zh": "zh-Hans", "chs": "zh-Hans", "zh-hans": "zh-Hans",
    "zh-tw": "zh-Hant", "zh-hk": "zh-Hant", "cht": "zh-Hant", "zh-hant": "zh-Hant",
    "ja": "ja", "jp": "ja", "ko": "ko", "kor": "ko",
}


class SubtitleCatProvider(Provider):
    id = "subtitlecat"
    name = "SubtitleCat"
    rate_limit = 1.2

    def search(self, media: MediaInfo, ctx: ProviderContext) -> list[Candidate]:
        titles = media.search_titles(prefer="latin")[:4]
        if not titles:
            return []
        # 主标题无结果（或返回的候选都被过滤）时，自动用备选标题/别名重试
        for query in titles:
            found = self._search_title(query, media, ctx, titles)
            if found and has_usable_candidate(media, found, ctx.languages):
                return found
        return []

    def _search_title(
        self, query: str, media: MediaInfo, ctx: ProviderContext, titles: list[str]
    ) -> list[Candidate]:
        try:
            resp = self.ensure_ok(self.get("/index.php", params={"search": query}), "SubtitleCat 搜索")
        except NetworkError as exc:
            raise ProviderError(str(exc), kind="network", retryable=True) from exc
        if not resp.text.strip():
            return []
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for m in re.finditer(r'<a[^>]+href="(subs/(\d+)/([^"]+)\.html)"[^>]*>(.*?)</a>', resp.text, re.S):
            href = html.unescape(m.group(1))
            if href in seen:
                continue
            seen.add(href)
            label = clean_text(re.sub(r"<[^>]+>", " ", m.group(4)))
            if not label:
                continue
            items.append({"href": "/" + href, "id": m.group(2), "stem": urllib.parse.unquote(m.group(3)), "label": label})

        # 本地粗筛：片名相似 + 剧集集数匹配
        wanted = set(ctx.languages)
        scored: list[tuple[float, dict[str, Any]]] = []
        target_s = media.season if media.season is not None else 1
        target_e = media.episode
        for it in items:
            label = it["label"]
            sim = max((title_similarity(t, label) for t in titles), default=0.0)
            if sim < 0.5:
                continue
            score = sim * 100
            if media.year and str(media.year) in label:
                score += 10
            if media.is_tv and target_e is not None:
                marked = list(markers(label))
                if any(m.episode is not None for m in marked):
                    if not any(m.episode == target_e and m.season in (None, target_s) for m in marked):
                        continue
                    score += 40
                elif any(m.season == target_s for m in marked):
                    score += 5
                else:
                    continue
            scored.append((score, it))
        scored.sort(key=lambda x: x[0], reverse=True)

        candidates: list[Candidate] = []
        fetched = 0
        for _score, it in scored:
            # 前 6 个详情页没有符合语言/格式的字幕时继续往后找，避免漏掉排位靠后的可用字幕
            if fetched >= 12 or (fetched >= 6 and candidates):
                break
            fetched += 1
            try:
                detail = self.get(it["href"])
            except NetworkError:
                continue
            if detail.status >= 400 or not detail.text:
                continue
            text = detail.text
            page_url = self.client().url(it["href"])
            for lm in re.finditer(r'<a[^>]+href="(/subs/\d+/[^"]+\.srt)"[^>]*>', text):
                srt_path = html.unescape(lm.group(1))
                fname = urllib.parse.unquote(srt_path.rsplit("/", 1)[-1])
                stem_no_ext = fname[:-4] if fname.lower().endswith(".srt") else fname
                suffix = ""
                if "-" in stem_no_ext:
                    suffix = stem_no_ext.rsplit("-", 1)[-1].lower()
                language = _SUFFIX_LANG.get(suffix) or (normalize_lang(suffix) if suffix else "en")
                if language == "other" and not suffix:
                    language = "en"
                if not language_wanted(language, wanted):
                    continue
                candidates.append(Candidate(
                    provider=self.id,
                    uid=f"subtitlecat:{it['id']}:{fname}",
                    title=it["label"],
                    release_name=it["label"],
                    release_names=[it["label"]],
                    language=language,
                    language_label={"zh-Hans": "简体中文", "zh-Hant": "繁体中文", "zh-Bi": "双语字幕", "en": "英文", "ja": "日文", "ko": "韩文"}.get(language, suffix or language),
                    fmt="srt",
                    page_url=page_url,
                    note="SubtitleCat 直链 SRT",
                    ref={"srt_path": srt_path, "page": it["href"]},
                ))
            # 原文直链（SubtitleCat 的原文多为英文，页面里会引用 <name>-orig.srt）
            if "en" in wanted and "-orig.srt" in text:
                orig_path = f"/subs/{it['id']}/{urllib.parse.quote(it['stem'])}-orig.srt"
                if not any(c.ref.get("srt_path") == orig_path for c in candidates[-4:]):
                    candidates.append(Candidate(
                        provider=self.id,
                        uid=f"subtitlecat:{it['id']}:orig",
                        title=it["label"],
                        release_name=it["label"],
                        release_names=[it["label"]],
                        language="en",
                        language_label="英文（原文）",
                        fmt="srt",
                        page_url=page_url,
                        note="SubtitleCat 原文直链",
                        ref={"srt_path": orig_path, "page": it["href"]},
                    ))
            time.sleep(0.15)
            if len(candidates) >= 24:
                break
        return candidates

    def download(self, cand: Candidate) -> DownloadResult:
        srt_path = (cand.ref or {}).get("srt_path")
        if not srt_path:
            raise ProviderError("缺少字幕直链", kind="download")
        try:
            resp = self.ensure_ok(self.get(srt_path, headers={"Referer": self.client().url((cand.ref or {}).get("page", "/"))}), "SubtitleCat 下载")
        except NetworkError as exc:
            raise ProviderError(str(exc), kind="network", retryable=True) from exc
        if not resp.data:
            raise ProviderError("SubtitleCat 返回空文件", kind="download")
        if resp.data[:512].lstrip().lower().startswith((b"<html", b"<!doctype")):
            raise ProviderError("SubtitleCat 返回了网页而不是字幕", kind="blocked")
        fname = urllib.parse.unquote(srt_path.rsplit("/", 1)[-1]) or "subtitlecat.srt"
        return DownloadResult(filename=fname, data=resp.data, language=cand.language)

    def test(self) -> dict[str, Any]:
        try:
            resp = self.ensure_ok(self.get("/index.php", params={"search": "Inception"}), "SubtitleCat 搜索")
            found = len(re.findall(r'href="subs/\d+/', resp.text))
            if found:
                return {"ok": True, "message": f"连接正常，找到 {found} 条结果"}
            return {"ok": False, "message": "连接正常，未找到测试字幕"}
        except ProviderError as exc:
            return {"ok": False, "message": exc.message}
        except Exception as exc:
            return {"ok": False, "message": f"测试失败：{exc}"}
