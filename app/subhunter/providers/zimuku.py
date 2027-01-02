"""字幕库（Zimuku）实验性 Provider：HTML 解析，支持自定义域名与浏览器 Cookie。"""
from __future__ import annotations

import html as html_lib
import re
import urllib.parse
from typing import Any

from ..httpclient import NetworkError
from ..htmltree import Node, parse_html
from ..matcher import Candidate, title_similarity
from ..parser import MediaInfo, has_cjk
from .base import DownloadResult, Provider, ProviderContext, ProviderError, SearchResults, language_wanted

_BLOCK_HINTS = ("网站访问认证", "访问认证", "yunsuo", "安全验证", "人机验证", "请开启javascript", "cloudflare", "captcha")

_DL_LINK_RE = re.compile(r"(?:/dld/|/download/|/subs/)", re.I)
_QUOTED_URL_RE = re.compile(r"""['"]([^'"]*(?:/dld/|/download/|/subs/)[^'"]*)['"]""", re.I)
_TOKEN_URL_RE = re.compile(r"""([^\s'\"<>]*(?:/dld/|/download/|/subs/)[^\s'\"<>]*)""", re.I)
_ITEM_FILE_RE = re.compile(r"\.(?:srt|ass|ssa|sup|zip|rar|7z)(?![a-z0-9])", re.I)
_ITEM_LANG_RE = re.compile(
    r"简体|繁体|簡體|繁體|简中|簡中|繁中|双语|雙語|中英|简英|簡英|繁英|中字|中文|英文|英语|英語|"
    r"日文|日本語|日语|日語|韩文|韩语|韓語|韓文|"
    r"(?<![a-z0-9])(?:chs|cht|zh[-_]?(?:cn|tw|hk|hans|hant)|big5|eng|jpn|kor)(?![a-z0-9])",
    re.I,
)
_ITEM_META_RE = re.compile(
    r"(?:19|20)\d{2}-\d{2}-\d{2}|"
    r"\d+(?:\.\d+)?\s*(?:KB|MB|GB)(?![a-z])|"
    r"(?<![a-z0-9])(?:SRT|ASS|SSA|SUP)(?![a-z0-9])|"
    r"\d+\s*(?:次下载|人下载)",
    re.I,
)
_CONTAINER_STOP_TAGS = frozenset({
    "table", "tbody", "thead", "tfoot", "ul", "ol", "dl", "main", "body", "html", "#root",
})
_CONTAINER_STOP_CLASSES = frozenset({"container", "container-fluid", "wrapper", "wrap", "main", "page", "content"})

_ZH_BI_RE = re.compile(
    r"双语|雙語|中英|简英|簡英|繁英|"
    r"(?:简体|简中|繁体|繁中|簡體|繁體)\s*[/&+、|]\s*(?:英文|英语|英語)|"
    r"(?:英文|英语|英語)\s*[/&+、|]\s*(?:简体|简中|繁体|繁中|簡體|繁體)|"
    r"(?<![a-z0-9])(?:chs|cht|zh[-_]?(?:cn|tw|hk|hans|hant)|sc|tc)\s*[&+._-]\s*(?:eng|en)(?![a-z0-9])|"
    r"(?<![a-z0-9])(?:eng|en)\s*[&+._-]\s*(?:chs|cht|zh[-_]?(?:cn|tw|hk|hans|hant)|sc|tc)(?![a-z0-9])",
    re.I,
)
_ZH_HANS_RE = re.compile(
    r"简体|簡體|简中|簡中|简字|简英|简体中文|简\b|簡\b|"
    r"(?<![a-z0-9])(?:chs|zh[-_]?cn|zh[-_]?hans|gb2312|gbk|gb18030)(?![a-z0-9])",
    re.I,
)
_ZH_HANT_RE = re.compile(
    r"繁体|繁體|繁中|繁體中文|繁体中文|繁\b|"
    r"(?<![a-z0-9])(?:cht|zh[-_]?tw|zh[-_]?hk|zh[-_]?hant|big5)(?![a-z0-9])",
    re.I,
)
_EN_RE = re.compile(r"英文|英语|英語|english|(?<![a-z0-9])(?:eng|en)(?![a-z0-9])", re.I)
_JA_RE = re.compile(r"日文|日语|日語|日本語|japanese|(?<![a-z0-9])(?:jpn|ja)(?![a-z0-9])", re.I)
_KO_RE = re.compile(r"韩文|韩语|韓文|韓語|korean|(?<![a-z0-9])(?:kor|ko)(?![a-z0-9])", re.I)
_NAME_FULL_RE = re.compile(r"^.{0,120}?\.(?:srt|ass|ssa|sup|zip|rar|7z)$", re.I)
_NAME_SEARCH_RE = re.compile(r'([^<>"\n]{2,120}\.(?:srt|ass|ssa|sup|zip|rar|7z))(?![a-z0-9])', re.I)


