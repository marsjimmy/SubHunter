"""字幕库 Provider 基类与通用数据结构。"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Any

from ..httpclient import HttpClient, NetworkError, Response, retry_call
from ..matcher import Candidate, score_candidate
from ..parser import MediaInfo
from ..util import RateLimiter


class ProviderError(Exception):
    """字幕库调用错误，kind 用于 UI 与日志区分原因。"""

    def __init__(self, message: str, *, kind: str = "error", retryable: bool = False):
        super().__init__(message)
        self.message = message
        self.kind = kind  # config | auth | blocked | network | parse | download | error
        self.retryable = retryable


@dataclass
class DownloadResult:
    filename: str
    data: bytes
    language: str = "other"
    note: str = ""


@dataclass
class ProviderContext:
    languages: list[str] = field(default_factory=lambda: ["zh-Hans", "zh-Hant", "en"])
    timeout: float = 20.0
    data_dir: str = ""
    min_score: int = 0  # 手动搜索保留所有通过硬性条件的候选
    prefer_bilingual: bool = True


class SearchResults:
    """同一字幕库的多次查询。自动搜索未达阈值时继续尝试，保留最高分供任务详情显示。"""

    def __init__(self, media: MediaInfo, ctx: ProviderContext):
        self.media = media
        self.ctx = ctx
        self.fallback: list[Candidate] = []

    def has_match(self, candidates: list[Candidate]) -> bool:
        for cand in candidates:
            try:
                score = score_candidate(self.media, cand, self.ctx.languages,
                                        prefer_bilingual=self.ctx.prefer_bilingual).score
            except Exception:
                continue
            if score >= self.ctx.min_score:
                return True
            if score >= 0 and (not self.fallback or score > self.fallback[0].score):
                self.fallback = [cand]
        return False


class Provider:
    id = ""
    name = ""
    rate_limit = 1.0

    def __init__(self, config: dict[str, Any], data_dir: str, timeout: float = 20.0):
        self.config = dict(config or {})
        self.data_dir = data_dir
        self.timeout = float(timeout or 20.0)
        self.limiter = RateLimiter(self.rate_limit)
        self._client: HttpClient | None = None
        self._client_key: tuple[str, str, float] | None = None

    # ------------------------------------------------------------------
    @property
    def enabled(self) -> bool:
        return bool(self.config.get("enabled", False))

    def cfg(self, key: str, default: str = "") -> str:
        return str(self.config.get(key, default) or "").strip()

    def need(self, key: str, label: str) -> str:
        val = self.cfg(key)
        if not val:
            raise ProviderError(f"未配置 {label}", kind="config")
        return val

    def client(self, *, base_url: str | None = None, headers: dict[str, str] | None = None) -> HttpClient:
        base = (base_url or self.cfg("base_url") or "").rstrip("/")
        proxy = self.cfg("proxy")
        # 可选自定义 User-Agent（使用浏览器 cf_clearance Cookie 时必须与浏览器 UA 完全一致）
        merged_headers = dict(headers or {})
        custom_ua = self.cfg("user_agent")
        if custom_ua and "User-Agent" not in merged_headers:
            merged_headers["User-Agent"] = custom_ua
        key = (base, proxy, self.timeout, custom_ua, tuple(sorted(merged_headers.items())))
        if self._client is None or self._client_key != key:
            cookie_file = os.path.join(self.data_dir, "cookies", f"{self.id}.txt") if self.data_dir else ""
            self._client = HttpClient(
                base_url=base, proxy=proxy, timeout=self.timeout,
                default_headers=merged_headers or None, cookie_file=cookie_file, limiter=self.limiter,
            )
            self._client_key = key
        return self._client

    def request(self, method: str, path: str, *, retries: int = 1, **kw: Any) -> Response:
        def call() -> Response:
            return self.client().request(method, path, **kw)

        try:
            return retry_call(call, attempts=retries + 1, delay=1.5)
        except NetworkError as exc:
            raise ProviderError(str(exc), kind="network", retryable=True) from exc

    def get(self, path: str, **kw: Any) -> Response:
        return self.request("GET", path, **kw)

    def post(self, path: str, **kw: Any) -> Response:
        return self.request("POST", path, **kw)

    def ensure_ok(self, resp: Response, what: str = "请求") -> Response:
        if resp.status >= 400:
            if resp.status in (401, 403):
                raise ProviderError(f"{what}失败：HTTP {resp.status}（需要登录、Cookie 或触发了站点防护）", kind="auth")
            if resp.status == 429:
                raise ProviderError(f"{what}失败：请求过于频繁（HTTP 429）", kind="blocked", retryable=True)
            raise ProviderError(f"{what}失败：HTTP {resp.status}", kind="network" if resp.status >= 500 else "error",
                                retryable=resp.status >= 500)
        return resp

    # ------------------------------------------------------------------
    def search(self, media: MediaInfo, ctx: ProviderContext) -> list[Candidate]:
        raise NotImplementedError

    def download(self, cand: Candidate) -> DownloadResult:
        raise NotImplementedError

    def test(self) -> dict[str, Any]:
        """测试连通性与凭据，返回 {ok, message, sample?}。"""
        return {"ok": True, "message": "未实现测试"}

    # ------------------------------------------------------------------
    @staticmethod
    def safe_time() -> float:
        return time.time()

def language_wanted(language: str, wanted: set[str] | list[str] | tuple[str, ...]) -> bool:
    """候选字幕的语言是否满足期望语言（与 matcher._lang_rank 的兼容规则保持一致）。

    - 未指定期望语言时全部接受；
    - 想要双语时，单语简/繁体中文可以兜底；
    - 想要简/繁中文时，双语字幕也可用。
    """
    if not wanted or language in wanted:
        return True
    if language == "zh-Bi" and ("zh-Hans" in wanted or "zh-Hant" in wanted):
        return True
    if language in ("zh-Hans", "zh-Hant") and "zh-Bi" in wanted:
        return True
    return False
