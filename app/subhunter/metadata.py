"""可选 TMDB 元数据查询：补全中英文片名别名（纯标准库，不依赖外部包）。

不配置 TMDB API Key 时不会发起任何请求；配置后仅在文件名/NFO/目录里只有单一语言标题时查询一次。
"""
from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request
from difflib import SequenceMatcher
from typing import Any, Callable

DEFAULT_TMDB_API_BASE = "https://api.themoviedb.org/3"


class MetadataError(Exception):
    pass


def _norm(text: Any) -> str:
    return re.sub(r"[^0-9a-z\u3400-\u9fff]+", "", str(text or "").casefold())


def _default_fetcher(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(2 * 1024 * 1024)
    except Exception as exc:
        raise MetadataError(f"TMDB 请求失败：{exc}") from exc
    try:
        data = json.loads(raw.decode("utf-8", "ignore"))
    except Exception as exc:
        raise MetadataError("TMDB 返回格式异常") from exc
    if not isinstance(data, dict):
        raise MetadataError("TMDB 返回格式异常")
    return data


def _request_json(
    base_url: str,
    path: str,
    params: dict[str, Any],
    headers: dict[str, str],
    timeout: float,
    fetcher: Callable[[str, dict[str, str], float], dict[str, Any]] | None,
) -> dict[str, Any]:
    base = (base_url or DEFAULT_TMDB_API_BASE).strip().rstrip("/")
    url = base + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    fn = fetcher or _default_fetcher
    data = fn(url, headers, timeout)
    if not isinstance(data, dict):
        raise MetadataError("TMDB 返回格式异常")
    return data


def _item_year(item: dict[str, Any]) -> int | None:
    for key in ("release_date", "first_air_date"):
        val = str(item.get(key) or "")
        m = re.search(r"((?:19|20)\d{2})", val)
        if m:
            return int(m.group(1))
    return None


def tmdb_lookup_aliases(
    *,
    title: str,
    extra_titles: list[str] | None = None,
    year: int | None = None,
    is_tv: bool = False,
    imdb_id: str = "",
    tmdb_id: str | int | None = None,
    api_key: str = "",
    base_url: str = DEFAULT_TMDB_API_BASE,
    timeout: float = 8.0,
    fetcher: Callable[[str, dict[str, str], float], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """查询 TMDB（zh-CN）并返回候选别名列表与 tmdb_id。

    支持 v3 API Key（query 参数 api_key）与 v4 Read Access Token（Bearer 头）。
    """
    api_key = (api_key or "").strip()
    if not api_key:
        return {"aliases": [], "tmdb_id": None}
    headers = {"User-Agent": "SubHunter/1.0", "Accept": "application/json"}
    common: dict[str, Any] = {}
    if api_key.startswith("eyJ"):
        headers["Authorization"] = "Bearer " + api_key
    else:
        common["api_key"] = api_key
    media_type = "tv" if is_tv else "movie"
    result: dict[str, Any] | None = None

    # 1) NFO 中已有 TMDB ID：直接查询详情
    tid = str(tmdb_id or "").strip()
    if tid and tid.isdigit():
        try:
            data = _request_json(
                base_url, f"/{media_type}/{tid}", {**common, "language": "zh-CN"},
                headers, timeout, fetcher,
            )
            if data.get("title") or data.get("name"):
                result = data
        except MetadataError:
            result = None

    # 2) NFO 中已有 IMDb ID：用 /find 查询
    if result is None and imdb_id and imdb_id.startswith("tt"):
        try:
            data = _request_json(
                base_url, f"/find/{imdb_id}",
                {**common, "external_source": "imdb_id", "language": "zh-CN"},
                headers, timeout, fetcher,
            )
            arr = data.get("tv_results" if is_tv else "movie_results") or []
            if isinstance(arr, list) and arr and isinstance(arr[0], dict):
                result = arr[0]
        except MetadataError:
            result = None

    # 3) 按标题搜索（优先中文/英文主标题，必要时去掉年份再搜）
    queries: list[str] = []
    seen_q: set[str] = set()
    for candidate in [title, *(extra_titles or [])]:
        t = str(candidate or "").strip()
        key = _norm(t)
        if not key or key in seen_q:
            continue
        seen_q.add(key)
        queries.append(t)

    last_error: MetadataError | None = None
    if result is None:
        for query in queries[:3]:
            year_attempts: list[int | None] = [int(year), None] if year else [None]
            for y in year_attempts:
                params: dict[str, Any] = {
                    **common, "query": query, "language": "zh-CN",
                    "include_adult": "false", "page": 1,
                }
                if y:
                    params["first_air_date_year" if is_tv else "year"] = y
                try:
                    data = _request_json(
                        base_url, f"/search/{media_type}", params, headers, timeout, fetcher,
                    )
                except MetadataError as exc:
                    last_error = exc
                    break
                results = data.get("results")
                if not isinstance(results, list) or not results:
                    continue
                best: dict[str, Any] | None = None
                best_score = 0.0
                qn = _norm(query)
                for item in results[:10]:
                    if not isinstance(item, dict):
                        continue
                    names = [
                        item.get("title"), item.get("name"),
                        item.get("original_title"), item.get("original_name"),
                    ]
                    sim = max(
                        (SequenceMatcher(None, qn, _norm(n)).ratio() for n in names if _norm(n)),
                        default=0.0,
                    )
                    score = sim
                    item_year = _item_year(item)
                    if year and item_year:
                        if item_year == int(year):
                            score += 0.25
                        elif abs(item_year - int(year)) > 1:
                            score -= 0.2
                    if score > best_score:
                        best_score = score
                        best = item
                if best is not None and best_score >= 0.45:
                    result = best
                    break
            if result is not None:
                break
            if last_error is not None:
                break
        if result is None and last_error is not None:
            raise last_error

    if result is None:
        return {"aliases": [], "tmdb_id": None}

    aliases: list[str] = []
    seen: set[str] = set()
    for key in ("title", "name", "original_title", "original_name"):
        val = str(result.get(key) or "").strip()
        if not val:
            continue
        val = re.sub(r"\s+", " ", val).strip()
        k = _norm(val)
        if not k or k in seen:
            continue
        seen.add(k)
        aliases.append(val)
    for val in result.get("also_known_as") or []:
        if not isinstance(val, str):
            continue
        val = re.sub(r"\s+", " ", val).strip()
        k = _norm(val)
        if k and k not in seen:
            seen.add(k)
            aliases.append(val)
    return {"aliases": aliases[:10], "tmdb_id": result.get("id")}
