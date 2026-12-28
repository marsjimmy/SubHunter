"""飞牛 NAS（fnOS）集成：查询应用被授权访问的共享文件夹、目录浏览与权限检查。"""
from __future__ import annotations

import http.client
import json
import os
import re
import secrets
import socket
import threading
import time
from pathlib import Path
from typing import Any

from . import APP_ID

_AUTH_LOCK = threading.Lock()
_AUTH_CACHE: dict[str, Any] = {"expires": 0.0, "paths": [], "source": "none"}

_SENSITIVE_PREFIXES = ("/proc", "/sys", "/dev", "/etc", "/root", "/boot", "/run", "/var/run", "/var/lib", "/usr", "/bin", "/sbin", "/lib")


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float = 2.5):
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


def _trim_api_socket() -> Path:
    return Path(os.environ.get("SUBHUNTER_TRIM_API_SOCKET") or "/var/run/trim_open_gateway_apiscope.socket")


def _trim_api_token() -> str:
    return (os.environ.get("TRIM_API_TOKEN") or "").strip()


def _split_paths(text: str) -> list[str]:
    if not text:
        return []
    return [p.strip() for p in re.split(r"[\n;,]+", text) if p.strip()]


def _fnos_shared_folders_from_api() -> list[str] | None:
    """向飞牛开放 API 查询当前应用被授权访问的共享文件夹；不可用或失败时返回 None。"""
    token = _trim_api_token()
    sock_path = _trim_api_socket()
    if not token:
        return None
    try:
        if not sock_path.exists():
            return None
    except OSError:
        return None
    payload = {
        "reqId": secrets.token_hex(8),
        "req": "trim.file.getSharedAccessibleFolders",
        "appName": APP_ID,
        "data": {},
    }
    body = json.dumps(payload).encode("utf-8")
    conn = _UnixHTTPConnection(str(sock_path), timeout=2.5)
    try:
        conn.request("POST", "/api/v1/trimapp", body=body, headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + token,
            "Connection": "close",
        })
        resp = conn.getresponse()
        raw = resp.read(2_000_000)
        if resp.status != 200:
            return None
        data = json.loads(raw.decode("utf-8", "replace"))
        if not isinstance(data, dict) or data.get("code") != 0:
            return None
        inner = data.get("data")
        if isinstance(inner, dict) and isinstance(inner.get("paths"), list):
            return [str(item).strip() for item in inner["paths"] if isinstance(item, str) and str(item).strip()]
        return []
    except Exception:
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _settings_conf_paths() -> list[str]:
    """兼容旧版飞牛：从应用 settings.conf 中提取已授权文件夹路径。"""
    candidates: list[Path] = []
    etc = (os.environ.get("TRIM_PKGETC") or "").strip()
    if etc:
        candidates.append(Path(etc) / "settings.conf")
    appdest = (os.environ.get("TRIM_APPDEST") or "").strip()
    if appdest:
        candidates.append(Path(appdest).parent / "etc" / "settings.conf")
    appname = (os.environ.get("TRIM_APPNAME") or APP_ID).strip() or APP_ID
    candidates.append(Path("/var/apps") / appname / "etc" / "settings.conf")
    out: list[str] = []
    for path in candidates:
        try:
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name, value = line.split("=", 1)
            if not re.search(r"path|dir|auth|access|folder|data", name, re.I):
                continue
            for match in re.finditer(r"(/(?:[^\s,;:'\"\[\]{}]+))", value):
                raw = match.group(1).rstrip("/")
                if not raw.startswith(("/vol", "/mnt/", "/media/", "/home/", "/srv/")):
                    continue
                if "/@" in raw or raw in out:
                    continue
                out.append(raw)
    return out