def _count_links(node: Node, link_ids: set[int]) -> int:
    return sum(1 for n in node.iter_nodes() if id(n) in link_ids)


def _pick_item_container(anchor: Node, link_ids: set[int]) -> Node:
    """从下载链接向上找到属于该条目的最小容器（避免把相邻条目的语言/格式带进来）。"""
    chain = [anchor]
    cur = anchor
    while True:
        parent = cur.parent
        if parent is None or parent.tag in _CONTAINER_STOP_TAGS:
            break
        if parent.classes & _CONTAINER_STOP_CLASSES:
            break
        if _count_links(parent, link_ids) != 1:
            break
        if len(parent.text(" ")) > 2400:
            break
        chain.append(parent)
        cur = parent
    # 优先取“包含文件名/语言+元信息”的最外层祖先（一行或一张条目卡片）
    for node in reversed(chain):
        if node is anchor:
            continue
        text = node.text(" ")
        if _ITEM_FILE_RE.search(text):
            return node
        if _ITEM_LANG_RE.search(text) and _ITEM_META_RE.search(text):
            return node
    for node in reversed(chain):
        if node.tag in ("tr", "li", "article", "dd", "section", "div", "td"):
            return node
    return chain[-1] if len(chain) > 1 else anchor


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
            raise ProviderError(f"字幕库返回 HTTP {resp.status}", kind="network" if resp.status >= 500 else "error",
                                retryable=resp.status >= 500)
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
        last_error = None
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
                if exc.kind == "network":
                    last_error = exc
                continue
            page_title = label or titles[0]
            m_title = re.search(r"<title>(.*?)</title>", detail_text, re.S | re.I)
            if m_title:
                page_title = re.sub(r"\s*[-_|].*字幕.*$", "", html_lib.unescape(m_title.group(1))).strip() or page_title
            for item in self._parse_detail(detail_text, detail_url):
                language = item["language"]
                if not language_wanted(language, wanted):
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
        if not out and last_error:
            raise last_error
        return out

    def search(self, media: MediaInfo, ctx: ProviderContext) -> list[Candidate]:
        titles = media.search_titles(prefer="cjk")[:4]
        results = SearchResults(media, ctx)
        last_error = None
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
                    found = self._parse_search(text)
                    if not found:
                        continue
                    trial = self._build_candidates(found, titles, media, ctx)
                except ProviderError as exc:
                    if exc.kind == "blocked":
                        raise
                    if exc.kind == "network":
                        last_error = exc
                    continue
                if results.has_match(trial):
                    return trial
        if last_error:
            raise last_error
        return results.fallback

    @staticmethod
    def _parse_search(text: str) -> list[tuple[str, str]]:
        results: list[tuple[str, str]] = []
        seen: set[str] = set()

        # 结构 1：新版卡片 <a href="/detail/xxx.html" ...>标题</a>
        for m in re.finditer(r'<a[^>]+href="((?:https?://[^"/]+)?/detail/[^"#?]+\.html)"[^>]*>(.*?)</a>', text, re.S | re.I):
            href, label = m.group(1), html_lib.unescape(re.sub(r"<[^>]+>", "", m.group(2))).strip()
            if not label or (len(label) < 2 and not has_cjk(label)):
                continue
            if href in seen:
                continue
            seen.add(href)
            results.append((href, label))
        return results[:20]

    @staticmethod
    def _detect_lang(block: str) -> tuple[str, str]:
        if _ZH_BI_RE.search(block):
            return "zh-Bi", "双语字幕"
        if _ZH_HANS_RE.search(block):
            return "zh-Hans", "简体中文"
        if _ZH_HANT_RE.search(block):
            return "zh-Hant", "繁体中文"
        if _EN_RE.search(block):
            return "en", "英文"
        if _JA_RE.search(block):
            return "ja", "日文"
        if _KO_RE.search(block):
            return "ko", "韩文"
        return "zh-Hans", "中文"

    @staticmethod
    def _extract_download_url(value: str) -> str:
        text = (value or "").strip()
        if not text or not _DL_LINK_RE.search(text):
            return ""
        if text.lower().startswith(("javascript:", "#", "mailto:", "tel:")):
            quoted = _QUOTED_URL_RE.search(text)
            if not quoted:
                return ""
            text = quoted.group(1).strip()
            if text.lower().startswith(("javascript:", "#")):
                return ""
            return text
        quoted = _QUOTED_URL_RE.search(text)
        if quoted:
            return quoted.group(1).strip()
        token = _TOKEN_URL_RE.search(text)
        return token.group(1).strip() if token else ""

    @classmethod
    def _download_href(cls, node: Node) -> str:
        if node.tag in ("script", "style", "noscript", "template"):
            return ""
        if node.tag == "a":
            url = cls._extract_download_url(node.attr("href"))
            if url:
                return url
        for key, value in node.attrs.items():
            if key in ("href", "src"):
                continue
            if key in ("onclick", "onmousedown", "onmouseup", "data-href", "data-url", "data-link", "data-download"):
                url = cls._extract_download_url(value)
                if url:
                    return url
        return ""

    @staticmethod
    def _detect_fmt(hay: str) -> str:
        low = hay.lower()
        if re.search(r"(?<![a-z0-9])(?:ass|ssa)(?![a-z0-9])", low):
            return "ass"
        if re.search(r"(?<![a-z0-9])sup(?![a-z0-9])", low):
            return "sup"
        return "srt"

    @staticmethod
    def _pick_name(pieces: list[str]) -> str:
        for piece in pieces:
            if len(piece) <= 124 and _NAME_FULL_RE.match(piece) and not re.search(r"下载|次", piece):
                return piece
        for piece in pieces:
            m = _NAME_SEARCH_RE.search(piece)
            if not m:
                continue
            name = re.sub(r"^.*?[：:]\s*", "", m.group(1).strip())
            if name and "下载" not in name:
                return name
        return ""

    def _parse_detail(self, text: str, detail_url: str) -> list[dict[str, Any]]:
        root = parse_html(text)
        dom = self._domain()
        link_nodes: list[tuple[Node, str]] = []
        seen: set[str] = set()
        for node in root.iter_nodes():
            raw = self._download_href(node)
            if not raw:
                continue
            href = raw.strip()
            if href.startswith("#") or href.lower().startswith("javascript:"):
                continue
            if href.startswith("//"):
                href = urllib.parse.urlsplit(detail_url).scheme + ":" + href
            elif href.startswith("/"):
                href = dom + href
            elif not href.startswith("http"):
                href = urllib.parse.urljoin(detail_url, href)
            if href in seen:
                continue
            seen.add(href)
            link_nodes.append((node, href))
        link_ids = {id(node) for node, _ in link_nodes}
        items: list[dict[str, Any]] = []
        for node, href in link_nodes:
            # 只在“属于这条下载链接的容器”内判断语言/格式/名称，不再使用跨条目的字符窗口
            container = _pick_item_container(node, link_ids)
            pieces = container.pieces()
            item_text = " ".join(pieces)
            hay_parts = [item_text]
            for sub in container.iter_nodes():
                if sub.tag in ("img", "i", "span", "a", "button", "td"):
                    for key in ("title", "alt", "src"):
                        val = sub.attr(key)
                        if val:
                            hay_parts.append(val)
            hay = " ".join(hay_parts)
            language, lang_label = self._detect_lang(hay)
            fmt = self._detect_fmt(hay)
            dl = 0
            m_dl = re.search(r"(\d{1,6})\s*(?:次下载|下载)", item_text)
            if not m_dl:
                m_dl = re.search(r"下载\s*[：:]?\s*(\d{1,6})", item_text)
            if m_dl:
                dl = int(m_dl.group(1))
            note_m = re.search(r"(20\d{2}-\d{2}-\d{2})", item_text)
            items.append({
                "href": href,
                "language": language,
                "lang_label": lang_label,
                "fmt": fmt,
                "downloads": dl,
                "name": self._pick_name(pieces),
                "note": note_m.group(1) if note_m else "",
            })
            if len(items) >= 15:
                break
        # 兜底：链接由脚本拼接、无法在元素属性中定位时，只在匹配位置极小范围内判断
        if not items:
            for m in re.finditer(r"['\"](/(?:dld|download|subs)/[^'\"]+)['\"]", text):
                href = m.group(1)
                if href in seen:
                    continue
                seen.add(href)
                block = text[max(0, m.start() - 240): m.end() + 160]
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
