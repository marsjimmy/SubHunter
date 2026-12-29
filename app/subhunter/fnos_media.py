"""飞牛影视（trim.media）联动：下载字幕后通知影视刷新对应媒体库目录。

只使用飞牛影视自身对外提供的私有 HTTP API（登录、媒体库列表、按目录刷新扫描），
不修改影视数据库，也不接管影视内部 socket。所有失败只记录日志，不影响字幕下载结果。
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

FNOS_API_PREFIX = "/v/api/v1"
FNOS_APP_NAME = "trimemedia-web"
DEFAULT_BASE_URL = "http://127.0.0.1:8005"
DEFAULT_SECRET = "NDzZTVxnRKP8Z0jXg1VAMonaG8akvh"
DEFAULT_API_KEY = "16CCEB3D-AB42-077D-36A1-F355324E4237"
DEFAULT_TIMEOUT = 10.0


class FnMediaError(Exception):
    """飞牛影视接口调用失败。"""

    def __init__(self, message: str, code: Any = None):
        super().__init__(message)
        self.message = message
        self.code = code


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def _canonical_query(params: dict[str, Any] | None) -> str:
    """按飞牛影视前端规则生成查询串：key 排序，空格编码为 %20。"""
    if not params:
        return ""
    parts: list[str] = []
    for key in sorted(params.keys()):
        value = params[key]
        if value is None:
            continue
        if isinstance(value, bool):
            value = "true" if value else "false"
        encoded = urllib.parse.quote_plus(str(value)).replace("+", "%20")
        parts.append(f"{urllib.parse.quote_plus(str(key))}={encoded}")
    return "&".join(parts)


def build_authx(
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    body_text: str = "",
    secret: str = "",
    api_key: str = "",
    nonce: str | None = None,
    timestamp: str | None = None,
) -> str:
    """生成飞牛影视请求头 authx。

    GET 对排序后的查询串（解码后）取 MD5；POST 对实际发送的 JSON 原始文本取 MD5。
    """
    nonce = nonce or str(random.randint(100000, 999999))
    timestamp = timestamp or str(int(time.time() * 1000))
    if method.upper() == "GET":
        canonical = _canonical_query(params)
        digest_source = urllib.parse.unquote(canonical)
        payload_hash = _md5(digest_source)
    else:
        payload_hash = _md5(body_text)
    sign = _md5("_".join([secret, path, nonce, timestamp, payload_hash, api_key]))
    return f"nonce={nonce}&timestamp={timestamp}&sign={sign}"


def normalize_dir(path: str) -> str:
    try:
        value = os.path.normpath(str(path or "").strip())
    except Exception:
        return ""
    if not value or value == ".":
        return ""
    return value.rstrip("/") or "/"


def library_dirs(lib: dict[str, Any]) -> list[str]:
    """兼容不同影视版本媒体库目录字段结构。"""
    raw = lib.get("dir_list")
    if raw is None:
        raw = lib.get("dirs") or lib.get("path_list") or []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    dirs: list[str] = []
    for item in raw:
        value = ""
        if isinstance(item, str):
            value = item
        elif isinstance(item, dict):
            for key in ("path", "dir", "dir_path", "name"):
                if isinstance(item.get(key), str) and item.get(key):
                    value = item[key]
                    break
        norm = normalize_dir(value)
        if norm and norm not in dirs:
            dirs.append(norm)
    return dirs


def directory_in_library(directory: str, lib: dict[str, Any]) -> bool:
    norm = normalize_dir(directory)
    if not norm:
        return False
    for root in library_dirs(lib):
        if norm == root or norm.startswith(root.rstrip("/") + "/"):
            return True
    return False


def _libraries_from_response(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for key in ("list", "items", "data"):
            value = data.get(key)
            if isinstance(value, list):
                return [x for x in value if isinstance(x, dict)]
    return []


class FnMediaClient:
    """飞牛影视私有 API 的最小客户端。"""

    def __init__(self, cfg: dict[str, Any], timeout: float = DEFAULT_TIMEOUT):
        self.base_url = str(cfg.get("fnos_base_url") or DEFAULT_BASE_URL).strip().rstrip("/")
        if not self.base_url.startswith(("http://", "https://")):
            self.base_url = "http://" + self.base_url
        self.username = str(cfg.get("fnos_username") or "").strip()
        self.password = str(cfg.get("fnos_password") or "")
        self.secret = str(cfg.get("fnos_secret") or DEFAULT_SECRET).strip() or DEFAULT_SECRET
        self.api_key = str(cfg.get("fnos_api_key") or DEFAULT_API_KEY).strip() or DEFAULT_API_KEY
        self.timeout = timeout
        self.token = ""
        # 本机地址不走系统代理，避免 NAS 上代理变量导致 127.0.0.1 无法访问
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _raw_request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        auth: bool = True,
        _auth_retried: bool = False,
    ) -> Any:
        method_up = method.upper()
        body_text = ""
        url = self.base_url + path
        if method_up == "GET":
            query = _canonical_query(params)
            if query:
                url += "?" + query
            data = None
        else:
            body_text = json.dumps(body if body is not None else {}, separators=(",", ":"), ensure_ascii=False)
            data = body_text.encode("utf-8")
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "authx": build_authx(
                method_up, path, params=params, body_text=body_text,
                secret=self.secret, api_key=self.api_key,
            ),
        }
        if auth and self.token:
            headers["Authorization"] = self.token
        req = urllib.request.Request(url, data=data, headers=headers, method=method_up)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            raise FnMediaError(f"飞牛影视接口返回 HTTP {exc.code}" + (f"：{detail}" if detail else "")) from exc
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            raise FnMediaError(f"无法连接飞牛影视服务（{self.base_url}）：{reason}") from exc
        except TimeoutError as exc:
            raise FnMediaError(f"连接飞牛影视超时（{self.base_url}）") from exc
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise FnMediaError("飞牛影视返回了无法解析的内容") from exc
        if not isinstance(parsed, dict):
            raise FnMediaError("飞牛影视返回格式异常")
        code = parsed.get("code")
        if isinstance(code, str) and code.strip() in ("0", "-2"):
            code = int(code.strip())
        if code == -2 and auth:
            # 登录态失效时重新登录并仅重试一次，避免接口持续返回 -2 时无限递归
            if _auth_retried:
                raise FnMediaError("飞牛影视认证失败，请检查管理员账号和密码", code=code)
            self.token = ""
            self.login()
            return self._raw_request(
                method_up, path, params=params, body=body, auth=auth, _auth_retried=True,
            )
        if code not in (0, None):
            message = parsed.get("msg") or parsed.get("message") or f"接口错误 code={code}"
            raise FnMediaError(str(message), code=code)
        return parsed.get("data", {})

    def login(self) -> str:
        if not self.username or not self.password:
            raise FnMediaError("请填写飞牛影视管理员账号和密码")
        body = {"username": self.username, "password": self.password, "app_name": FNOS_APP_NAME}
        data = self._raw_request("POST", FNOS_API_PREFIX + "/login", body=body, auth=False)
        token = ""
        if isinstance(data, dict):
            token = str(data.get("token") or data.get("access_token") or "")
        elif isinstance(data, str):
            token = data
        if not token:
            raise FnMediaError("飞牛影视登录成功但未返回 token，请确认账号密码或影视版本")
        self.token = token
        return token

    def list_libraries(self) -> list[dict[str, Any]]:
        if not self.token:
            self.login()
        data = self._raw_request("GET", FNOS_API_PREFIX + "/mdb/list")
        return _libraries_from_response(data)

    def scan_library(self, guid: str, dirs: list[str] | None = None) -> dict[str, Any]:
        if not self.token:
            self.login()
        path = FNOS_API_PREFIX + "/mdb/scan/" + urllib.parse.quote(str(guid), safe="")
        body: dict[str, Any] = {"dir_list": list(dirs)} if dirs else {}
        try:
            self._raw_request("POST", path, body=body)
        except FnMediaError as exc:
            # -14：已有扫描任务在运行，字幕已在目录中，无需重复触发
            if exc.code == -14 or "-14" in str(exc.code or ""):
                return {"already_running": True}
            raise
        return {"already_running": False}


class FnMediaLinker:
    """负责合并刷新请求，在后台线程通知飞牛影视刷新对应媒体库目录。"""

    def __init__(
        self,
        settings_getter: Callable[[], dict[str, Any]],
        log_fn: Callable[[str, str, str], None] | None = None,
        client_factory: Callable[[dict[str, Any]], FnMediaClient] | None = None,
    ):
        self._settings = settings_getter
        self._log_fn = log_fn
        self._client_factory = client_factory or (lambda cfg: FnMediaClient(cfg))
        self._lock = threading.RLock()
        self._pending: set[str] = set()
        self._timer: threading.Timer | None = None
        self._stopped = False
        self._warned: set[str] = set()

    def _log(self, level: str, message: str, detail: str = "") -> None:
        if self._log_fn is not None:
            try:
                self._log_fn(level, message, detail)
            except Exception:
                pass

    def _warn_once(self, key: str, message: str) -> None:
        with self._lock:
            if key in self._warned:
                return
            self._warned.add(key)
        self._log("warn", message)

    @staticmethod
    def _credentials_ready(cfg: dict[str, Any]) -> bool:
        return bool(str(cfg.get("fnos_username") or "").strip() and str(cfg.get("fnos_password") or ""))

    def test_connection(self, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        cfg = cfg or self._settings()
        if not self._credentials_ready(cfg):
            return {"ok": False, "message": "请先填写飞牛影视管理员账号和密码"}
        try:
            client = self._client_factory(cfg)
            client.login()
            libs = client.list_libraries()
        except FnMediaError as exc:
            return {"ok": False, "message": exc.message}
        except Exception as exc:
            return {"ok": False, "message": f"测试连接失败：{exc}"}
        libraries: list[dict[str, Any]] = []
        for lib in libs:
            libraries.append({
                "guid": str(lib.get("guid") or lib.get("id") or ""),
                "name": str(lib.get("name") or lib.get("title") or "未命名媒体库"),
                "dirs": library_dirs(lib),
            })
        if libraries:
            names = "、".join(x["name"] for x in libraries[:6])
            suffix = " 等" if len(libraries) > 6 else ""
            message = f"连接成功，找到 {len(libraries)} 个媒体库：{names}{suffix}"
        else:
            message = "连接成功，但飞牛影视没有返回任何媒体库"
        return {"ok": True, "message": message, "libraries": libraries}

    def notify(self, media_path: str) -> None:
        """字幕文件写入成功后调用；按目录合并、防抖后刷新。"""
        cfg = self._settings()
        if not cfg.get("fnos_enabled"):
            return
        if not self._credentials_ready(cfg):
            self._warn_once("missing_credentials", "飞牛影视联动已开启，但未填写管理员账号或密码")
            return
        if not media_path:
            return
        directory = normalize_dir(os.path.dirname(os.path.abspath(media_path)))
        if not directory or not os.path.isdir(directory):
            return
        try:
            delay = max(0, int(cfg.get("fnos_refresh_debounce_seconds", 15)))
        except (TypeError, ValueError):
            delay = 15
        with self._lock:
            if self._stopped:
                return
            self._pending.add(directory)
            if self._timer is not None:
                try:
                    self._timer.cancel()
                except Exception:
                    pass
            self._timer = threading.Timer(max(0.05, float(delay)), self._flush_from_timer)
            self._timer.daemon = True
            self._timer.start()

    def _flush_from_timer(self) -> None:
        with self._lock:
            self._timer = None
            if self._stopped or not self._pending:
                return
            dirs = sorted(self._pending)
            self._pending.clear()
        if dirs:
            try:
                self._flush_dirs(dirs)
            except Exception as exc:
                self._log("warn", f"飞牛影视联动刷新异常：{exc}")

    def flush_now(self) -> None:
        """立即刷新所有等待中的目录（主要用于测试或退出前）。"""
        with self._lock:
            if self._timer is not None:
                try:
                    self._timer.cancel()
                except Exception:
                    pass
                self._timer = None
            dirs = sorted(self._pending)
            self._pending.clear()
        if dirs:
            try:
                self._flush_dirs(dirs)
            except Exception as exc:
                self._log("warn", f"飞牛影视联动刷新异常：{exc}")

    def _flush_dirs(self, dirs: list[str]) -> None:
        if not dirs:
            return
        cfg = self._settings()
        if not cfg.get("fnos_enabled"):
            return
        if not self._credentials_ready(cfg):
            self._warn_once("missing_credentials", "飞牛影视联动已开启，但未填写管理员账号或密码")
            return
        try:
            client = self._client_factory(cfg)
            client.login()
            libs = client.list_libraries()
        except Exception as exc:
            message = exc.message if isinstance(exc, FnMediaError) else str(exc)
            self._log("warn", f"飞牛影视联动刷新失败：{message}")
            return
        grouped: dict[str, dict[str, Any]] = {}
        for directory in dirs:
            matched = [lib for lib in libs if directory_in_library(directory, lib)]
            if not matched:
                self._warn_once(f"unmatched:{directory}", f"飞牛影视联动：未找到覆盖目录 {directory} 的媒体库")
                continue
            for lib in matched:
                guid = str(lib.get("guid") or lib.get("id") or "")
                if not guid:
                    continue
                entry = grouped.setdefault(guid, {
                    "name": str(lib.get("name") or lib.get("title") or "未命名媒体库"),
                    "dirs": [],
                })
                if directory not in entry["dirs"]:
                    entry["dirs"].append(directory)
        for guid, entry in grouped.items():
            fallback = False
            try:
                try:
                    result = client.scan_library(guid, entry["dirs"])
                except FnMediaError as exc:
                    # 某些影视版本不接受 dir_list，业务错误时退回整库刷新
                    if exc.code is None:
                        raise
                    fallback = True
                    result = client.scan_library(guid, None)
            except Exception as exc:
                message = exc.message if isinstance(exc, FnMediaError) else str(exc)
                self._log("warn", f"飞牛影视联动：刷新媒体库「{entry['name']}」失败：{message}")
                continue
            if result.get("already_running"):
                self._log("info", f"飞牛影视正在扫描媒体库「{entry['name']}」，已跳过重复触发")
            elif fallback:
                self._log("info", f"已通知飞牛影视刷新整个媒体库「{entry['name']}」")
            else:
                dirs_text = "、".join(entry["dirs"][:3])
                if len(entry["dirs"]) > 3:
                    dirs_text += " 等"
                self._log("info", f"已通知飞牛影视刷新媒体库「{entry['name']}」：{dirs_text}")

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            if self._timer is not None:
                try:
                    self._timer.cancel()
                except Exception:
                    pass
                self._timer = None
            self._pending.clear()