def shared_folders(force: bool = True) -> tuple[list[str], str, str]:
    """返回 (飞牛已授权共享文件夹路径列表, 来源, 诊断信息)。"""
    now = time.time()
    if not force:
        with _AUTH_LOCK:
            if now < float(_AUTH_CACHE.get("expires") or 0):
                return list(_AUTH_CACHE["paths"]), _AUTH_CACHE["source"], "cached"
    note = ""
    api_paths = _fnos_shared_folders_from_api()
    source = ""
    paths: list[str] = []
    if api_paths is not None:
        paths.extend(api_paths)
        if api_paths:
            source = "api"
        else:
            note = "飞牛开放 API 返回空列表（应用尚未在「应用中心 → 权限/文件夹授权」中授权任何共享文件夹）"
    else:
        if _trim_api_token():
            note = "无法连接飞牛开放 API（仅飞牛 NAS 安装环境可用）"
        else:
            note = "未检测到飞牛开放 API 环境变量（仅飞牛 NAS 安装环境可用）"
    env_paths = _split_paths(os.environ.get("TRIM_DATA_ACCESSIBLE_PATHS") or "")
    if not env_paths:
        env_paths = _split_paths(os.environ.get("TRIM_DATA_SHARE_PATHS") or "")
    if env_paths:
        paths.extend(env_paths)
        source = (source + "+env") if source else "env"
    if not paths:
        conf_paths = _settings_conf_paths()
        if conf_paths:
            paths.extend(conf_paths)
            source = "settings.conf"
    dedup: list[str] = []
    seen: set[str] = set()
    for item in paths:
        item = item.strip().rstrip("/") or "/"
        if item != "/" and item not in seen:
            seen.add(item)
            dedup.append(item)
    with _AUTH_LOCK:
        _AUTH_CACHE.update({"expires": now + 10.0, "paths": dedup, "source": source or "none"})
    return dedup, source or "none", note


def is_fnos_runtime() -> bool:
    """是否运行在飞牛 fnOS 应用包环境中（由 fnOS 注入 TRIM_* 环境变量）。"""
    return any((os.environ.get(k) or "").strip() for k in (
        "TRIM_APPDEST", "TRIM_PKGVAR", "TRIM_APPNAME", "TRIM_API_TOKEN", "TRIM_SERVICE_PORT",
    ))


def app_username() -> str:
    """应用专用账号名（优先读取 fnOS 注入的 TRIM_USERNAME）。"""
    return (os.environ.get("TRIM_USERNAME") or "subhunter").strip() or "subhunter"


def path_in_roots(path: str, roots: list[str]) -> bool:
    norm = os.path.normpath(path)
    return any(norm == r or norm.startswith(r.rstrip("/") + "/") for r in roots)


def allowed_roots() -> tuple[list[str], str, str]:
    roots, source, note = shared_folders(force=False)
    if roots:
        return roots, source, note
    if is_fnos_runtime():
        # 严格遵循飞牛权限模型：未获得用户授权时，不罗列任何用户目录
        tip = "尚未在飞牛「应用设置 → 文件夹授权」中授权任何文件夹"
        return [], "none", f"{tip}（{note}）" if note else tip
    # 仅本地开发/命令行调试（无 TRIM_* 环境变量）时提供可选目录，便于开发测试
    fallback = []
    for vol in ("/vol1", "/vol2", "/vol3", "/vol4", "/vol5", "/vol6"):
        if os.path.isdir(vol):
            fallback.append(vol)
    for p in ("/mnt", "/media", "/home", "/srv", "/tmp"):
        if os.path.isdir(p) and p not in fallback:
            fallback.append(p)
    return fallback, "fallback", note


def _is_sensitive(path: str) -> bool:
    norm = os.path.normpath(path)
    for prefix in _SENSITIVE_PREFIXES:
        if norm == prefix or norm.startswith(prefix + "/"):
            return True
    return False


