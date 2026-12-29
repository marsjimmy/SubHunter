"""字幕库（Zimuku）实验性 Provider：HTML 解析，支持自定义域名与浏览器 Cookie。"""
from __future__ import annotations

import html as html_lib
import re
import urllib.parse
from typing import Any

from ..httpclient import NetworkError
from ..matcher import Candidate, title_similarity
from ..parser import MediaInfo
from .base import DownloadResult, Provider, ProviderContext, ProviderError, has_usable_candidate

_BLOCK_HINTS = ("网站访问认证", "访问认证", "yunsuo", "安全验证", "人机验证", "请开启javascript", "cloudflare", "captcha")


class ZimukuProvider(Provider):
    id = "zimuku"
    name = "字幕库（实验性）"
    rate_limit = 1.5

    def _domain(self) -> str:
        d = str(self.cfg("base_url") or self.cfg("domain") or "https://zimuku.org").strip().rstrip("/")
        if not d.startswith(("http://", "https://")):
            d = "https://" + d
        return d

    def _headers(self) -> dict[str, str]:
        h = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
        }
        cookie = str(self.cfg("cookie") or "").strip()
        if cookie:
            h["Cookie"] = cookie
        return h

    def _check_block(self, text: str, status: int) -> None:
        low = (text or "")[:6000].lower()
        if any(k in low for k in _BLOCK_HINTS) and ("subtitle" not in low[:500] or "访问认证" in low):
            raise ProviderError(
                "站点需要验证，请更新 Cookie 或更换域名",
                kind="blocked",
            )
        if status in (403, 429, 503):
            raise ProviderError(f"字幕库拒绝访问（HTTP {status}），站点可能有 WAF 防护，请稍后重试或填写 Cookie", kind="blocked", retryable=status != 403)

    def _get_html(self, path_or_url: str) -> tuple[str, str]:
        url = path_or_url if path_or_url.startswith("http") else self._domain() + path_or_url
        try:
            resp = self.client().request("GET", url, headers=self._headers())
        except NetworkError as exc:
            raise ProviderError(f"字幕库请求失败：{exc}", kind="network", retryable=True) from exc
        text = resp.text or ""
        self._check_block(text, resp.status)
        if resp.status >= 400:
            raise ProviderError(f"字幕库返回 HTTP {resp.status}", kind="error")
        return text, url

    def _build_candidates(
        self,
        entries: list[tuple[str, str]],
        titles: list[str],
        media: MediaInfo,
        ctx: ProviderContext,
    ) -> list[Candidate]:
        wanted = set(ctx.languages)
        out: list[Candidate] = []
        base_titles = [t.lower().replace(" ", "") for t in titles]
        checked = 0
        for href, label in entries:
            checked += 1
            if checked > 8:
                break
            if label:
                sim = max((title_similarity(t, label) for t in titles), default=0.0)
                if sim < 0.35 and not any(bt in label.lower().replace(" ", "") for bt in base_titles):
                    continue
            try:
                detail_text, detail_url = self._get_html(href)
            except ProviderError as exc:
                if exc.kind == "blocked" and not out:
                    raise
                continue
            page_title = label or titles[0]
            m_title = re.search(r"<title>(.*?)</title>", detail_text, re.S | re.I)
            if m_title:
                page_title = re.sub(r"\s*[-_|].*字幕.*$", "", html_lib.unescape(m_title.group(1))).strip() or page_title
            for item in self._parse_detail(detail_text, detail_url):
                language = item["language"]
                if wanted and language not in wanted and not (
                    language == "zh-Bi" and ("zh-Hans" in wanted or "zh-Hant" in wanted)
                ):
                    continue
                out.append(Candidate(
                    provider=self.id,
                    uid=f"zimuku:{item['href']}",
                    title=page_title,
                    release_name=item["name"] or page_title,
                    release_names=[x for x in (item["name"], page_title) if x],
                    language=language,
                    language_label=item["lang_label"],
                    fmt=item["fmt"],
                    page_url=detail_url,
                    downloads=item["downloads"],
                    note=item["note"],
                    ref={"href": item["href"]},
                ))
        return out

    def search(self, media: MediaInfo, ctx: ProviderContext) -> list[Candidate]:
        titles = media.search_titles(prefer="cjk")[:4]
        if not titles:
            return []
        for title in titles:
            queries: list[str] = []
            if media.is_tv and media.episode is not None:
                season = media.season if media.season is not None else 1
                queries.append(f"{title} S{season:02d}E{media.episode:02d}")
            queries.append(title)
            for q in queries:
                try:
                    text, _url = self._get_html("/search?q=" + urllib.parse.quote(q))
                except ProviderError as exc:
                    if exc.kind == "blocked":
                        raise
                    continue
                found = self._parse_search(text)
                if not found:
                    continue
                trial = self._build_candidates(found, titles, media, ctx)
                if has_usable_candidate(media, trial, ctx.languages):
                    return trial
        return []

    @staticmethod
    def _parse_search(text: str) -> list[tuple[str, str]]:
        results: list[tuple[str, str]] = []
        seen: set[str] = set()

        # 结构 1：新版卡片 <a href="/detail/xxx.html" ...>标题</a>
        for m in re.finditer(r'<a[^>]+href="((?:https?://[^"/]+)?/detail/[^"#?]+\.html)"[^>]*>(.*?)</a>', text, re.S | re.I):
            href, label = m.group(1), html_lib.unescape(re.sub(r"<[^>]+>", "", m.group(2))).strip()
            if not label or len(label) < 2:
                continue
            if href in seen:
                continue
            seen.add(href)
            results.append((href, label))
        return results[:20]

    @staticmethod
    def _detect_lang(block: str) -> tuple[str, str]:
        low = block.lower()
        if re.search(r"双语|雙語|中英|简英|繁英|chs[&._-]?eng", low):
            return "zh-Bi", "双语字幕"
        if re.search(r"zh-cn|简中|简体|简\b|chs|gb", low) or "zh-cn" in low:
            return "zh-Hans", "简体中文"
        if re.search(r"zh-tw|繁中|繁体|繁\b|cht|big5", low):
            return "zh-Hant", "繁体中文"
        if re.search(r"eng|英文|英语|english", low):
            return "en", "英文"
        if re.search(r"jpn|日文|日语|japanese", low):
            return "ja", "日文"
        if re.search(r"kor|韩文|韩语|korean", low):
            return "ko", "韩文"
        return "zh-Hans", "中文"

    def _parse_detail(self, text: str, detail_url: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        # 下载链接形态：/dld/xxxx.html、/subs/xxxx、/download/xxx
        pattern = re.compile(
            r'<a[^>]+href="([^"]*(?:/dld/|/download/|/subs/)[^"]+)"[^>]*>(.*?)</a>',
            re.S | re.I,
        )
        matches = list(pattern.finditer(text))
        dom = self._domain()
        for m in matches:
            href = m.group(1).strip()
            if href.startswith("javascript:") or href.startswith("#"):
                continue
            if href.startswith("/"):
                href = dom + href
            elif not href.startswith("http"):
                href = urllib.parse.urljoin(detail_url, href)
            if href in seen:
                continue
            seen.add(href)
            # 取链接前后片段判断语言、格式、下载量
            start = max(0, m.start() - 900)
            end = min(len(text), m.end() + 500)
            block = text[start:end]
            # 若当前链接之后 1200 字符内还有下一个下载链接，截断避免串项
            next_pos = text.find(href, m.end())
            language, lang_label = self._detect_lang(block)
            fmt = "srt"
            if re.search(r"\.ass|>ass<|ass\.png|ass\.gif|/ass\.", block, re.I):
                fmt = "ass"
            elif re.search(r"\.sup|>sup<|sup\.png", block, re.I):
                fmt = "sup"
            dl = 0
            m_dl = re.search(r"(\d{1,6})\s*(?:次下载|下载)", block)
            if m_dl:
                dl = int(m_dl.group(1))
            m_name = re.search(r"([^<>\"]{2,120}\.(?:srt|ass|ssa|sup|zip|rar|7z))", block, re.I)
            name = m_name.group(1).strip() if m_name else ""
            note_m = re.search(r"(20\d{2}-\d{2}-\d{2})", block)
            items.append({
                "href": href,
                "language": language,
                "lang_label": lang_label,
                "fmt": fmt,
                "downloads": dl,
                "name": name,
                "note": note_m.group(1) if note_m else "",
            })
        # 兜底：详情页里很多站点的下载链接是 onclick="location.href='/dld/xxx'"
        if not items:
            for m in re.finditer(r"['\"](/(?:dld|download|subs)/[^'\"]+)['\"]", text):
                href = m.group(1)
                if href in seen:
                    continue
                seen.add(href)
                block = text[max(0, m.start() - 600): m.end() + 300]
                language, lang_label = self._detect_lang(block)
                items.append({
                    "href": dom + href, "language": language, "lang_label": lang_label,
                    "fmt": "srt", "downloads": 0, "name": "", "note": "",
                })
        return items[:15]

    def download(self, cand: Candidate) -> DownloadResult:
        href = str((cand.ref or {}).get("href") or "")
        if not href:
            raise ProviderError("缺少字幕库下载链接", kind="download")
        url = href if href.startswith("http") else self._domain() + ("" if href.startswith("/") else "/") + href
        try:
            resp = self.client().request("GET", url, headers={**self._headers(), "Referer": self._domain() + "/"})
        except NetworkError as exc:
            raise ProviderError(str(exc), kind="network", retryable=True) from exc
        ctype = (resp.header("Content-Type") or "").lower()
        if resp.status >= 400:
            raise ProviderError(f"字幕库下载失败：HTTP {resp.status}", kind="network" if resp.status >= 500 else "download")
        if not resp.data:
            raise ProviderError("字幕库返回空文件", kind="download")
        head = resp.data[:512].lstrip().lower()
        if "text/html" in ctype or head.startswith((b"<!doctype", b"<html")):
            self._check_block(resp.data[:8000].decode("utf-8", "ignore"), 200)
            raise ProviderError("未收到字幕文件，请检查 Cookie", kind="blocked")
        disp = resp.header("Content-Disposition") or ""
        filename = ""
        found = re.search(r'filename\*?=(?:UTF-8\'[^\']*\'|")?([^";]+)', disp, re.I)
        if found:
            filename = urllib.parse.unquote(found.group(1).strip().strip('"'))
        if not filename:
            base = urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1] or "zimuku_subtitle"
            if "." not in base:
                base += ".zip" if resp.data[:2] == b"PK" else ".srt"
            filename = base
        return DownloadResult(filename=filename, data=resp.data, language=cand.language)

    def test(self) -> dict[str, Any]:
        try:
            resp = self.client().request("GET", self._domain() + "/", headers=self._headers())
            text = resp.text or ""
            if any(k in text[:6000].lower() for k in _BLOCK_HINTS):
                return {"ok": False, "message": "站点需要验证，请更新 Cookie 或更换域名"}
            if resp.status >= 400:
                return {"ok": False, "message": f"站点返回 HTTP {resp.status}，请检查域名"}
            return {"ok": True, "message": "连接正常"}
        except Exception as exc:
            return {"ok": False, "message": f"无法访问：{exc}"}
