"""从 SubHunter 的 GitHub 正式发布中检查更新。只读取元数据，不在 NAS 上执行安装。"""
from __future__ import annotations

import json
import platform
import re
import threading
import time
import urllib.request
from typing import Any

from . import __version__


REPOSITORY = "marsjimmy/SubHunter"
LATEST_API = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
RELEASES = f"https://github.com/{REPOSITORY}/releases"
CHECK_INTERVAL = 6 * 3600
RETRY_INTERVAL = 3600
MANUAL_COOLDOWN = 60
MAX_RESPONSE = 512 * 1024


def host_arch() -> str:
    return {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "arm64", "arm64": "arm64"}.get(
        platform.machine().lower(), ""
    )


def _version(tag: str) -> tuple[int, ...]:
    if not isinstance(tag, str) or not re.fullmatch(r"v?[0-9]{1,8}\.[0-9]{1,8}\.[0-9]{1,8}", tag):
        raise ValueError("版本号无效")
    return tuple(map(int, tag.removeprefix("v").split(".")))


def parse_release(data: dict[str, Any], arch: str) -> dict[str, Any]:
    if not isinstance(data, dict) or data.get("draft") is not False or data.get("prerelease") is not False:
        raise ValueError("需要正式发布版本")
    tag = data.get("tag_name")
    available = _version(tag) > _version(__version__)
    latest = tag.removeprefix("v")
    assets = data.get("assets")
    if not isinstance(assets, list):
        raise ValueError("发布附件列表无效")
    # 只允许固定仓库、当前标签及本机架构的完整文件名。缺包时不猜测其他架构。
    filename = f"SubHunter-{latest}-fnos-{arch}.fpk"
    url = f"{RELEASES}/download/{tag}/{filename}"
    package = None
    if available and arch in ("x86_64", "arm64"):
        for item in assets:
            if (isinstance(item, dict) and item.get("name") == filename and item.get("state") == "uploaded"
                    and item.get("browser_download_url") == url and type(item.get("size")) is int and item["size"] > 0):
                package = {"name": filename, "size": item["size"], "url": url}
                break
    body = data.get("body")
    notes = body.strip() if isinstance(body, str) else ""
    # 保留发布说明的更新部分，安装步骤、校验表等可从发布页查看。
    section = re.search(r"^#{1,3}[ \t]+(?:更新内容|更新日志|本次更新)[ \t]*\r?$", notes, re.M)
    if section:
        notes = re.split(r"^#{1,3}[ \t]+", notes[section.end():], maxsplit=1, flags=re.M)[0].strip()
    published = data.get("published_at")
    return {
        "latest_version": latest, "available": available, "package": package,
        "release_url": f"{RELEASES}/tag/{tag}",
        "notes": notes[:4000], "published_at": published[:32] if isinstance(published, str) else "",
    }


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch_release() -> dict[str, Any]:
    request = urllib.request.Request(LATEST_API, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": f"SubHunter/{__version__}",
    })
    # 使用独立客户端，不带字幕库的 Cookie、API Key 或媒体信息。
    with urllib.request.build_opener(_NoRedirect()).open(request, timeout=8) as response:
        if response.status != 200:
            raise ValueError("获取版本失败")
        raw = response.read(MAX_RESPONSE + 1)
    if len(raw) > MAX_RESPONSE:
        raise ValueError("发布信息过大")
    return json.loads(raw.decode("utf-8"))


class UpdateChecker:
    """同一 NAS 上的定时任务和所有 Web 页面共用一次检查及其结果。"""

    def __init__(self):
        self.arch = host_arch()
        self._lock = threading.Lock()
        self._checking = False
        self._next_auto = self._next_manual = 0.0
        self._checked_at = 0.0
        self._error = ""
        self._release: dict[str, Any] = {}

    def start_if_due(self, *, manual: bool = False) -> None:
        with self._lock:
            now = time.monotonic()
            if self._checking or now < (self._next_manual if manual else self._next_auto):
                return
            self._checking = True
            if manual:
                self._next_manual = now + MANUAL_COOLDOWN
            try:
                threading.Thread(target=self._check, name="subhunter-update", daemon=True).start()
            except RuntimeError:
                self._checking = False
                self._error = "暂时无法启动更新检查，请稍后再试"
                self._next_auto = now + RETRY_INTERVAL

    def _check(self) -> None:
        try:
            release = parse_release(fetch_release(), self.arch)
            error = ""
        except Exception:
            # 断网或限流时保留已知的版本。不暴露代理、网络异常详情，也不影响扫描线程。
            release = None
            error = "暂时无法获取更新，请检查 NAS 到 GitHub 的连接，稍后重试"
        with self._lock:
            if release is not None:
                self._release = release
            self._error = error
            self._checked_at = time.time()
            self._next_auto = time.monotonic() + (RETRY_INTERVAL if error else CHECK_INTERVAL)
            self._checking = False

    def status(self, *, details: bool = False) -> dict[str, Any]:
        # /api/stats 每 4 秒刷新，只在打开弹窗时返回完整说明。
        with self._lock:
            result = {
                "current_version": __version__, "arch": self.arch,
                "checking": self._checking, "checked_at": self._checked_at, "error": self._error,
                "available": self._release.get("available", False),
                "latest_version": self._release.get("latest_version", ""),
            }
            if details:
                result.update(self._release)
            return result
