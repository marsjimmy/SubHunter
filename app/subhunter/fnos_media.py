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

from .config import FNOS_CONNECTION_KEYS, fnos_url

FNOS_API_PREFIX = "/v/api/v1"
FNOS_APP_NAME = "trimemedia-web"
RESPONSE_LIMIT = 4 * 1024 * 1024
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
    if not isinstance(path, str) or not path.startswith("/") or "\x00" in path or ".." in path.split("/"):
        return ""
    return os.path.normpath("/" + path.lstrip("/"))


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


def _matches(directory: str, roots: list[str]) -> bool:
    return any(directory == root or directory.startswith(root.rstrip("/") + "/") for root in roots)


def directory_in_library(directory: str, lib: dict[str, Any]) -> bool:
    return _matches(normalize_dir(directory), library_dirs(lib))


def _libraries_from_response(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, dict):
        data = next((data[k] for k in ("list", "items", "data") if isinstance(data.get(k), list)), None)
    if not isinstance(data, list) or not all(isinstance(lib, dict) for lib in data):
        raise FnMediaError("飞牛影视返回的媒体库列表无效")
    return data


def _library_info(client: FnMediaClient) -> list[dict[str, Any]]:
    return [{
        "guid": str(lib.get("guid") or lib.get("id") or ""),
        "name": str(lib.get("name") or lib.get("title") or "未命名媒体库"),
        "dirs": library_dirs(lib),
    } for lib in client.list_libraries()]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class FnMediaClient:
    """飞牛影视私有 API 的最小客户端。"""

    def __init__(self, cfg: dict[str, Any], timeout: float = DEFAULT_TIMEOUT):
        self.base_url = fnos_url(cfg.get("fnos_base_url") or "")
        self.username = str(cfg.get("fnos_username") or "").strip()
        self.password = str(cfg.get("fnos_password") or "")
        self.secret = str(cfg.get("fnos_secret") or "").strip()
        self.api_key = str(cfg.get("fnos_api_key") or "").strip()
        if bool(self.secret) != bool(self.api_key):
            raise FnMediaError("请同时填写 Secret 和 API Key")
        self.timeout = timeout
        self.token = ""
        # 本机地址不走系统代理，避免 NAS 上代理变量导致 127.0.0.1 无法访问
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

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
        }
        if self.secret and self.api_key:
            headers["authx"] = build_authx(
                method_up, path, params=params, body_text=body_text,
                secret=self.secret, api_key=self.api_key,
            )
        if auth and self.token:
            headers["Authorization"] = self.token
        req = urllib.request.Request(url, data=data, headers=headers, method=method_up)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read(RESPONSE_LIMIT + 1)
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code != 401 or not auth:
                if exc.code in (401, 403) and not self.secret:
                    raise FnMediaError("请检查账号密码及影视服务是否要求签名", exc.code) from exc
                raise FnMediaError(f"飞牛影视返回 HTTP {exc.code}", exc.code) from exc
            parsed = {"code": -2}
        except TimeoutError as exc:
            raise FnMediaError("连接飞牛影视超时") from exc
        except OSError as exc:
            raise FnMediaError("无法连接飞牛影视，请检查地址和端口") from exc
        else:
            if len(raw) > RESPONSE_LIMIT:
                raise FnMediaError("飞牛影视响应过大")
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except ValueError as exc:
                raise FnMediaError("飞牛影视响应无效，请检查服务地址") from exc
        if not isinstance(parsed, dict):
            raise FnMediaError("飞牛影视返回格式异常")
        code = parsed.get("code")
        if isinstance(code, str) and len(code) <= 12:
            try:
                code = int(code)
            except ValueError:
                pass
        if type(code) is not int:
            raise FnMediaError("飞牛影视未返回有效状态码")
        if code == -2 and auth:
            self.token = ""
            if _auth_retried:
                raise FnMediaError("飞牛影视认证失败，请检查账号和密码", code)
            self.login()
            return self._raw_request(method_up, path, params=params, body=body, _auth_retried=True)
        if code:
            message = str(parsed.get("msg") or parsed.get("message") or "").strip().lower()
            if code == -3 and message in ("目录参数无效", "不支持 dir_list", "unsupported dir_list", "invalid dir_list"):
                raise FnMediaError("目录参数无效", code)
            if any(word in message for word in ("authx", "签名", "signature")):
                raise FnMediaError("请检查飞牛影视的签名参数", code)
            reason = "飞牛影视接口错误" if auth else "登录失败，请检查账号和密码"
            raise FnMediaError(f"{reason}（{code}）", code)
        return parsed.get("data")

    def login(self) -> str:
        if not self.username or not self.password:
            raise FnMediaError("请填写飞牛影视管理员账号和密码")
        body = {"username": self.username, "password": self.password, "app_name": FNOS_APP_NAME}
        data = self._raw_request("POST", FNOS_API_PREFIX + "/login", body=body, auth=False)
        token = (data.get("token") or data.get("access_token")) if isinstance(data, dict) else data
        if not isinstance(token, str) or not token.strip() or not token.isascii() or not token.isprintable():
            raise FnMediaError("飞牛影视未返回有效登录凭据")
        self.token = token
        return token

    def list_libraries(self) -> list[dict[str, Any]]:
        if not self.token:
            self.login()
        data = self._raw_request("GET", FNOS_API_PREFIX + "/mdb/list")
        return _libraries_from_response(data)

    def scan_library(self, guid: str, dirs: list[str] | None = None) -> dict[str, Any]:
        if not guid.strip() or guid in (".", ".."):
            raise FnMediaError("媒体库 ID 无效")
        if dirs is not None and (not dirs or not all(normalize_dir(d) for d in dirs)):
            raise FnMediaError("刷新目录无效")
        if not self.token:
            self.login()
        path = FNOS_API_PREFIX + "/mdb/scan/" + urllib.parse.quote(guid, safe="")
        body = {"dir_list": list(dirs)} if dirs is not None else {}
        try:
            self._raw_request("POST", path, body=body)
        except FnMediaError as exc:
            # -14：已有扫描任务在运行，字幕已在目录中，无需重复触发
            if exc.code == -14:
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
        self._client_factory = client_factory or FnMediaClient
        self._lock = threading.RLock()
        self._pending: set[str] = set()
        self._timer: threading.Timer | None = None
        self._stopped = False
        self._flush_lock = threading.Lock()
        self._client: FnMediaClient | None = None
        self._key: tuple | None = None
        self._warned = False

    def _log(self, level: str, message: str, detail: str = "") -> None:
        if self._log_fn is not None:
            try:
                self._log_fn(level, message, detail)
            except Exception:
                pass

    def _reset(self) -> None:
        if self._timer:
            self._timer.cancel()
        self._timer = self._client = self._key = None
        self._pending.clear()
        self._warned = False

    def _sync(self) -> dict[str, Any]:
        cfg = self._settings()
        key = tuple(cfg.get(k) for k in FNOS_CONNECTION_KEYS) if cfg.get("fnos_enabled") else None
        if self._key != key:
            self._reset()
            self._key = key
        return cfg

    def reload(self) -> None:
        with self._lock:
            if not self._stopped:
                self._sync()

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
            libraries = _library_info(client)
        except FnMediaError as exc:
            return {"ok": False, "message": exc.message}
        except Exception:
            return {"ok": False, "message": "连接失败，请检查飞牛影视设置"}
        if libraries:
            names = "、".join(x["name"] for x in libraries[:6])
            suffix = " 等" if len(libraries) > 6 else ""
            message = f"连接成功，找到 {len(libraries)} 个媒体库：{names}{suffix}"
        else:
            message = "连接成功，但飞牛影视没有返回任何媒体库"
        return {"ok": True, "message": message, "libraries": libraries}

    def notify(self, media_path: str) -> None:
        """从首个下载开始计时，持续下载也能按时刷新。"""
        directory = normalize_dir(os.path.dirname(media_path))
        if not directory or not os.path.isdir(directory):
            return
        with self._lock:
            if self._stopped:
                return
            cfg = self._sync()
            if not cfg.get("fnos_enabled"):
                return
            if not self._credentials_ready(cfg):
                if not self._warned:
                    self._warned = True
                    self._log("warn", "请填写飞牛影视账号和密码")
                return
            self._pending.add(directory)
            if self._timer is None:
                delay = max(0.05, float(cfg.get("fnos_refresh_debounce_seconds", 15)))
                self._timer = threading.Timer(delay, self._flush_from_timer)
                self._timer.daemon = True
                self._timer.start()

    def _flush_from_timer(self) -> None:
        self._drain(threading.current_thread())

    def flush_now(self) -> None:
        self._drain(None)

    def _drain(self, timer: threading.Thread | None) -> None:
        # 串行使用会话，网络等待期间仍可接收下一批目录或停用联动。
        with self._flush_lock:
            try:
                with self._lock:
                    if self._stopped or (timer is not None and timer is not self._timer):
                        return
                    if self._timer:
                        self._timer.cancel()
                        self._timer = None
                    cfg = self._sync()
                    if not self._pending:
                        return
                    dirs = sorted(self._pending)
                    self._pending.clear()
                    if self._client is None:
                        self._client = self._client_factory(cfg)
                    client = self._client
                self._flush_dirs(client, dirs)
            except FnMediaError as exc:
                self._log("warn", f"飞牛影视刷新失败：{exc.message}")
            except Exception:
                self._log("warn", "飞牛影视刷新失败，请检查联动设置")

    def _active(self, client: FnMediaClient) -> bool:
        with self._lock:
            return self._client is client and not self._stopped

    def _flush_dirs(self, client: FnMediaClient, dirs: list[str]) -> None:
        libraries = _library_info(client)
        grouped: dict[str, set[str]] = {}
        names: dict[str, str] = {}
        unmatched = set(dirs)
        for lib in libraries:
            guid = lib["guid"]
            if not guid:
                continue
            matched = {d for d in dirs if _matches(d, lib["dirs"])}
            if matched:
                grouped.setdefault(guid, set()).update(matched)
                names[guid] = lib["name"]
                unmatched -= matched
        if unmatched:
            self._log("warn", "飞牛影视未找到覆盖目录的媒体库：" + "、".join(sorted(unmatched)[:3]))
        for guid, paths in grouped.items():
            if not self._active(client):
                return
            name = names[guid]
            fallback = False
            try:
                try:
                    result = client.scan_library(guid, sorted(paths))
                except FnMediaError as exc:
                    if exc.code != -3 or exc.message != "目录参数无效":
                        raise
                    if not self._active(client):
                        return
                    fallback = True
                    result = client.scan_library(guid, None)
            except FnMediaError as exc:
                self._log("warn", f"刷新「{name}」失败：{exc.message}")
                if exc.code in (-2, 401):
                    return
                continue
            if result.get("already_running"):
                self._log("info", f"飞牛影视正在扫描「{name}」")
            elif fallback:
                self._log("info", f"已通知飞牛影视刷新整个媒体库「{name}」")
            else:
                self._log("info", f"已通知飞牛影视刷新「{name}」的 {len(paths)} 个目录",
                          "、".join(sorted(paths)[:3]))

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            self._reset()
