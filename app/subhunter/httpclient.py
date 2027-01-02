"""基于标准库 urllib 的轻量 HTTP 客户端：Cookie 持久化、gzip、代理、超时。"""
from __future__ import annotations

import gzip
import http.cookiejar
import json as jsonlib
import os
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass, field
from typing import Any

from .util import RateLimiter

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class NetworkError(Exception):
    """网络请求失败（超时、DNS、连接断开等）。"""


@dataclass
class Response:
    status: int
    headers: dict[str, str] = field(default_factory=dict)
    data: bytes = b""
    url: str = ""

    @property
    def text(self) -> str:
        ctype = self.headers.get("content-type", "")
        charset = "utf-8"
        if "charset=" in ctype:
            charset = ctype.split("charset=", 1)[1].split(";")[0].strip() or "utf-8"
        try:
            return self.data.decode(charset, errors="replace")
        except LookupError:
            return self.data.decode("utf-8", errors="replace")

    def json(self) -> Any:
        try:
            return jsonlib.loads(self.data.decode("utf-8", errors="replace"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise NetworkError(f"返回内容不是合法 JSON（HTTP {self.status}）") from exc

    def header(self, name: str) -> str:
        return self.headers.get(name.lower(), "")

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise NetworkError(http_error_message(self))


def http_error_message(resp: Response) -> str:
    status = resp.status
    if status == 401:
        return "HTTP 401 未授权：请检查 API Key / 账号密码 / Token"
    if status == 403:
        return "HTTP 403 被拒绝：可能需要配置 Cookie、登录账号，或触发了站点防护"
    if status == 404:
        return "HTTP 404 页面不存在"
    if status == 429:
        return "HTTP 429 请求过于频繁，请稍后再试"
    if status in (502, 503, 504):
        return f"HTTP {status} 站点暂时不可用或网络受限"
    return f"HTTP {status} 请求失败"


class HttpClient:
    def __init__(
        self,
        *,
        base_url: str = "",
        proxy: str = "",
        timeout: float = 20.0,
        default_headers: dict[str, str] | None = None,
        cookie_file: str = "",
        use_env_proxy: bool = False,
        limiter: RateLimiter | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.proxy = (proxy or "").strip()
        self.timeout = timeout
        self.default_headers = {
            "User-Agent": DEFAULT_UA,
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Accept-Encoding": "gzip, deflate",
        }
        if default_headers:
            self.default_headers.update(default_headers)
        self.cookie_file = cookie_file
        self.use_env_proxy = use_env_proxy
        self.limiter = limiter
        self._lock = threading.RLock()
        self._opener = self._build_opener()

    # ------------------------------------------------------------------
    def _build_opener(self) -> urllib.request.OpenerDirector:
        jar = http.cookiejar.MozillaCookieJar(self.cookie_file) if self.cookie_file else http.cookiejar.CookieJar()
        if self.cookie_file and os.path.exists(self.cookie_file):
            try:
                jar.load(ignore_discard=True, ignore_expires=False)
            except (OSError, http.cookiejar.LoadError):
                pass
        self._jar = jar
        handlers: list[Any] = [urllib.request.HTTPCookieProcessor(jar)]
        if self.proxy:
            if "://" not in self.proxy:
                self.proxy = "http://" + self.proxy
            handlers.append(urllib.request.ProxyHandler({"http": self.proxy, "https": self.proxy}))
        elif not self.use_env_proxy:
            handlers.append(urllib.request.ProxyHandler({}))
        return urllib.request.build_opener(*handlers)

    def _save_cookies(self) -> None:
        if not self.cookie_file:
            return
        try:
            os.makedirs(os.path.dirname(self.cookie_file), exist_ok=True)
            with self._lock:
                self._jar.save(ignore_discard=True, ignore_expires=False)
            try:
                os.chmod(self.cookie_file, 0o600)
            except OSError:
                pass
        except (OSError, http.cookiejar.LoadError):
            pass

    def set_cookie_header(self, cookie_text: str, *, clear: bool = True) -> None:
        """用浏览器复制的一整段 Cookie 覆盖（或合并）当前 Cookie（按域名解析）。"""
        with self._lock:
            if clear:
                self._jar.clear()
            if not cookie_text:
                self._save_cookies()
                return
            host = urllib.parse.urlsplit(self.base_url).hostname or ""
            for part in cookie_text.replace("\n", ";").split(";"):
                part = part.strip()
                if not part or "=" not in part:
                    continue
                k, v = part.split("=", 1)
                k, v = k.strip(), v.strip()
                if not k:
                    continue
                c = http.cookiejar.Cookie(
                    version=0, name=k, value=v, port=None, port_specified=False,
                    domain=host, domain_specified=bool(host), domain_initial_dot=False,
                    path="/", path_specified=True, secure=True, expires=None, discard=False,
                    comment=None, comment_url=None, rest={}, rfc2109=False,
                )
                self._jar.set_cookie(c)
            self._save_cookies()

    def merge_cookie_header(self, cookie_text: str) -> None:
        """合并浏览器 Cookie 到当前 Cookie 罐（保留程序会话产生的 Cookie，如微信验证会话）。"""
        self.set_cookie_header(cookie_text, clear=False)

    def url(self, path_or_url: str, params: dict[str, Any] | None = None) -> str:
        if path_or_url.startswith(("http://", "https://")):
            url = path_or_url.replace(" ", "%20").replace("\r", "").replace("\n", "")
        else:
            raw_path = path_or_url if path_or_url.startswith("/") else "/" + path_or_url
            safe_path = urllib.parse.quote(raw_path, safe="/:@!$&'()*+,;=-._~%?")
            url = self.base_url + safe_path
        if params:
            pairs = []
            for k, v in params.items():
                if v is None:
                    continue
                if isinstance(v, (list, tuple)):
                    for item in v:
                        pairs.append((k, str(item)))
                else:
                    pairs.append((k, str(v)))
            if pairs:
                sep = "&" if "?" in url else "?"
                url += sep + urllib.parse.urlencode(pairs)
        return url

    def request(
        self,
        method: str,
        path_or_url: str,
        *,
        params: dict[str, Any] | None = None,
        data: bytes | str | dict[str, Any] | None = None,
        json_body: Any = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        follow_redirects: bool = True,
    ) -> Response:
        url = self.url(path_or_url, params)
        hdrs = dict(self.default_headers)
        if headers:
            hdrs.update({k: v for k, v in headers.items() if v is not None})
        body: bytes | None = None
        if json_body is not None:
            body = jsonlib.dumps(json_body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json; charset=utf-8")
            hdrs.setdefault("Accept", "application/json")
        elif isinstance(data, dict):
            body = urllib.parse.urlencode(data).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
        elif isinstance(data, str):
            body = data.encode("utf-8")
        elif isinstance(data, bytes):
            body = data

        req = urllib.request.Request(url, data=body, method=method.upper(), headers=hdrs)

        # 对不自动跟随重定向的请求使用自定义 handler
        opener = self._opener
        if not follow_redirects:
            class _NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
                    return None

            opener = urllib.request.build_opener(
                urllib.request.HTTPCookieProcessor(self._jar), _NoRedirect(),
                *([] if not self.proxy else [urllib.request.ProxyHandler({"http": self.proxy, "https": self.proxy})]),
            )

        # 同一字幕库的直调、封装请求和重试共用同一个限速器。
        if self.limiter is not None:
            self.limiter.wait()
        try:
            with opener.open(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read()
                status = resp.status
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                final_url = resp.geturl()
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read()
            except Exception:
                raw = b""
            status = exc.code
            resp_headers = {k.lower(): v for k, v in (exc.headers or {}).items()}
            final_url = exc.geturl() if hasattr(exc, "geturl") else url
            self._save_cookies()
            return Response(status=status, headers=resp_headers, data=self._decode_body(raw, resp_headers), url=final_url)
        except socket.timeout as exc:
            raise NetworkError(f"请求超时（{timeout or self.timeout:.0f} 秒）：{urllib.parse.urlsplit(url).netloc}") from exc
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, socket.timeout):
                raise NetworkError(f"请求超时：{urllib.parse.urlsplit(url).netloc}") from exc
            raise NetworkError(f"网络请求失败：{reason}") from exc
        except (ConnectionError, OSError, ValueError) as exc:
            raise NetworkError(f"网络请求失败：{exc}") from exc

        self._save_cookies()
        decoded = self._decode_body(raw, resp_headers)
        return Response(status=status, headers=resp_headers, data=decoded, url=final_url)

    @staticmethod
    def _decode_body(raw: bytes, headers: dict[str, str]) -> bytes:
        enc = headers.get("content-encoding", "").lower()
        try:
            if "gzip" in enc:
                return gzip.decompress(raw)
            if "deflate" in enc:
                try:
                    return zlib.decompress(raw)
                except zlib.error:
                    return zlib.decompress(raw, -zlib.MAX_WBITS)
        except (OSError, zlib.error):
            return raw
        return raw

    def get(self, path: str, **kw: Any) -> Response:
        return self.request("GET", path, **kw)

    def post(self, path: str, **kw: Any) -> Response:
        return self.request("POST", path, **kw)

    def get_json(self, path: str, **kw: Any) -> Any:
        resp = self.get(path, **kw)
        if resp.status >= 400:
            raise NetworkError(http_error_message(resp))
        return resp.json()

    def post_json(self, path: str, **kw: Any) -> Any:
        resp = self.post(path, **kw)
        if resp.status >= 400:
            raise NetworkError(http_error_message(resp))
        return resp.json()


def retry_call(func, *, attempts: int = 2, delay: float = 1.5, retry_on=(NetworkError,)):
    """对网络抖动做简单重试。"""
    last_exc: Exception | None = None
    for i in range(max(1, attempts)):
        try:
            return func()
        except retry_on as exc:
            last_exc = exc
            if i + 1 < attempts:
                time.sleep(delay * (i + 1))
    assert last_exc is not None
    raise last_exc
