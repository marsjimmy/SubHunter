"""应用设置与字幕库配置定义（含默认值、脱敏与校验）。"""
from __future__ import annotations

import copy
from typing import Any
from urllib.parse import urlsplit

from .db import Database
from .parser import valid_naming_template
from .util import LANG_LABELS

SETTINGS_KEY = "settings"
PROVIDERS_KEY = "providers"

VALID_LANGS = ["zh-Hans", "zh-Bi", "zh-Hant", "en", "ja", "ko", "other"]

DEFAULT_SETTINGS: dict[str, Any] = {
    "media_dirs": [],
    "auto_check_updates": True,
    "watch_enabled": True,
    "scan_enabled": True,
    "scan_interval_minutes": 360,
    "scan_on_start": True,
    "min_file_size_mb": 20,
    "exclude_keywords": ["sample", "trailer", "预告", "花絮", "特辑", "featurette", "extras"],
    "languages": ["zh-Hans", "zh-Hant", "en"],
    "prefer_bilingual": True,
    "auto_threshold": 50,
    "smart_search": True,
    "workers": 2,
    "max_attempts": 3,
    "naming": "lang",
    "naming_template": "{name}.{lang}.{ext}",
    "overwrite_existing": False,
    "convert_utf8": True,
    "stabilize_seconds": 5,
    "poll_interval_seconds": 30,
    "request_timeout": 20,
    "manual_dir": "",
    "provider_order": ["subf2m", "subtitlecat", "subhd", "opensubtitles", "subdl", "assrt", "zimuku"],
    "tmdb_api_key": "",
    "tmdb_api_base": "https://api.themoviedb.org/3",
    "log_retention": 3000,
    # 飞牛影视联动：下载字幕后通知飞牛影视刷新对应媒体库目录
    "fnos_enabled": False,
    "fnos_base_url": "http://127.0.0.1:8005",
    "fnos_username": "",
    "fnos_password": "",
    "fnos_secret": "",
    "fnos_api_key": "",
    "fnos_refresh_debounce_seconds": 15,
}

