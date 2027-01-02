"""SubDL API Provider（API Key）。"""
from __future__ import annotations

import os
import re
import urllib.parse
from typing import Any

from ..httpclient import NetworkError
from ..matcher import Candidate
from ..parser import MediaInfo, has_cjk
from .base import DownloadResult, Provider, ProviderContext, ProviderError, SearchResults

_LANG_CODES = {
    "zh-Hans": "ZH",
    "zh-Hant": "ZHT",
    "zh-Bi": "ZH",
    "en": "EN",
    "ja": "JA",
    "ko": "KO",
}


class SubDLProvider(Provider):
    id = "subdl"
    name = "SubDL"
    rate_limit = 1.0

    def _build_candidates(
        self,
        chosen_data: dict[str, Any],
        lang: str,
        code: str,
        media: MediaInfo,
    ) -> list[Candidate]:
        results = chosen_data.get("results") or []
        result0 = results[0] if results and isinstance(results[0], dict) else {}
        work_title = str(result0.get("name") or media.title)
        work_year = result0.get("year") if isinstance(result0.get("year"), int) else None
        subtitles = chosen_data.get("subtitles") or []
        out: list[Candidate] = []
        for sub in subtitles:
            if not isinstance(sub, dict):
                continue
            url = str(sub.get("url") or "").strip()
            if not url:
                continue
            release_name = str(sub.get("release_name") or "").strip()
            name = str(sub.get("name") or "").strip()
            unpack_names: list[str] = []
            for uf in sub.get("unpack_files") or []:
                if isinstance(uf, dict):
                    if uf.get("name"):
                        unpack_names.append(str(uf["name"]))
                    if uf.get("release_name"):
                        unpack_names.append(str(uf["release_name"]))
            release_names = [x for x in [release_name, name] + unpack_names[:8] if x]
            # SubDL 的 ZH 查询同时包含简/繁结果，不能直接当成双语字幕，只有文件名等有双语线索时才标 zh-Bi
            cand_lang = "zh-Hans" if lang == "zh-Bi" else lang
            # 根据文件名/发布名识别双语
            joined = " ".join(release_names)
            if re.search(r"(?i)双语|雙語|bilingual|chs[&._-]?eng|简英|繁英|中英|zh[._-]?bi", joined):
                cand_lang = "zh-Bi"
            if re.search(r"(?i)chs|简中|简体|zh-cn|gb", joined) and re.search(r"(?i)eng|英文|英语", joined):
                cand_lang = "zh-Bi"
            season = sub.get("season") if isinstance(sub.get("season"), int) else None
            episode = sub.get("episode") if isinstance(sub.get("episode"), int) else None
            full_season = str(sub.get("full_season")).lower() in ("1", "true")
            fmt = "srt"
            low_name = (name or release_name).lower()
            for ext in ("ass", "ssa", "sup", "vtt", "sub"):
                if low_name.endswith("." + ext) or f".{ext}." in low_name:
                    fmt = "ass" if ext == "ssa" else ext
                    break
            downloads_raw = sub.get("download_count")
            downloads = int(downloads_raw) if str(downloads_raw or "").isdigit() else 0
            out.append(Candidate(
                provider=self.id,
                uid=f"subdl:{url}",
                title=work_title,
                release_name=release_name or name or str(sub.get("name") or ""),
                release_names=release_names[:12],
                language=cand_lang,
                language_label={"zh-Hans": "简体中文", "zh-Hant": "繁体中文", "zh-Bi": "双语字幕", "en": "英文", "ja": "日文", "ko": "韩文"}.get(cand_lang, code),
                fmt=fmt,
                page_url="",
                uploader=str(sub.get("author") or "") if isinstance(sub.get("author"), str) else "",
                downloads=downloads,
                year=work_year,
                season=season,
                episode=None if full_season else episode,
                is_tv=bool(media.is_tv),
                note="整季合集" if full_season else str(sub.get("comment") or "")[:160],
                ref={"url": url, "name": name, "full_season": full_season},
            ))
        return out

    def search(self, media: MediaInfo, ctx: ProviderContext) -> list[Candidate]:
        api_key = self.cfg("api_key")
        if not api_key:
            raise ProviderError("请填写 API Key", kind="config")
        titles = media.search_titles(prefer="latin")[:4]
        if not titles:
            return []
        # 每种语言单独查询，便于确定字幕语言
        lang_codes: list[tuple[str, str]] = []
        for lang in ctx.languages:
            code = _LANG_CODES.get(lang)
            if code and (lang, code) not in lang_codes and code not in [c for _, c in lang_codes]:
                lang_codes.append((lang, code))
        out: list[Candidate] = []
        errors: list[str] = []
        total_requests = 0
        failed_requests = 0
        for lang, code in lang_codes:
            results = SearchResults(media, ctx)
            lang_out: list[Candidate] = []
            for title in titles:
                if len(title.strip()) < 2 and not has_cjk(title):
                    continue
                base_params: dict[str, Any] = {
                    "api_key": api_key,
                    "film_name": title,
                    "languages": code,
                    "type": "tv" if media.is_tv else "movie",
                    "subs_per_page": 30,
                    "unpack": 1,
                    "releases": 1,
                    "client": "other",
                }
                if media.year:
                    base_params["year"] = media.year
                if media.is_tv:
                    if media.season is not None:
                        base_params["season_number"] = media.season
                    if media.episode is not None:
                        base_params.setdefault("season_number", 1)
                        base_params["episode_number"] = media.episode
                attempts = [base_params]
                if "year" in base_params:
                    no_year = dict(base_params)
                    no_year.pop("year", None)
                    attempts.append(no_year)
                for params in attempts:
                    total_requests += 1
                    try:
                        resp = self.client().request("GET", "/api/v1/subtitles", params=params)
                    except NetworkError as exc:
                        errors.append(str(exc))
                        failed_requests += 1
                        continue
                    if resp.status == 403 or resp.status == 401:
                        raise ProviderError("SubDL API Key 无效或无权限（HTTP %s）" % resp.status, kind="auth")
                    if resp.status == 429:
                        raise ProviderError("SubDL 请求过于频繁（HTTP 429）", kind="blocked", retryable=True)
                    if resp.status >= 400:
                        errors.append(f"HTTP {resp.status}")
                        failed_requests += 1
                        continue
                    try:
                        data = resp.json()
                    except NetworkError:
                        errors.append("返回格式异常")
                        failed_requests += 1
                        continue
                    if not isinstance(data, dict) or not data.get("status"):
                        msg = data.get("message") if isinstance(data, dict) else ""
                        if "auth" in str(msg).lower() or "key" in str(msg).lower():
                            raise ProviderError(f"SubDL 返回错误：{msg or 'API Key 无效'}", kind="auth")
                        continue
                    if data.get("subtitles"):
                        trial = self._build_candidates(data, lang, code, media)
                        if results.has_match(trial):
                            lang_out = trial
                            break
                if lang_out:
                    break
            out.extend(lang_out or results.fallback)
        if not out and errors and failed_requests == total_requests and total_requests > 0:
            raise ProviderError("SubDL 请求失败：" + errors[0], kind="network", retryable=True)
        return out

    def download(self, cand: Candidate) -> DownloadResult:
        url = str((cand.ref or {}).get("url") or "")
        if not url:
            raise ProviderError("缺少 SubDL 下载地址", kind="download")
        dl_url = url if url.startswith(("http://", "https://")) else "https://dl.subdl.com" + ("" if url.startswith("/") else "/") + url
        try:
            resp = self.client().request("GET", dl_url, headers={"User-Agent": "Mozilla/5.0"})
        except NetworkError as exc:
            raise ProviderError(str(exc), kind="network", retryable=True) from exc
        if resp.status >= 400:
            raise ProviderError(f"SubDL 字幕下载失败：HTTP {resp.status}", kind="network" if resp.status >= 500 else "download")
        if not resp.data:
            raise ProviderError("SubDL 返回空文件", kind="download")
        if resp.data[:512].lstrip().lower().startswith((b"<html", b"<!doctype")):
            raise ProviderError("SubDL 返回了网页而不是字幕文件", kind="blocked")
        name = str((cand.ref or {}).get("name") or "")
        if not name or "." not in name:
            name = os.path.basename(urllib.parse.urlsplit(dl_url).path) or "subdl_subtitle.zip"
        return DownloadResult(filename=name, data=resp.data, language=cand.language)

    def test(self) -> dict[str, Any]:
        if not self.cfg("api_key"):
            return {"ok": False, "message": "请填写 API Key"}
        try:
            resp = self.client().request("GET", "/api/v1/subtitles", params={
                "api_key": self.cfg("api_key"), "film_name": "Inception", "languages": "EN", "type": "movie",
            })
            if resp.status in (401, 403):
                return {"ok": False, "message": "API Key 无效（HTTP %s）" % resp.status}
            if resp.status >= 400:
                return {"ok": False, "message": f"接口返回 HTTP {resp.status}"}
            data = resp.json()
            if isinstance(data, dict) and data.get("status"):
                return {"ok": True, "message": f"连接正常，找到 {len(data.get('subtitles') or [])} 条字幕"}
            return {"ok": False, "message": f"返回异常：{(data or {}).get('message') if isinstance(data, dict) else ''}"}
        except Exception as exc:
            return {"ok": False, "message": f"测试失败：{exc}"}
