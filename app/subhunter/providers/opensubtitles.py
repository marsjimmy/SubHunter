"""OpenSubtitles REST API v1 Provider（API Key + 可选用户名密码登录）。"""
from __future__ import annotations

import re
import threading
import time
from typing import Any

from .. import __version__
from ..httpclient import NetworkError
from ..matcher import Candidate, title_similarity
from ..parser import MediaInfo, has_cjk
from ..util import normalize_lang
from .base import DownloadResult, Provider, ProviderContext, ProviderError, SearchResults, language_wanted

_OS_TO_INTERNAL = {
    "zh-cn": "zh-Hans", "zh-tw": "zh-Hant", "zh": "zh-Hans", "zh-hans": "zh-Hans", "zh-hant": "zh-Hant",
    "en": "en", "ja": "ja", "ko": "ko",
}


class OpenSubtitlesProvider(Provider):
    id = "opensubtitles"
    name = "OpenSubtitles"
    rate_limit = 1.1

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._token = ""
        self._token_expires = 0.0
        self._login_lock = threading.Lock()

    def _headers(self, auth: bool = True) -> dict[str, str]:
        api_key = self.cfg("api_key")
        if not api_key:
            raise ProviderError("请填写 API Key", kind="config")
        h = {
            "Api-Key": api_key,
            "User-Agent": f"SubHunter v{__version__}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if auth and self._token and time.time() < self._token_expires:
            h["Authorization"] = "Bearer " + self._token
        return h

    def _login(self, force: bool = False) -> bool:
        username, password = self.cfg("username"), self.cfg("password")
        if not username or not password:
            return False
        with self._login_lock:
            if not force and self._token and time.time() < self._token_expires:
                return True
            try:
                resp = self.client().request(
                    "POST", "/api/v1/login", json_body={"username": username, "password": password},
                    headers=self._headers(auth=False),
                )
            except NetworkError as exc:
                raise ProviderError(f"OpenSubtitles 登录请求失败：{exc}", kind="network", retryable=True) from exc
            data: Any = {}
            try:
                data = resp.json()
            except NetworkError:
                pass
            token = data.get("token") if isinstance(data, dict) else None
            if resp.status < 400 and token:
                self._token = str(token)
                self._token_expires = time.time() + 23 * 3600
                return True
            msg = ""
            if isinstance(data, dict):
                msg = str(data.get("message") or data.get("error") or "")
            raise ProviderError(f"OpenSubtitles 登录失败：{msg or f'HTTP {resp.status}'}（请检查用户名/密码与 API Key）", kind="auth")

    @staticmethod
    def _os_languages(languages: list[str]) -> str:
        codes: list[str] = []
        for lang in languages:
            if lang == "zh-Hans":
                codes.append("zh-cn")
            elif lang == "zh-Hant":
                codes.append("zh-tw")
            elif lang == "zh-Bi":
                codes.extend(["zh-cn", "zh-tw"])
            elif lang == "en":
                codes.append("en")
            elif lang == "ja":
                codes.append("ja")
            elif lang == "ko":
                codes.append("ko")
        seen: list[str] = []
        for c in codes:
            if c not in seen:
                seen.append(c)
        return ",".join(seen or ["en"])

    def search(self, media: MediaInfo, ctx: ProviderContext) -> list[Candidate]:
        # 搜索仅使用 API Key，下载或手动测试时才需要账号登录。
        headers = self._headers(auth=False)
        titles = media.search_titles(prefer="latin")[:4]
        if not titles:
            return []
        results = SearchResults(media, ctx)
        for title in titles:
            if len(title.strip()) < 2 and not has_cjk(title):
                continue
            base_params: dict[str, Any] = {
                "query": title,
                "languages": self._os_languages(ctx.languages),
                "order_by": "download_count",
                "page": 1,
            }
            if media.is_tv:
                base_params["type"] = "episode"
                if media.season is not None:
                    base_params["season_number"] = media.season
                if media.episode is not None:
                    base_params["episode_number"] = media.episode
            else:
                base_params["type"] = "movie"
            if media.year:
                base_params["year"] = media.year
            attempts: list[dict[str, Any]] = [base_params]
            if "year" in base_params:
                # 文件名年份可能与 TMDB/OpenSubtitles 不一致，带年份无结果时去掉年份再试一次
                no_year = dict(base_params)
                no_year.pop("year", None)
                attempts.append(no_year)
            for params in attempts:
                try:
                    resp = self.client().request(
                        "GET", "/api/v1/subtitles", params=params, headers=headers,
                    )
                except NetworkError as exc:
                    raise ProviderError(str(exc), kind="network", retryable=True) from exc
                if resp.status == 401:
                    raise ProviderError("OpenSubtitles API Key 无效（HTTP 401）", kind="auth")
                if resp.status == 429:
                    raise ProviderError("OpenSubtitles 请求超过每日/每分钟配额（HTTP 429）", kind="blocked", retryable=True)
                if resp.status >= 400:
                    raise ProviderError(f"OpenSubtitles 搜索失败：HTTP {resp.status}", kind="network" if resp.status >= 500 else "error")
                try:
                    data = resp.json()
                except NetworkError as exc:
                    raise ProviderError("OpenSubtitles 返回格式异常", kind="parse") from exc
                items = data.get("data") if isinstance(data, dict) else None
                if isinstance(items, list) and items:
                    found = self._parse_items(items, ctx, media)
                    if results.has_match(found):
                        return found
        return results.fallback

    def _parse_items(self, items: list[Any], ctx: ProviderContext, media: MediaInfo | None = None) -> list[Candidate]:
        wanted = set(ctx.languages)
        out: list[Candidate] = []
        seen_uids: set[str] = set()
        media_titles = []
        if media is not None:
            media_titles = [t for t in [media.title, media.alt_title, *(media.aliases or [])] if t]
        for item in items:
            if not isinstance(item, dict):
                continue
            attrs = item.get("attributes")
            if not isinstance(attrs, dict):
                continue
            files = attrs.get("files")
            if not isinstance(files, list) or not files or not isinstance(files[0], dict):
                continue
            file_id = files[0].get("file_id")
            file_name = str(files[0].get("file_name") or "")
            if not file_id:
                continue
            uid = f"opensubtitles:{file_id}"
            if uid in seen_uids:
                continue
            fd = attrs.get("feature_details")
            if not isinstance(fd, dict):
                fd = {}
            os_lang = str(attrs.get("language") or "").lower()
            language = _OS_TO_INTERNAL.get(os_lang) or normalize_lang(os_lang)
            release = str(attrs.get("release") or "")
            release_full = f"{release} {file_name}"
            feature = str(attrs.get("feature_type") or fd.get("feature_type") or "").lower()
            is_tv = feature in ("episode", "tvseries", "tv") or (not feature and fd.get("episode_number") is not None)
            series_title = fd.get("parent_title") if is_tv else None
            cand_title = str(series_title or fd.get("title") or fd.get("movie_name") or attrs.get("movie_name") or "")
            if media_titles:
                best_sim = max(
                    (title_similarity(t, cand_title) for t in media_titles if t),
                    default=0.0,
                )
                for probe in (release, file_name):
                    if probe:
                        best_sim = max(best_sim, max(title_similarity(t, probe) for t in media_titles))
                if best_sim < 0.5:
                    continue
            # 双语识别
            if re.search(r"(?i)双语|雙語|bilingual|chs[&._-]?eng|简英|繁英|中英", release_full + " " + str(attrs.get("comments") or "")):
                language = "zh-Bi"
            if not language_wanted(language, wanted):
                continue
            seen_uids.add(uid)
            fmt = file_name.rsplit(".", 1)[-1].lower() if "." in file_name else "srt"
            if fmt not in ("srt", "ass", "ssa", "vtt", "sub", "sup"):
                fmt = "srt"
            subtitles_id = item.get("id")
            count = str(attrs.get("download_count") or "0")
            out.append(Candidate(
                provider=self.id,
                uid=uid,
                title=cand_title,
                release_name=release or file_name,
                release_names=[x for x in (release, file_name) if x],
                language=language,
                language_label=str(attrs.get("language") or language),
                fmt=fmt,
                page_url=f"https://www.opensubtitles.com/en/subtitles/{subtitles_id}" if subtitles_id else "",
                downloads=int(count) if count.isdecimal() and len(count) <= 12 else 0,
                uploader=str((attrs.get("uploader") or {}).get("name") or "") if isinstance(attrs.get("uploader"), dict) else "",
                year=fd.get("year") if isinstance(fd.get("year"), int) else None,
                season=fd.get("season_number") if is_tv and isinstance(fd.get("season_number"), int) else None,
                episode=fd.get("episode_number") if is_tv and isinstance(fd.get("episode_number"), int) else None,
                is_tv=True if is_tv else (False if feature == "movie" else None),
                note=str(attrs.get("comments") or "")[:160],
                ref={"file_id": file_id, "file_name": file_name},
            ))
        return out

    def download(self, cand: Candidate) -> DownloadResult:
        file_id = (cand.ref or {}).get("file_id")
        if not file_id:
            raise ProviderError("缺少 OpenSubtitles file_id", kind="download")
        if self.cfg("username") and self.cfg("password"):
            self._login()
        for attempt in range(2):
            try:
                resp = self.client().request(
                    "POST", "/api/v1/download", json_body={"file_id": file_id},
                    headers=self._headers(auth=True),
                )
            except NetworkError as exc:
                raise ProviderError(str(exc), kind="network", retryable=True) from exc
            if resp.status == 401 and attempt == 0 and self.cfg("username") and self.cfg("password"):
                self._login(force=True)
                continue
            data: Any = {}
            try:
                data = resp.json()
            except NetworkError:
                pass
            if resp.status == 401:
                raise ProviderError("OpenSubtitles 下载需要登录：请在字幕库设置里填写用户名和密码", kind="auth")
            if resp.status == 406:
                raise ProviderError("OpenSubtitles 下载额度已用完或文件不可下载（HTTP 406）", kind="blocked")
            if resp.status == 429:
                raise ProviderError("OpenSubtitles 下载请求过于频繁（HTTP 429）", kind="blocked", retryable=True)
            if resp.status >= 400 or not isinstance(data, dict) or not data.get("link"):
                msg = data.get("message") if isinstance(data, dict) else ""
                raise ProviderError(f"OpenSubtitles 获取下载链接失败：{msg or f'HTTP {resp.status}'}", kind="download")
            link = str(data["link"])
            file_name = str(data.get("file_name") or (cand.ref or {}).get("file_name") or "opensubtitles.srt")
            try:
                fh = self.client().request("GET", link, headers={"Api-Key": self.cfg("api_key"), "User-Agent": f"SubHunter v{__version__}"})
            except NetworkError as exc:
                raise ProviderError(f"OpenSubtitles 字幕文件下载失败：{exc}", kind="network", retryable=True) from exc
            if fh.status >= 400 or not fh.data:
                raise ProviderError(f"OpenSubtitles 字幕文件下载失败：HTTP {fh.status}", kind="download")
            return DownloadResult(filename=file_name, data=fh.data, language=cand.language)
        raise ProviderError("OpenSubtitles 下载失败（登录状态异常）", kind="auth")

    def test(self) -> dict[str, Any]:
        if not self.cfg("api_key"):
            return {"ok": False, "message": "请填写 API Key"}
        try:
            resp = self.client().request(
                "GET", "/api/v1/subtitles",
                params={"query": "Inception", "languages": "en", "type": "movie"},
                headers=self._headers(auth=False),
            )
            if resp.status == 401:
                return {"ok": False, "message": "API Key 无效（HTTP 401）"}
            if resp.status >= 400:
                return {"ok": False, "message": f"接口返回 HTTP {resp.status}"}
            data = resp.json()
            total = data.get("total_count", len(data.get("data") or [])) if isinstance(data, dict) else 0
            msg = f"连接正常，找到 {total} 条结果"
            if self.cfg("username") and self.cfg("password"):
                self._login(force=True)
                msg += "；账号登录成功"
            else:
                msg += "（未填写用户名密码：搜索可用，下载可能要求登录）"
            return {"ok": True, "message": msg}
        except ProviderError as exc:
            return {"ok": False, "message": exc.message}
        except Exception as exc:
            return {"ok": False, "message": f"测试失败：{exc}"}