# 每个字幕库的元数据与表单字段定义
PROVIDER_SPECS: list[dict[str, Any]] = [
    {
        "id": "subf2m",
        "name": "Subf2m",
        "badge": "免登录",
        "description": "提供简中、繁中、英文等多语种字幕。",
        "homepage": "https://subf2m.co",
        "auth_hint": "",
        "supports": ["zh-Hans", "zh-Hant", "en", "ja", "ko"],
        "defaults": {"enabled": True, "base_url": "https://subf2m.co", "proxy": ""},
        "fields": [
            {"key": "base_url", "label": "站点地址", "type": "text", "placeholder": "https://subf2m.co"},
            {"key": "proxy", "label": "代理地址（可选）", "type": "text", "placeholder": "http://192.168.1.2:7890"},
        ],
    },
    {
        "id": "subtitlecat",
        "name": "SubtitleCat",
        "badge": "免登录",
        "description": "提供原版及翻译字幕，主要为 SRT 格式。",
        "homepage": "https://www.subtitlecat.com",
        "auth_hint": "",
        "supports": ["en", "zh-Hans", "zh-Hant", "ja", "ko"],
        "defaults": {"enabled": True, "base_url": "https://www.subtitlecat.com", "proxy": ""},
        "fields": [
            {"key": "base_url", "label": "站点地址", "type": "text", "placeholder": "https://www.subtitlecat.com"},
            {"key": "proxy", "label": "代理地址（可选）", "type": "text", "placeholder": "http://192.168.1.2:7890"},
        ],
    },
    {
        "id": "subhd",
        "name": "SubHD",
        "badge": "账号 / Cookie",
        "description": "可用邮箱登录，也可粘贴 Cookie。两者都填时优先使用 Cookie。",
        "homepage": "https://subhd.tv",
        "auth_hint": "使用浏览器 Cookie 时，请填写同一浏览器的 User-Agent。下载需要验证时，点「微信验证」。",
        "supports": ["zh-Hans", "zh-Hant", "zh-Bi", "en"],
        "defaults": {"enabled": True, "base_url": "https://subhd.tv", "email": "", "password": "", "cookie": "", "user_agent": "", "proxy": ""},
        "fields": [
            {"key": "email", "label": "邮箱", "type": "text", "placeholder": "name@example.com"},
            {"key": "password", "label": "密码", "type": "password", "secret": True, "placeholder": "SubHD 登录密码"},
            {"key": "cookie", "label": "Cookie（可选）", "type": "textarea", "secret": True, "placeholder": "粘贴完整的 Cookie"},
            {"key": "base_url", "label": "站点地址", "type": "text", "placeholder": "https://subhd.tv"},
            {"key": "user_agent", "label": "User-Agent", "type": "text", "placeholder": "浏览器的 User-Agent"},
            {"key": "proxy", "label": "代理地址（可选）", "type": "text", "placeholder": "http://192.168.1.2:7890"},
        ],
    },
    {
        "id": "opensubtitles",
        "required_secret": "api_key",
        "name": "OpenSubtitles",
        "badge": "API Key",
        "description": "按片名、年份或季集搜索。下载可能需要登录。",
        "homepage": "https://www.opensubtitles.com",
        "auth_hint": "在个人中心的「API 客户端」创建 API Key。",
        "supports": ["zh-Hans", "zh-Hant", "zh-Bi", "en", "ja", "ko"],
        "defaults": {
            "enabled": True, "base_url": "https://api.opensubtitles.com",
            "api_key": "", "username": "", "password": "", "proxy": "",
        },
        "fields": [
            {"key": "api_key", "label": "API Key（必填）", "type": "password", "secret": True, "placeholder": "输入 API Key"},
            {"key": "username", "label": "用户名（可选）", "type": "text", "placeholder": "用户名或邮箱"},
            {"key": "password", "label": "密码（可选）", "type": "password", "secret": True, "placeholder": "OpenSubtitles 密码"},
            {"key": "base_url", "label": "API 地址", "type": "text", "placeholder": "https://api.opensubtitles.com"},
            {"key": "proxy", "label": "代理地址（可选）", "type": "text", "placeholder": "http://192.168.1.2:7890"},
        ],
    },
    {
        "id": "subdl",
        "required_secret": "api_key",
        "name": "SubDL",
        "badge": "API Key",
        "description": "支持多语种电影和剧集字幕。",
        "homepage": "https://subdl.com",
        "auth_hint": "登录 SubDL，在 API 面板复制密钥。",
        "supports": ["zh-Hans", "zh-Hant", "en", "ja", "ko"],
        "defaults": {"enabled": True, "base_url": "https://api.subdl.com", "api_key": "", "proxy": ""},
        "fields": [
            {"key": "api_key", "label": "API Key（必填）", "type": "password", "secret": True, "placeholder": "输入 API Key"},
            {"key": "base_url", "label": "API 地址", "type": "text", "placeholder": "https://api.subdl.com"},
            {"key": "proxy", "label": "代理地址（可选）", "type": "text", "placeholder": "http://192.168.1.2:7890"},
        ],
    },
    {
        "id": "assrt",
        "required_secret": "token",
        "name": "ASSRT（伪射手）",
        "badge": "API Token",
        "description": "以中文字幕为主。",
        "homepage": "https://assrt.net",
        "auth_hint": "登录 ASSRT，在用户面板复制 API Token。",
        "supports": ["zh-Hans", "zh-Hant", "zh-Bi", "en"],
        "defaults": {"enabled": True, "base_url": "https://api.assrt.net", "token": "", "proxy": ""},
        "fields": [
            {"key": "token", "label": "API Token（必填）", "type": "password", "secret": True, "placeholder": "输入 API Token"},
            {"key": "base_url", "label": "API 地址", "type": "text", "placeholder": "https://api.assrt.net"},
            {"key": "proxy", "label": "代理地址（可选）", "type": "text", "placeholder": "http://192.168.1.2:7890"},
        ],
    },
    {
        "id": "zimuku",
        "name": "字幕库（Zimuku）",
        "badge": "试用",
        "description": "提供简中、繁中和双语字幕。默认关闭。",
        "homepage": "https://zimuku.org",
        "auth_hint": "无法访问时，请检查站点地址或更新 Cookie。",
        "supports": ["zh-Hans", "zh-Hant", "zh-Bi"],
        "defaults": {"enabled": False, "base_url": "https://zimuku.org", "cookie": "", "proxy": ""},
        "fields": [
            {"key": "base_url", "label": "站点地址", "type": "text", "placeholder": "https://zimuku.org 或 https://zmk.pw"},
            {"key": "cookie", "label": "Cookie（推荐）", "type": "textarea", "secret": True, "placeholder": "粘贴完整的 Cookie"},
            {"key": "proxy", "label": "代理地址（可选）", "type": "text", "placeholder": "http://192.168.1.2:7890"},
        ],
    },
]