def fs_list(path: str) -> dict[str, Any]:
    roots, source, note = allowed_roots()
    path = (path or "").strip()
    if not path:
        entries = []
        for r in roots:
            exists = os.path.isdir(r)
            entries.append({
                "name": os.path.basename(r) or r, "path": r, "type": "dir",
                "exists": exists, "readable": exists and os.access(r, os.R_OK | os.X_OK),
                "writable": exists and os.access(r, os.W_OK),
            })
        return {"path": "", "parent": "", "roots": roots, "source": source, "note": note, "entries": entries}
    if not path.startswith("/"):
        raise ValueError("路径必须是绝对路径")
    norm = os.path.normpath(path)
    if "\x00" in norm or _is_sensitive(norm):
        raise ValueError("不允许访问该目录")
    if not any(norm == r or norm.startswith(r.rstrip("/") + "/") for r in roots):
        if is_fnos_runtime() and not roots:
            raise ValueError("尚未在飞牛「应用设置 → 文件夹授权」中授权任何文件夹，请授权后再选择目录")
        raise ValueError("该目录不在飞牛已授权的共享文件夹范围内：" + (note or "请在飞牛应用中心为本应用授权媒体文件夹，或把上级目录加入授权"))
    if not os.path.isdir(norm):
        raise ValueError("目录不存在")
    if not os.access(norm, os.R_OK | os.X_OK):
        raise ValueError("应用没有读取该目录的权限")
    entries: list[dict[str, Any]] = []
    try:
        with os.scandir(norm) as it:
            for entry in it:
                if entry.name.startswith("."):
                    continue
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                if entry.name in ("@eaDir", "#recycle", "$RECYCLE.BIN", "lost+found", "__MACOSX"):
                    continue
                sub = entry.path
                entries.append({
                    "name": entry.name, "path": sub, "type": "dir",
                    "readable": os.access(sub, os.R_OK | os.X_OK),
                    "writable": os.access(sub, os.W_OK),
                })
    except OSError as exc:
        raise ValueError(f"读取目录失败：{exc}") from exc
    entries.sort(key=lambda e: e["name"].lower())
    parent = os.path.dirname(norm)
    if not any(parent == r or parent.startswith(r.rstrip("/") + "/") for r in roots):
        parent = ""
    return {"path": norm, "parent": parent, "roots": roots, "source": source, "note": note, "entries": entries[:800]}


def fs_check(path: str) -> dict[str, Any]:
    p = (path or "").strip()
    result: dict[str, Any] = {"path": p, "exists": False, "is_dir": False, "readable": False, "writable": False, "message": ""}
    if not p.startswith("/"):
        result["message"] = "请输入绝对路径"
        return result
    norm = os.path.normpath(p)
    result["path"] = norm
    if _is_sensitive(norm):
        result["message"] = "不允许访问系统敏感目录"
        return result
    if is_fnos_runtime():
        roots, _source, note = allowed_roots()
        if not path_in_roots(norm, roots):
            result["message"] = "目录未在飞牛授权范围内，请先在飞牛「应用设置 → 文件夹授权」中授权该文件夹" + (f"（{note}）" if note else "")
            return result
    if not os.path.exists(norm):
        result["message"] = "目录不存在"
        return result
    result["exists"] = True
    if not os.path.isdir(norm):
        result["message"] = "不是文件夹"
        return result
    result["is_dir"] = True
    result["readable"] = os.access(norm, os.R_OK | os.X_OK)
    result["writable"] = os.access(norm, os.W_OK)
    user = app_username()
    if not result["readable"]:
        result["message"] = f"应用没有读取权限，可在 NAS SSH 执行：sudo setfacl -R -m u:{user}:rX <目录>"
    elif not result["writable"]:
        result["message"] = f"目录可读但不可写（下载字幕需要写权限）：sudo setfacl -R -m u:{user}:rwX <目录>"
    else:
        result["message"] = "目录可访问"
    return result


def fs_mkdir(path: str) -> dict[str, Any]:
    roots, _source, note = allowed_roots()
    p = (path or "").strip()
    if not p.startswith("/"):
        raise ValueError("路径必须是绝对路径")
    norm = os.path.normpath(p)
    if _is_sensitive(norm):
        raise ValueError("不允许在该目录创建文件夹")
    if not any(norm == r or norm.startswith(r.rstrip("/") + "/") for r in roots):
        raise ValueError("该目录不在飞牛已授权的共享文件夹范围内" + (f"（{note}）" if note else ""))
    try:
        os.makedirs(norm, exist_ok=True)
    except OSError as exc:
        raise ValueError(f"创建文件夹失败：{exc}") from exc
    return {"ok": True, "path": norm}