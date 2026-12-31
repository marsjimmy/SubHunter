"""ASSRT（伪射手）API Provider（Token）。"""
from __future__ import annotations

import re
from typing import Any

from ..episodes import season_episode
from ..httpclient import NetworkError
from ..matcher import Candidate
from ..parser import MediaInfo, has_cjk
from ..util import normalize_lang
from .base import DownloadResult, Provider, ProviderContext, ProviderError, has_usable_candidate, language_wanted


class AssrtProvider(Provider):
    id = "assrt"
    name = "ASSRT（伪射手）"
    rate_limit = 3.1  # 官方限制 20 次/分钟

    def _check_status(self, data: Any, resp_status: int, what: str) -> None:
        if not isinstance(data, dict):
            raise ProviderError(f"ASSRT {what}返回格式异常（HTTP {resp_status}）", kind="parse")
        status = data.get("status")
        if status == 0:
            return
        msg = str(data.get("errmsg") or "")
        if status == 20001 or "token" in msg.lower():
            raise ProviderError(f"ASSRT {what}失败：API Token 无效（{msg or status}）", kind="auth")
        if status == 30900:
            raise ProviderError("ASSRT API 配额超限（每分钟 20 次），请稍后再试", kind="blocked", retryable=True)
        raise ProviderError(f"ASSRT {what}失败：{msg or ('status=' + str(status))}", kind="error")

    def _build_candidates(self, subs: list[Any], wanted: set[str]) -> list[Candidate]:
        out: list[Candidate] = []
        for sub in subs:
            if not isinstance(sub, dict):
                continue
            sub_id = sub.get("id")
            if not sub_id:
                continue
            lang_obj = sub.get("lang") or {}
            langlist = lang_obj.get("langlist") if isinstance(lang_obj, dict) else {}
            desc = str(lang_obj.get("desc") or "") if isinstance(lang_obj, dict) else ""
            language = self._lang_of(desc, langlist if isinstance(langlist, dict) else {})
            if not language_wanted(language, wanted):
                continue
            native_name = str(sub.get("native_name") or "")
            videoname = str(sub.get("videoname") or "")
            subtype = str(sub.get("subtype") or "")
            fmt = "srt"
            low_sub = subtype.lower()
            if "ass" in low_sub or "ssa" in low_sub:
                fmt = "ass"
            elif "vobsub" in low_sub or "sub" in low_sub:
                fmt = "sub"
            elif "sup" in low_sub:
                fmt = "sup"
            release_site = str(sub.get("release_site") or "")
            note_parts = [x for x in (release_site, subtype, str(sub.get("upload_time") or "")[:10]) if x]
            try:
                downloads = max(0, int(sub.get("vote_score") or 0)) * 20
            except (TypeError, ValueError):
                downloads = 0
            out.append(Candidate(
                provider=self.id,
                uid=f"assrt:{sub_id}",
                title=native_name or videoname,
                release_name=videoname or native_name,
                release_names=[x for x in (videoname, native_name) if x],
                language=language,
                language_label=desc or language,
                fmt=fmt,
                page_url=f"https://assrt.net/xml/sub/{str(sub_id)[:3]}/{sub_id}.xml",
                downloads=downloads,
                note=" / ".join(note_parts)[:180],
                ref={"id": sub_id},
            ))
        return out

    def search(self, media: MediaInfo, ctx: ProviderContext) -> list[Candidate]:
        token = self.cfg("token")
        if not token:
            raise ProviderError("请填写 API Token", kind="config")
        titles = media.search_titles(prefer="cjk")[:4]
        if not titles:
            return []
        queries: list[tuple[str, bool]] = []
        if media.is_tv and media.episode is not None:
            season = media.season if media.season is not None else 1
            for t in titles[:3]:
                queries.append((f"{t} S{season:02d}E{media.episode:02d}", True))
                queries.append((t, False))
        else:
            for t in titles[:4]:
                queries.append((t, False))

        wanted = set(ctx.languages)
        last_err: ProviderError | None = None
        for q, is_episode_query in queries:
            if len(q.strip()) < 2 and not has_cjk(q):
                continue
            params: dict[str, Any] = {"token": token, "q": q, "cnt": 15, "pos": 0}
            if is_episode_query and media.is_tv:
                params["is_file"] = 1
            try:
                resp = self.client().request("GET", "/v1/sub/search", params=params)
            except NetworkError as exc:
                last_err = ProviderError(str(exc), kind="network", retryable=True)
                continue
            if resp.status >= 500:
                last_err = ProviderError(f"ASSRT 服务暂时不可用（HTTP {resp.status}）", kind="network", retryable=True)
                continue
            try:
                data = resp.json()
            except NetworkError as exc:
                raise ProviderError("ASSRT 返回格式异常", kind="parse") from exc
            self._check_status(data, resp.status, "搜索")
            found = ((data.get("sub") or {}).get("subs") or []) if isinstance(data, dict) else []
            if not found:
                continue
            trial = self._build_candidates(found, wanted)
            if media.is_tv and media.episode is not None:
                # 下载时用于从合集/多文件列表里挑出对应集数
                hint = {"season": media.season if media.season is not None else 1, "episode": media.episode}
                for cand in trial:
                    cand.ref.update(hint)
            if has_usable_candidate(media, trial, ctx.languages):
                return trial
        if last_err is not None:
            raise last_err
        return []

    @staticmethod
    def _pick_direct_file(direct: list[dict[str, Any]], cand: Candidate) -> dict[str, Any] | None:
        """从字幕包的文件直链中挑出目标集数（若无集数要求则优先匹配格式）。"""
        ref = cand.ref or {}
        hint_s, hint_e = ref.get("season"), ref.get("episode")
        pool = direct
        if hint_e is not None:
            exact: list[dict[str, Any]] = []
            for item in direct:
                fs, fe = season_episode(str(item.get("f") or ""))
                if fe == hint_e and (fs is None or hint_s is None or fs == hint_s):
                    exact.append(item)
            if not exact:
                return None
            pool = exact
        if cand.fmt:
            for item in pool:
                if str(item["f"]).lower().endswith("." + cand.fmt):
                    return item
        return pool[0]

    @staticmethod
    def _lang_of(desc: str, langlist: dict[str, Any]) -> str:
        if langlist.get("langdou") or "双语" in desc or "雙語" in desc:
            return "zh-Bi"
        if langlist.get("langchs") or "简" in desc:
            return "zh-Hans"
        if langlist.get("langcht") or "繁" in desc:
            return "zh-Hant"
        if langlist.get("langjap") or "日" in desc:
            return "ja"
        if langlist.get("langkor") or "韩" in desc or "韓" in desc:
            return "ko"
        if langlist.get("langeng") or "英" in desc:
            return "en"
        return normalize_lang(desc)

    def download(self, cand: Candidate) -> DownloadResult:
        token = self.cfg("token")
        if not token:
            raise ProviderError("未配置 ASSRT API Token", kind="config")
        sub_id = (cand.ref or {}).get("id")
        if not sub_id:
            raise ProviderError("缺少 ASSRT 字幕 ID", kind="download")
        try:
            resp = self.client().request("GET", "/v1/sub/detail", params={"token": token, "id": sub_id})
        except NetworkError as exc:
            raise ProviderError(str(exc), kind="network", retryable=True) from exc
        try:
            data = resp.json()
        except NetworkError as exc:
            raise ProviderError("ASSRT 详情返回格式异常", kind="parse") from exc
        self._check_status(data, resp.status, "获取详情")
        subs = ((data.get("sub") or {}).get("subs") or []) if isinstance(data, dict) else []
        if not subs:
            raise ProviderError("ASSRT 未返回字幕详情", kind="download")
        detail = subs[0]
        filelist = detail.get("filelist") or []
        chosen_url = ""
        chosen_name = str(detail.get("filename") or f"assrt_{sub_id}.zip")
        # 优先取压缩包内单个字幕文件的直链（通常是 srt，可避免服务器没有 unrar）
        direct: list[dict[str, Any]] = []
        for item in filelist:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "")
            fname = str(item.get("f") or "")
            if url and re.search(r"\.(srt|ass|ssa|vtt|sup|sub|smi)$", fname, re.I):
                direct.append({"url": url, "f": fname})
        if direct:
            # 剧集：优先文件名带对应集数的，避免从合集里拿错集
            pick = self._pick_direct_file(direct, cand)
            if pick is not None:
                chosen_url = pick["url"]
                chosen_name = pick["f"]
            else:
                # 直链里找不到目标集数时退回压缩包，由后续解包流程按集数筛选
                chosen_url = str(detail.get("url") or "")
        else:
            chosen_url = str(detail.get("url") or "")
        if not chosen_url:
            raise ProviderError("ASSRT 未返回可用的下载地址（可能需要更高账号权限）", kind="download")
        try:
            fh = self.client().request("GET", chosen_url)
        except NetworkError as exc:
            raise ProviderError(str(exc), kind="network", retryable=True) from exc
        if fh.status >= 400 or not fh.data:
            raise ProviderError(f"ASSRT 字幕下载失败：HTTP {fh.status}", kind="download")
        if fh.data[:512].lstrip().lower().startswith((b"<html", b"<!doctype")):
            raise ProviderError("ASSRT 返回了网页而不是字幕文件", kind="blocked")
        return DownloadResult(filename=chosen_name, data=fh.data, language=cand.language)

    def test(self) -> dict[str, Any]:
        if not self.cfg("token"):
            return {"ok": False, "message": "请填写 API Token"}
        try:
            resp = self.client().request("GET", "/v1/sub/search", params={"token": self.cfg("token"), "q": "Inception", "cnt": 1})
            data = resp.json()
            if isinstance(data, dict) and data.get("status") == 0:
                quota = ""
                try:
                    qresp = self.client().request("GET", "/v1/user/quota", params={"token": self.cfg("token")})
                    qdata = qresp.json()
                    if isinstance(qdata, dict) and qdata.get("status") == 0:
                        quota = f"，当前每分钟配额 {((qdata.get('user') or {}).get('quota'))}"
                except Exception:
                    pass
                return {"ok": True, "message": f"API 连接正常{quota}"}
            msg = data.get("errmsg") if isinstance(data, dict) else f"HTTP {resp.status}"
            return {"ok": False, "message": f"Token 校验失败：{msg}"}
        except Exception as exc:
            return {"ok": False, "message": f"测试失败：{exc}"}