PROVIDER_SPEC_BY_ID = {p["id"]: p for p in PROVIDER_SPECS}
PROVIDER_IDS = [p["id"] for p in PROVIDER_SPECS]

SECRET_KEYS = {
    f"{spec['id']}.{field['key']}"
    for spec in PROVIDER_SPECS
    for field in spec["fields"]
    if field.get("secret")
}
MASK = "••••••••"
FNOS_SIGNING_KEYS = ("fnos_secret", "fnos_api_key")
FNOS_CONNECTION_KEYS = ("fnos_base_url", "fnos_username", "fnos_password", *FNOS_SIGNING_KEYS)
PRIVATE_KEYS = ("tmdb_api_key", "fnos_password", *FNOS_SIGNING_KEYS)


def fnos_url(value: str) -> str:
    url = value.strip() or DEFAULT_SETTINGS["fnos_base_url"]
    if "://" not in url:
        url = "http://" + url
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise ValueError("请检查飞牛影视地址和端口") from None
    if (parts.scheme not in ("http", "https") or not host or parts.username is not None
            or port == 0 or parts.netloc.endswith(":") or len(url) > 300
            or any(c in url for c in ("?", "#", "\\")) or not url.isascii()
            or any(ord(c) <= 32 or ord(c) == 127 for c in url)):
        raise ValueError("请填写有效的飞牛影视地址，如 http://127.0.0.1:8005")
    return parts._replace(netloc=parts.netloc.lower(), path=parts.path.rstrip("/")).geturl()


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("1", "true", "yes", "on"):
            return True
        if v in ("0", "false", "no", "off", ""):
            return False
    return default


