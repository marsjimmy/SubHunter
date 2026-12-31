"""SubHD 字幕库（支持邮箱+密码登录、Cookie，网页解析）。"""
from __future__ import annotations

import re
import threading
import time
import urllib.parse
from typing import Any

from ..httpclient import NetworkError
from ..htmltree import Node, parse_html
from ..matcher import Candidate
from ..parser import MediaInfo
from ..util import clean_text, normalize_lang, parse_count
from .base import DownloadResult, Provider, ProviderContext, ProviderError, has_usable_candidate, language_wanted

_SID_RE = re.compile(r"/a/([A-Za-z0-9]+)")
_CARD_STOP_TAGS = frozenset({"body", "html", "#root", "main", "table", "tbody", "ul", "ol"})


class SubHDProvider(Provider):
    id = "subhd"
    name = "SubHD"
    rate_limit = 1.5

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._login_lock = threading.Lock()
        self._login_state = "unknown"  # unknown | ok | anonymous | failed
        self._login_error = ""
        self._wechat_lock = threading.Lock()
        self._wechat_code = ""
        self._wechat_expires = 0.0

    # ------------------------------------------------------------------
    def _client_with_cookie(self):
        client = self.client()
        # 若配置了浏览器 Cookie，则用其覆盖（每次配置对象新建时设置一次）
        marker = getattr(self, "_cookie_applied_for", None)
        cookie_cfg = self.cfg("cookie")
        if cookie_cfg and marker != (id(self.config), cookie_cfg):
            # 合并而不是清空：保留微信验证（wxg）等程序会话 Cookie，避免下次请求又回到未验证状态
            client.merge_cookie_header(cookie_cfg)
            self._cookie_applied_for = (id(self.config), cookie_cfg)
        return client

    def _ensure_login(self) -> None:
        email, password = self.cfg("email"), self.cfg("password")
        if not email or not password or self.cfg("cookie"):
            return
        with self._login_lock:
            if self._login_state in ("ok", "anonymous", "failed"):
                return
            client = self._client_with_cookie()
            try:
                resp = client.request("POST", "/api/set/login", json_body={"email": email, "pwd": password},
                                      headers={"Referer": client.url("/set/login"), "Origin": client.base_url})
            except NetworkError as exc:
                self._login_state = "failed"
                self._login_error = f"SubHD 登录请求失败：{exc}"
                raise ProviderError(self._login_error, kind="network", retryable=True) from exc
            data: Any = {}
            try:
                data = resp.json()
            except NetworkError:
                pass
            if resp.status < 400 and isinstance(data, dict) and data.get("success"):
                self._login_state = "ok"
                self._login_error = ""
            else:
                msg = data.get("msg") if isinstance(data, dict) else ""
                self._login_state = "failed"
                self._login_error = f"SubHD 登录失败：{msg or f'HTTP {resp.status}'}"
                raise ProviderError(self._login_error, kind="auth")

    # ------------------------------------------------------------------
    # 微信公众号验证（/api/wechat-gate/code 生成 6 位数字，发送到公众号「火星研究社」后解锁）
    # 验证状态绑定在 wxg 会话 Cookie 上，HttpClient 会把 Cookie 持久化到 data_dir/cookies/subhd.txt
    # ------------------------------------------------------------------
    @staticmethod
    def _wechat_headers(client, sid: str = "") -> dict[str, str]:
        base = client.base_url
        ref = f"{base}/down/{sid}" if sid else f"{base}/"
        return {"Referer": ref, "Origin": base, "X-Requested-With": "XMLHttpRequest"}

    def _request_wechat_code(self, client, sid: str = "", force: bool = False) -> tuple[str, int]:
        with self._wechat_lock:
            now = time.time()
            if not force and self._wechat_code and now < self._wechat_expires:
                return self._wechat_code, max(1, int(self._wechat_expires - now))
            try:
                resp = client.request("POST", "/api/wechat-gate/code", headers=self._wechat_headers(client, sid))
                data = resp.json()
            except NetworkError as exc:
                raise ProviderError(f"获取验证码失败：{exc}", kind="network", retryable=True) from exc
            code = str(data.get("code") or "").strip() if isinstance(data, dict) else ""
            if resp.status >= 400 or not code:
                msg = data.get("msg") if isinstance(data, dict) else ""
                raise ProviderError(f"获取验证码失败：{msg or f'HTTP {resp.status}'}", kind="blocked")
            self._wechat_code = code
            self._wechat_expires = now + 295.0
            return code, 295

    def wechat_status(self) -> dict[str, Any]:
        client = self._client_with_cookie()
        try:
            resp = client.request("GET", "/api/wechat-gate/status", headers=self._wechat_headers(client))
            data = resp.json()
        except NetworkError as exc:
            raise ProviderError(f"查询验证状态失败：{exc}", kind="network", retryable=True) from exc
        verified = bool(isinstance(data, dict) and data.get("verified"))
        result: dict[str, Any] = {"ok": True, "verified": verified}
        with self._wechat_lock:
            if verified:
                self._wechat_code = ""
                self._wechat_expires = 0.0
            elif self._wechat_code and time.time() < self._wechat_expires:
                result["code"] = self._wechat_code
                result["expires_in"] = max(1, int(self._wechat_expires - time.time()))
        return result

    def wechat_start(self) -> dict[str, Any]:
        client = self._client_with_cookie()
        st = self.wechat_status()
        if st.get("verified"):
            return {
                "ok": True, "verified": True,
                "message": "微信验证已通过，可以重试下载。",
                "qr_url": "/api/providers/subhd/wechat/qr",
            }
        code, ttl = self._request_wechat_code(client, force=True)
        return {
            "ok": True, "verified": False, "code": code, "expires_in": ttl,
            "message": f"请向公众号「火星研究社」发送 {code}",
            "qr_url": "/api/providers/subhd/wechat/qr",
        }

    def wechat_qr(self) -> tuple[bytes, str]:
        client = self._client_with_cookie()
        try:
            resp = client.request("GET", "/public/images/wechat-qr.jpg", headers={"Referer": client.base_url + "/"})
        except NetworkError as exc:
            raise ProviderError(f"获取二维码失败：{exc}", kind="network", retryable=True) from exc
        if resp.status >= 400 or not resp.data:
            raise ProviderError(f"获取二维码失败：HTTP {resp.status}", kind="network")
        return resp.data, resp.header("content-type") or "image/jpeg"

    # ------------------------------------------------------------------
    _CF_MARKERS = (
        "just a moment", "cf-chl", "challenge-platform",
        "enable javascript and cookies to continue",
        "attention required", "checking your browser",
    )

    @classmethod
    def _is_cf_challenge(cls, resp: Any) -> bool:
        """判断响应是否来自 Cloudflare 人机验证/拦截页。"""
        if resp is None:
            return False
        try:
            mitigated = str(resp.header("cf-mitigated") or "").lower()
        except Exception:
            mitigated = ""
        if mitigated and "challenge" in mitigated:
            return True
        head = (getattr(resp, "text", "") or "")[:8000].lower()
        if any(marker in head for marker in cls._CF_MARKERS):
            return True
        if getattr(resp, "status", 0) == 403:
            return True
        return False

    def _cf_message(self, status: int = 403) -> str:
        host = urllib.parse.urlsplit(self.cfg("base_url") or "https://subhd.tv").hostname or "SubHD"
        return (
            f"{host} 需要 Cloudflare 验证（HTTP {status}）。"
            "请在浏览器完成验证，更新 Cookie（含 cf_clearance）和 User-Agent，并检查代理地址。"
        )

    def _search_page(self, keyword: str) -> str:
        path = "/search/" + urllib.parse.quote(keyword.strip(), safe="")
        client = self._client_with_cookie()
        resp: Any = None
        for attempt in range(3):
            try:
                resp = client.request("GET", path)
            except NetworkError as exc:
                raise ProviderError(str(exc), kind="network", retryable=True) from exc
            if not self._is_cf_challenge(resp):
                break
            if attempt < 2:
                time.sleep(2.5 * (attempt + 1))
        if self._is_cf_challenge(resp):
            raise ProviderError(self._cf_message(resp.status), kind="blocked", retryable=True)
        if resp.status >= 400:
            raise ProviderError(f"SubHD 搜索失败：HTTP {resp.status}", kind="network" if resp.status >= 500 else "error")
        return resp.text

    @staticmethod
    def _lang_of_labels(labels: list[str]) -> str:
        joined = " ".join(labels)
        if "双语" in joined or "雙語" in joined or "中英" in joined or "简英" in joined or "繁英" in joined or "簡英" in joined:
            return "zh-Bi"
        has_zh = any(("简" in x or "簡" in x or "繁" in x or "中" in x or "双" in x or "雙" in x) for x in labels)
        has_en = any(("英" in x or "english" in x.lower()) for x in labels)
        if has_zh and has_en:
            return "zh-Bi"
        if "简" in joined or "簡" in joined:
            return "zh-Hans"
        if "繁" in joined:
            return "zh-Hant"
        for label in labels:
            code = normalize_lang(label)
            if code != "other":
                return code
        return normalize_lang(joined)

    @staticmethod
    def _closest_card_block(anchor: Node, anchor_ids: set[int]) -> Node:
        """页面没有可识别的卡片容器时，从标题链接向上找只包含这一条结果的块。"""
        cur = anchor
        best = anchor.parent or anchor
        while True:
            parent = cur.parent
            if parent is None or parent.tag in _CARD_STOP_TAGS:
                break
            if sum(1 for n in parent.iter_nodes("a") if id(n) in anchor_ids) != 1:
                break
            if len(parent.text(" ")) > 2400:
                break
            best = parent
            cur = parent
            if any(n.has_classes("text-truncate", "py-2", "f11") or "view-text" in n.classes
                   for n in parent.iter_nodes()):
                break
        return best

    def _card_from_node(self, container: Node, anchor: Node | None = None) -> dict[str, Any] | None:
        title_link = anchor
        sid = ""
        if title_link is not None:
            m = _SID_RE.search(title_link.attr("href"))
            sid = m.group(1) if m else ""
        else:
            fallback: tuple[Node, str] | None = None
            for a in container.iter_nodes("a"):
                m = _SID_RE.search(a.attr("href"))
                if not m:
                    continue
                if "link-dark" in a.classes:
                    title_link, sid = a, m.group(1)
                    break
                if fallback is None:
                    fallback = (a, m.group(1))
            if title_link is None and fallback is not None:
                title_link, sid = fallback
        if title_link is None or not sid:
            return None
        title = clean_text(title_link.text(" "))
        release = ""
        for node in container.iter_nodes():
            if "view-text" in node.classes:
                release = clean_text(node.text(" "))
                break
        labels_scope = container
        for node in container.iter_nodes():
            if node.has_classes("text-truncate", "py-2", "f11"):
                labels_scope = node
                break
        lang_labels: list[str] = []
        fmts: list[str] = []
        source_label = ""
        for span in labels_scope.iter_nodes("span"):
            cls = span.classes
            text = clean_text(span.text(" "))
            if not text:
                continue
            if "p-1" in cls and "fw-bold" in cls:
                lang_labels.append(text)
            if "p-1" in cls and "text-secondary" in cls:
                fmts.append(text.lower())
            if "rounded" in cls and "text-white" in cls and not source_label:
                source_label = text
        fmt = "srt"
        if fmts:
            f = fmts[0]
            if f in ("ass", "ssa"):
                fmt = "ass"
            elif "sup" in f:
                fmt = "sup"
            elif f == "sub":
                fmt = "sub"
        downloads = 0
        counts = [
            clean_text(s.text(" "))
            for s in container.iter_nodes("span")
            if s.has_classes("align-text-top", "me-3")
        ]
        counts = [c for c in counts if c]
        if counts:
            downloads = parse_count(counts[-1])
        uploader = ""
        for a in container.iter_nodes("a"):
            if a.attr("href").startswith("/u/"):
                uploader = clean_text(a.text(" "))
                if uploader:
                    break
        date = ""
        for t in container.iter_nodes("time"):
            dt = t.attr("datetime")
            if dt:
                date = dt[:10]
                break
        if not date:
            for t in container.iter_nodes("time"):
                txt = clean_text(t.text(" "))
                if re.match(r"\d{4}-\d{2}-\d{2}", txt):
                    date = txt[:10]
                    break
        return {
            "sid": sid,
            "title": title,
            "release": release,
            "language": self._lang_of_labels(lang_labels),
            "lang_labels": lang_labels,
            "fmt": fmt,
            "downloads": downloads,
            "uploader": uploader,
            "date": date,
            "source_label": source_label,
        }

    def _parse_cards(self, text: str) -> list[dict[str, Any]]:
        root = parse_html(text)
        card_nodes: list[Node] = []
        for node in root.iter_nodes():
            if node.tag != "div":
                continue
            cls = node.classes
            if "bg-white" in cls and "rounded-3" in cls and ("shadow-sm" in cls or "mb-4" in cls):
                card_nodes.append(node)
        # 只保留最外层卡片容器，避免嵌套的同名 div 被当作两张卡片
        card_ids = {id(n) for n in card_nodes}
        cards: list[dict[str, Any]] = []
        seen_sids: set[str] = set()
        for node in card_nodes:
            parent = node.parent
            nested = False
            while parent is not None:
                if id(parent) in card_ids:
                    nested = True
                    break
                parent = parent.parent
            if nested:
                continue
            card = self._card_from_node(node)
            if card and card["sid"] not in seen_sids:
                seen_sids.add(card["sid"])
                cards.append(card)
        if cards:
            return cards
        # 兜底：卡片容器 class 改名时按标题链接定位最近的结果块（仍只取该块内部内容）
        anchors: list[tuple[Node, str]] = []
        for a in root.iter_nodes("a"):
            if "link-dark" not in a.classes:
                continue
            m = _SID_RE.search(a.attr("href"))
            if m:
                anchors.append((a, m.group(1)))
        anchor_ids = {id(a) for a, _ in anchors}
        for a, sid in anchors:
            if sid in seen_sids:
                continue
            block = self._closest_card_block(a, anchor_ids)
            card = self._card_from_node(block, anchor=a)
            if card and card["sid"] not in seen_sids:
                seen_sids.add(card["sid"])
                cards.append(card)
        return cards

    def _candidate_from_card(self, c: dict[str, Any]) -> Candidate:
        language = c["language"]
        labels = "/".join(c["lang_labels"])
        note = " ".join(x for x in (c["source_label"], c["date"], ("下载 " + str(c["downloads"])) if c["downloads"] else "") if x)
        return Candidate(
            provider=self.id,
            uid=f"subhd:{c['sid']}",
            title=c["title"],
            release_name=c["release"] or c["title"],
            release_names=[r for r in (c["release"], c["title"]) if r],
            language=language,
            language_label=labels or language,
            fmt=c["fmt"],
            page_url=self._client_with_cookie().url(f"/a/{c['sid']}"),
            downloads=c["downloads"],
            uploader=c["uploader"],
            note=note[:200],
            ref={"sid": c["sid"]},
        )

    def search(self, media: MediaInfo, ctx: ProviderContext) -> list[Candidate]:
        self._ensure_login()
        titles = media.search_titles(prefer="cjk")[:4]
        if not titles:
            return []
        wanted = set(ctx.languages)

        def lang_ok(language: str) -> bool:
            return language_wanted(language, wanted)

        out: list[Candidate] = []
        seen_ids: set[str] = set()
        last_err: ProviderError | None = None
        for title in titles:
            keywords: list[str] = []
            if media.is_tv and media.episode is not None:
                season = media.season if media.season is not None else 1
                keywords.append(f"{title} S{season:02d}E{media.episode:02d}")
            keywords.append(title)
            title_hit = False
            for kw in keywords:
                try:
                    page = self._search_page(kw)
                except ProviderError as exc:
                    last_err = exc
                    continue
                got: list[dict[str, Any]] = []
                for card in self._parse_cards(page):
                    if card["sid"] in seen_ids or not lang_ok(card["language"]):
                        continue
                    seen_ids.add(card["sid"])
                    got.append(card)
                if not got:
                    continue
                trial = [self._candidate_from_card(c) for c in got]
                if has_usable_candidate(media, trial, ctx.languages):
                    out = trial
                    title_hit = True
                    break
            if title_hit:
                break
        if not out and last_err is not None:
            raise last_err
        return out

    def download(self, cand: Candidate) -> DownloadResult:
        self._ensure_login()
        sid = (cand.ref or {}).get("sid")
        if not sid:
            raise ProviderError("缺少 SubHD 字幕 ID", kind="download")
        client = self._client_with_cookie()
        base = client.base_url
        page = f"/a/{sid}"
        headers = {"Referer": base + page, "Origin": base, "X-Requested-With": "XMLHttpRequest"}
        try:
            prep = client.request("POST", "/api/sub/prepare-download", json_body={"sid": sid}, headers=headers)
            if self._is_cf_challenge(prep):
                raise ProviderError(self._cf_message(prep.status), kind="blocked", retryable=True)
            try:
                data = prep.json()
            except NetworkError as exc:
                raise ProviderError("SubHD 准备下载接口返回异常", kind="blocked") from exc
            if not (isinstance(data, dict) and data.get("success") and isinstance(data.get("url"), str)):
                msg = data.get("msg") if isinstance(data, dict) else ""
                raise ProviderError(f"SubHD 准备下载失败：{msg or f'HTTP {prep.status}'}", kind="blocked")
            down_page = data["url"]
            if not down_page.startswith("/"):
                down_page = "/" + down_page
            # 打开下载中转页（设置 /api/sub/down 所需的临时 Cookie）
            gate = client.request("GET", down_page, headers={"Referer": base + page})
            if self._is_cf_challenge(gate):
                raise ProviderError(self._cf_message(gate.status), kind="blocked", retryable=True)
            if gate.status >= 400:
                raise ProviderError(f"SubHD 下载页打开失败：HTTP {gate.status}", kind="network")
            # 调用最终下载接口（页面要求带 turnstileToken 字段；未触发验证时可为空）
            final_headers = {
                "Referer": base + down_page, "Origin": base,
                "Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest",
            }
            result = client.request("POST", "/api/sub/down", json_body={
                "sid": sid, "turnstileToken": "", "timeZone": "Asia/Shanghai",
            }, headers=final_headers)
            if self._is_cf_challenge(result):
                raise ProviderError(self._cf_message(result.status), kind="blocked", retryable=True)
            try:
                rj = result.json()
            except NetworkError as exc:
                raise ProviderError(f"SubHD 下载接口返回异常（HTTP {result.status}）", kind="blocked") from exc
            if isinstance(rj, dict) and rj.get("success") is True and rj.get("pass") is True and rj.get("url"):
                file_url = str(rj["url"])
                fh = client.request("GET", file_url, headers={"Referer": base + down_page})
                if self._is_cf_challenge(fh):
                    raise ProviderError(self._cf_message(fh.status), kind="blocked", retryable=True)
                if fh.status >= 400 or not fh.data:
                    raise ProviderError(f"SubHD 字幕文件下载失败：HTTP {fh.status}", kind="download")
                if fh.data[:512].lstrip().lower().startswith((b"<html", b"<!doctype")):
                    raise ProviderError("未收到字幕文件，请检查登录和验证状态", kind="blocked")
                # 文件名：SubHD 下载地址通常带扩展名；否则按候选信息推断
                ext = file_url.split("?")[0].rsplit(".", 1)[-1].lower()
                if ext not in ("srt", "ass", "ssa", "sup", "sub", "zip", "rar", "7z", "gz", "vtt", "idx"):
                    ext = cand.fmt or "srt"
                stem = re.sub(r"[\\/:*?\"<>|]+", " ", cand.title or "subhd").strip()[:60] or "subhd"
                return DownloadResult(filename=f"{stem}.{ext}", data=fh.data, language=cand.language)
            # 失败原因归类
            msg = str(rj.get("msg") or "") if isinstance(rj, dict) else ""
            if isinstance(rj, dict) and rj.get("wechatRequired"):
                code, ttl = self._request_wechat_code(client, sid)
                minutes = max(1, (ttl + 59) // 60)
                raise ProviderError(
                    f"请在 {minutes} 分钟内向公众号「火星研究社」发送 {code}，验证后可单条或全部重试。",
                    kind="blocked",
                )
            if isinstance(rj, dict) and rj.get("dailyLimitReached"):
                raise ProviderError("SubHD 今日下载次数已用完", kind="blocked")
            if isinstance(rj, dict) and (rj.get("turnstileRequired") or "验证" in msg):
                raise ProviderError("请在 SubHD 网页完成人机验证后重试", kind="blocked")
            raise ProviderError(f"SubHD 下载失败：{msg or ('HTTP %s' % result.status)}", kind="download")
        except NetworkError as exc:
            raise ProviderError(str(exc), kind="network", retryable=True) from exc

    def test(self) -> dict[str, Any]:
        try:
            text = self._search_page("流浪地球")
            cards = self._parse_cards(text)
            message = f"连接正常，找到 {len(cards)} 条字幕"
            self._ensure_login()
            if self._login_state == "failed":
                return {"ok": False, "message": self._login_error or "登录失败，请检查邮箱和密码"}
            if self._login_state == "ok":
                message += "，已登录"
            elif self.cfg("cookie"):
                message += "，已加载 Cookie"
            elif not self.cfg("email"):
                message += "，未登录"
            return {"ok": bool(cards), "message": message if cards else "连接正常，未找到测试字幕"}
        except ProviderError as exc:
            return {"ok": False, "message": exc.message}
        except Exception as exc:
            return {"ok": False, "message": f"测试失败：{exc}"}
