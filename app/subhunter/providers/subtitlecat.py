"""SubtitleCat 字幕库（免登录，网页解析，提供 SRT 直链）。"""
from __future__ import annotations

import html
import re
import time
import urllib.parse
from typing import Any

from ..httpclient import NetworkError
from ..matcher import Candidate, score_candidate
from ..parser import MediaInfo
from ..util import clean_text, lang_label, normalize_lang
from .base import DownloadResult, Provider, ProviderContext, ProviderError, SearchResults, language_wanted

_SUFFIX_LANG = {
    "en": "en", "eng": "en", "zh-cn": "zh-Hans", "zh": "zh-Hans", "chs": "zh-Hans", "zh-hans": "zh-Hans",
    "zh-tw": "zh-Hant", "zh-hk": "zh-Hant", "cht": "zh-Hant", "zh-hant": "zh-Hant",
    "ja": "ja", "jp": "ja", "ko": "ko", "kor": "ko",
}
_SUFFIX_RE = re.compile(r"-(zh-[a-z]+|[a-z0-9]+)$", re.I)


class SubtitleCatProvider(Provider):
    id = "subtitlecat"
    name = "SubtitleCat"
    rate_limit = 1.2

    def search(self, media: MediaInfo, ctx: ProviderContext) -> list[Candidate]:
        titles = media.search_titles(prefer="latin")[:4]
        if not titles:
            return []
        # 主标题无结果（或返回的候选都被过滤）时，自动用备选标题/别名重试
        results = SearchResults(media, ctx)
        for query in titles:
            found = self._search_title(query, media, ctx, results)
            if found:
                return found
        return results.fallback

    def _search_title(self, query: str, media: MediaInfo, ctx: ProviderContext,
                      results: SearchResults) -> list[Candidate]:
        try:
            resp = self.ensure_ok(self.get("/index.php", params={"search": query}), "SubtitleCat 搜索")
        except NetworkError as exc:
            raise ProviderError(str(exc), kind="network", retryable=True) from exc
        if not resp.text.strip():
            return []
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for m in re.finditer(
            r'<a[^>]+href="(subs/(\d+)/([^"]+)\.html)"[^>]*>(.*?)</a>'
            r'(?:\s*\(translated from ([^<\r\n]+)\))?', resp.text, re.S | re.I,
        ):
            href = html.unescape(m.group(1))
            if href in seen:
                continue
            seen.add(href)
            label = clean_text(re.sub(r"<[^>]+>", " ", m.group(4)))
            if not label:
                continue
            items.append({"href": "/" + href, "id": m.group(2), "stem": urllib.parse.unquote(m.group(3)),
                          "label": label, "original": normalize_lang(m.group(5))})

        # 详情页的请求次数有限，先用正式评分规则排除错年、错季等。此时尚不知道可下载语言。
        wanted = set(ctx.languages)
        scored: list[tuple[float, dict[str, Any]]] = []
        for it in items:
            probe = Candidate(self.id, it["id"], title=it["label"])
            score = score_candidate(media, probe, ["other"]).score
            if score >= 0:
                scored.append((score, it))
        scored.sort(key=lambda x: x[0], reverse=True)

        candidates: list[Candidate] = []
        last_error: ProviderError | None = None
        matched = False
        for fetched, (_score, it) in enumerate(scored[:12]):
            # 前 6 个详情页没有符合语言和分数的字幕时继续往后找。
            if fetched >= 6 and matched:
                break
            try:
                detail = self.ensure_ok(self.get(it["href"]), "SubtitleCat 详情")
            except ProviderError as exc:
                if exc.kind in ("blocked", "auth"):
                    if matched:
                        break
                    raise
                if exc.kind == "network":
                    last_error = exc
                continue
            if not detail.text:
                continue
            text = detail.text
            page_url = self.client().url(it["href"])
            start = len(candidates)
            for lm in re.finditer(r'<a[^>]+href="(/subs/\d+/[^"]+\.srt)"[^>]*>', text):
                srt_path = html.unescape(lm.group(1))
                fname = urllib.parse.unquote(srt_path.rsplit("/", 1)[-1])
                stem_no_ext = fname[:-4] if fname.lower().endswith(".srt") else fname
                # 本站 tw 是 Twi（契维语），只有完整的 zh-TW 才是繁体中文。
                match = _SUFFIX_RE.search(stem_no_ext)
                suffix = match[1].lower() if match else ""
                if suffix == "orig":
                    continue  # 与翻译按钮中的原文链接统一处理
                language = it["original"] if stem_no_ext == it["stem"] else _SUFFIX_LANG.get(suffix, "other")
                if not language_wanted(language, wanted):
                    continue
                candidates.append(Candidate(
                    provider=self.id,
                    uid=f"subtitlecat:{it['id']}:{fname}",
                    title=it["label"],
                    release_name=it["label"],
                    release_names=[it["label"]],
                    language=language,
                    language_label=lang_label(language),
                    fmt="srt",
                    page_url=page_url,
                    note="SubtitleCat 直链 SRT",
                    ref={"srt_path": srt_path, "page": it["href"]},
                ))
            # 翻译按钮会引用原文文件。只有搜索结果明确标出原文语言时才采用。
            original = it["original"]
            if original != "other" and language_wanted(original, wanted) and "-orig.srt" in text:
                orig_path = f"/subs/{it['id']}/{urllib.parse.quote(it['stem'])}-orig.srt"
                if not any(c.ref.get("srt_path") == orig_path for c in candidates):
                    candidates.append(Candidate(
                        provider=self.id,
                        uid=f"subtitlecat:{it['id']}:{it['stem']}-orig.srt",
                        title=it["label"],
                        release_name=it["label"],
                        release_names=[it["label"]],
                        language=original,
                        language_label=f"{lang_label(original)}（原文）",
                        fmt="srt",
                        page_url=page_url,
                        note="SubtitleCat 原文直链",
                        ref={"srt_path": orig_path, "page": it["href"]},
                    ))
            matched = matched or results.has_match(candidates[start:])
            time.sleep(0.15)
            if len(candidates) >= 24:
                break
        if not matched and last_error:
            raise last_error
        return candidates if matched else []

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