def _as_int(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        n = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return default
    return max(lo, min(hi, n))


def default_settings() -> dict[str, Any]:
    return copy.deepcopy(DEFAULT_SETTINGS)


def sanitize_settings(raw: dict[str, Any], base: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = default_settings()
    if base:
        cfg.update(copy.deepcopy(base))
    if not isinstance(raw, dict):
        return cfg
    if "media_dirs" in raw and isinstance(raw["media_dirs"], list):
        dirs: list[str] = []
        for item in raw["media_dirs"]:
            if isinstance(item, str):
                p = item.strip()
                if p.startswith("/") and "\x00" not in p and ".." not in p.split("/"):
                    p = p.rstrip("/") or "/"
                    if p not in dirs and p != "/":
                        dirs.append(p)
        cfg["media_dirs"] = dirs[:50]
    for key in ("auto_check_updates", "watch_enabled", "scan_enabled", "scan_on_start", "smart_search", "prefer_bilingual", "overwrite_existing", "convert_utf8", "fnos_enabled"):
        if key in raw:
            cfg[key] = _as_bool(raw[key], bool(cfg.get(key)))
    for key, lo, hi in (
        ("scan_interval_minutes", 0, 60 * 24 * 30),
        ("min_file_size_mb", 0, 100000),
        ("auto_threshold", 0, 100),
        ("workers", 1, 6),
        ("max_attempts", 1, 8),
        ("stabilize_seconds", 0, 300),
        ("poll_interval_seconds", 5, 3600),
        ("request_timeout", 5, 120),
        ("log_retention", 200, 100000),
        ("fnos_refresh_debounce_seconds", 0, 600),
    ):
        if key in raw:
            cfg[key] = _as_int(raw[key], int(cfg.get(key)), lo, hi)
    if "languages" in raw and isinstance(raw["languages"], list):
        langs = [l for l in raw["languages"] if l in VALID_LANGS]
        dedup: list[str] = []
        for l in langs:
            if l not in dedup:
                dedup.append(l)
        cfg["languages"] = dedup or ["zh-Hans", "en"]
    if "exclude_keywords" in raw:
        kws = raw["exclude_keywords"]
        if isinstance(kws, str):
            kws = [x.strip() for x in kws.replace("\n", ",").split(",")]
        if isinstance(kws, list):
            cleaned: list[str] = []
            for k in kws:
                if isinstance(k, str) and k.strip() and k.strip() not in cleaned:
                    cleaned.append(k.strip()[:50])
            cfg["exclude_keywords"] = cleaned[:100]
    if raw.get("naming") in ("lang", "same", "custom"):
        cfg["naming"] = raw["naming"]
    if isinstance(raw.get("naming_template"), str) and raw["naming_template"].strip():
        tpl = raw["naming_template"].strip()
        if "{ext}" not in tpl:
            tpl = tpl + ".{ext}"
        cfg["naming_template"] = tpl[:120]
    if isinstance(raw.get("manual_dir"), str):
        p = raw["manual_dir"].strip()
        cfg["manual_dir"] = p if p.startswith("/") and "\x00" not in p else ""
    if isinstance(raw.get("provider_order"), list):
        order = list(dict.fromkeys(p for p in raw["provider_order"] if isinstance(p, str) and p in PROVIDER_IDS))
        for p in DEFAULT_SETTINGS["provider_order"]:
            if p not in order:
                order.append(p)
        cfg["provider_order"] = order
    if isinstance(raw.get("tmdb_api_key"), str):
        cfg["tmdb_api_key"] = raw["tmdb_api_key"].strip()[:400]
    if isinstance(raw.get("tmdb_api_base"), str):
        base = raw["tmdb_api_base"].strip().rstrip("/")
        if base and not base.startswith(("http://", "https://")):
            base = "https://" + base
        cfg["tmdb_api_base"] = base[:300] or "https://api.themoviedb.org/3"
    if isinstance(raw.get("fnos_base_url"), str):
        value = raw["fnos_base_url"]
        try:
            cfg["fnos_base_url"] = fnos_url(value)
        except ValueError:
            # 旧地址错误时仍能进入设置页纠正，实际请求前须重新校验。
            cfg["fnos_base_url"] = value
    if isinstance(raw.get("fnos_username"), str):
        cfg["fnos_username"] = raw["fnos_username"].strip()[:200]
    if isinstance(raw.get("fnos_password"), str):
        cfg["fnos_password"] = raw["fnos_password"][:400]
    for key in FNOS_SIGNING_KEYS:
        if isinstance(raw.get(key), str):
            cfg[key] = raw[key].strip()[:300]
    return cfg


def load_settings(db: Database) -> dict[str, Any]:
    stored = db.get_setting(SETTINGS_KEY, {})
    return sanitize_settings(stored if isinstance(stored, dict) else {})


def merge_settings(current: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """测试和保存共用凭据合并规则。服务地址变化时禁止沿用旧密码。"""
    patch = dict(patch)
    clear = patch.get("_clear") if isinstance(patch.get("_clear"), list) else []
    if "fnos_base_url" in patch:
        if not isinstance(patch["fnos_base_url"], str):
            raise ValueError("请检查飞牛影视地址")
        patch["fnos_base_url"] = fnos_url(patch["fnos_base_url"])
    changed = patch.get("fnos_base_url", current["fnos_base_url"]) != current["fnos_base_url"]
    for key in PRIVATE_KEYS:
        value = patch.get(key)
        if key in clear:
            patch[key] = DEFAULT_SETTINGS[key]
        elif not isinstance(value, str) or value.strip() in ("", MASK):
            if changed and key == "fnos_password" and current[key]:
                raise ValueError("飞牛影视地址已更改，请重新输入密码或清除已存密码")
            if changed and key in FNOS_SIGNING_KEYS:
                patch[key] = DEFAULT_SETTINGS[key]
            else:
                patch.pop(key, None)
    if "fnos_password" in clear:
        patch["fnos_enabled"] = False
    if len(patch.get("fnos_password", "")) > 400:
        raise ValueError("飞牛影视密码不能超过 400 个字符")
    if any(len(patch.get(k, "")) > 300 for k in FNOS_SIGNING_KEYS):
        raise ValueError("签名参数不能超过 300 个字符")
    cfg = sanitize_settings(patch, current)
    if any(k in patch for k in FNOS_SIGNING_KEYS) and bool(cfg["fnos_secret"]) != bool(cfg["fnos_api_key"]):
        raise ValueError("请同时填写 Secret 和 API Key")
    return cfg


def save_settings(db: Database, patch: dict[str, Any]) -> dict[str, Any]:
    current = load_settings(db)
    merged = {**current, **patch}
    if merged.get("naming") == "custom" and ("naming" in patch or "naming_template" in patch):
        template = str(merged.get("naming_template") or "").strip()
        if "{ext}" not in template:
            template += ".{ext}"
        if not template.removesuffix(".{ext}").strip() or not valid_naming_template(template):
            raise ValueError("命名模板无效，请检查变量和后缀，勿填写路径")
    cfg = merge_settings(current, patch)
    db.set_setting(SETTINGS_KEY, cfg)
    return cfg


def default_provider_configs() -> dict[str, dict[str, Any]]:
    return {spec["id"]: copy.deepcopy(spec["defaults"]) for spec in PROVIDER_SPECS}


def load_provider_configs(db: Database, *, include_secrets: bool = True) -> dict[str, dict[str, Any]]:
    stored = db.get_setting(PROVIDERS_KEY, {})
    result = default_provider_configs()
    if isinstance(stored, dict):
        for pid, cfg in stored.items():
            if pid in result and isinstance(cfg, dict):
                for k, v in cfg.items():
                    result[pid][k] = v
    if not include_secrets:
        for pid, cfg in result.items():
            for field in PROVIDER_SPEC_BY_ID[pid]["fields"]:
                if field.get("secret"):
                    cfg[field["key"]] = MASK if cfg.get(field["key"]) else ""
    return result


def save_provider_config(db: Database, provider_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    if provider_id not in PROVIDER_SPEC_BY_ID:
        raise ValueError("未知字幕库")
    current = load_provider_configs(db, include_secrets=True)
    cfg = current[provider_id]
    spec = PROVIDER_SPEC_BY_ID[provider_id]
    secret_fields = {f["key"] for f in spec["fields"] if f.get("secret")}
    for key, val in (patch or {}).items():
        if key not in cfg and key != "enabled":
            continue
        if key == "enabled":
            cfg["enabled"] = _as_bool(val, bool(cfg.get("enabled")))
            continue
        if key in secret_fields:
            # 页面回传掩码或空字符串表示保持原值；__clear__ 表示清除
            if val in (MASK, None):
                continue
            if isinstance(val, str) and val.strip() == "":
                continue
            if val == "__clear__":
                cfg[key] = ""
                continue
            cfg[key] = str(val).strip()
        else:
            if isinstance(val, str):
                v = val.strip()
                if key in ("base_url", "proxy") and v:
                    if key == "base_url" and not v.startswith(("http://", "https://")):
                        v = "https://" + v
                    if key == "proxy" and "://" not in v:
                        v = "http://" + v
                    v = v.rstrip("/")
                cfg[key] = v[:500]
            else:
                cfg[key] = val
    # 显式清除列表
    for clear_key in patch.get("_clear", []) if isinstance(patch.get("_clear"), list) else []:
        if clear_key in secret_fields:
            cfg[clear_key] = ""
    if "base_url" in cfg and not cfg["base_url"]:
        cfg["base_url"] = spec["defaults"]["base_url"]
    current[provider_id] = cfg
    db.set_setting(PROVIDERS_KEY, current)
    return cfg


def public_provider_specs(db: Database) -> list[dict[str, Any]]:
    """返回给前端的字幕库描述（含脱敏后的配置）。"""
    configs = load_provider_configs(db, include_secrets=False)
    out = []
    for spec in PROVIDER_SPECS:
        item = copy.deepcopy(spec)
        item["config"] = configs[spec["id"]]
        # 标注哪些密钥已设置
        full = item["config"]
        item["secrets_set"] = {
            f["key"]: bool(full.get(f["key"])) for f in spec["fields"] if f.get("secret")
        }
        out.append(item)
    return out


def public_settings(db: Database | None = None) -> dict[str, Any]:
    cfg = load_settings(db) if db is not None else default_settings()
    for key in PRIVATE_KEYS:
        cfg[key] = MASK if cfg[key] else ""
    return cfg


def language_options() -> list[dict[str, str]]:
    return [{"value": k, "label": v} for k, v in LANG_LABELS.items()]
