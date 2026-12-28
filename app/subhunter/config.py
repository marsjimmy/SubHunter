"""应用设置与字幕库配置定义（含默认值、脱敏与校验）。"""
from __future__ import annotations

import copy
from typing import Any

from .db import Database
from .util import LANG_LABELS

SETTINGS_KEY = "settings"
PROVIDERS_KEY = "providers"

VALID_LANGS = ["zh-Hans", "zh-Bi", "zh-Hant", "en", "ja", "ko", "other"]

DEFAULT_SETTINGS: dict[str, Any] = {
    "media_dirs": [],
    "watch_enabled": True,
    "scan_enabled": True,
    "scan_interval_minutes": 360,
    "scan_on_start": True,
    "min_file_size_mb": 20,
    "exclude_keywords": ["sample", "trailer", "预告", "花絮", "特辑", "featurette", "extras"],
    "languages": ["zh-Hans", "zh-Hant", "en"],
    "prefer_bilingual": True,
    "auto_threshold": 50,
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
}

# 每个字幕库的元数据与表单字段定义
PROVIDER_SPECS: list[dict[str, Any]] = [
    {
        "id": "subf2m",
        "name": "Subf2m",
        "badge": "免登录",
        "description": "老牌国际字幕站，免登录即可搜索与下载，含简中（Chinese BG code）、繁中（Big5）与英文等多语言字幕。",
        "homepage": "https://subf2m.co",
        "auth_hint": "无需账号，开箱即用。",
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
        "description": "字幕聚合与翻译站，免登录提供大量英文原版及多语言 SRT 直链下载。",
        "homepage": "https://www.subtitlecat.com",
        "auth_hint": "无需账号，开箱即用。",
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
        "description": "国内最常用的字幕分享站之一，中文资源丰富。支持邮箱+密码自动登录，或直接粘贴浏览器 Cookie；遇到 Cloudflare 防护时，请粘贴浏览器通过人机验证后的整段 Cookie（需包含 cf_clearance）并填写与浏览器一致的 User-Agent，或配置可用代理；新版下载接口要求微信公众号验证时，点击卡片上的「微信验证」获取 6 位数字并发送到公众号「火星研究社」即可自动解锁（30 天内免验证）。",
        "homepage": "https://subhd.tv",
        "auth_hint": "可填 SubHD 邮箱与密码自动登录；遇到 Cloudflare 防护时优先填写浏览器 Cookie（含 cf_clearance）与同浏览器 User-Agent，必要时在代理地址填写局域网 HTTP 代理；若下载提示微信验证，请点下方「微信验证」按钮，将数字发送到公众号「火星研究社」（只扫码不够）。",
        "supports": ["zh-Hans", "zh-Hant", "zh-Bi", "en"],
        "defaults": {"enabled": True, "base_url": "https://subhd.tv", "email": "", "password": "", "cookie": "", "user_agent": "", "proxy": ""},
        "fields": [
            {"key": "email", "label": "账号（邮箱）", "type": "text", "placeholder": "name@example.com"},
            {"key": "password", "label": "密码", "type": "password", "secret": True, "placeholder": "SubHD 登录密码"},
            {"key": "cookie", "label": "Cookie（可选，优先于账号密码；过 Cloudflare 时需含 cf_clearance）", "type": "textarea", "secret": True, "placeholder": "浏览器请求头里的整段 Cookie（含 cf_clearance=...）"},
            {"key": "base_url", "label": "站点地址（备用域名）", "type": "text", "placeholder": "https://subhd.tv"},
            {"key": "user_agent", "label": "User-Agent（可选；使用浏览器 Cookie 过盾时必填）", "type": "text", "placeholder": "与复制 Cookie 的浏览器完全一致的 User-Agent"},
            {"key": "proxy", "label": "代理地址（可选；填局域网 HTTP 代理，不能填 127.0.0.1）", "type": "text", "placeholder": "http://192.168.1.2:7890"},
        ],
    },
    {
        "id": "opensubtitles",
        "name": "OpenSubtitles",
        "badge": "API Key + 账号",
        "description": "全球最大的字幕库，支持 60+ 语言与精确的剧集/年份匹配。需要在官网免费注册并创建 API Key；填写用户名与密码后可自动登录换取 Token 并计入你的每日下载额度。",
        "homepage": "https://www.opensubtitles.com",
        "auth_hint": "在 opensubtitles.com 个人中心 → API 客户端创建免费 API Key；建议同时填写用户名密码以登录下载。",
        "supports": ["zh-Hans", "zh-Hant", "zh-Bi", "en", "ja", "ko"],
        "defaults": {
            "enabled": True, "base_url": "https://api.opensubtitles.com",
            "api_key": "", "username": "", "password": "", "proxy": "",
        },
        "fields": [
            {"key": "api_key", "label": "API Key（必填）", "type": "password", "secret": True, "placeholder": "在 OpenSubtitles 个人中心免费申请"},
            {"key": "username", "label": "用户名（可选）", "type": "text", "placeholder": "OpenSubtitles 账号用户名/邮箱"},
            {"key": "password", "label": "密码（可选）", "type": "password", "secret": True, "placeholder": "OpenSubtitles 密码"},
            {"key": "base_url", "label": "API 地址", "type": "text", "placeholder": "https://api.opensubtitles.com"},
            {"key": "proxy", "label": "代理地址（可选）", "type": "text", "placeholder": "http://192.168.1.2:7890"},
        ],
    },
    {
        "id": "subdl",
        "name": "SubDL",
        "badge": "API Key",
        "description": "字幕资源丰富的聚合站，免费账号即可获取 API Key，支持中文、英文等语言以及电影/剧集精确筛选。",
        "homepage": "https://subdl.com",
        "auth_hint": "登录 subdl.com → API 面板免费获取 API Key。",
        "supports": ["zh-Hans", "zh-Hant", "en", "ja", "ko"],
        "defaults": {"enabled": True, "base_url": "https://api.subdl.com", "api_key": "", "proxy": ""},
        "fields": [
            {"key": "api_key", "label": "API Key（必填）", "type": "password", "secret": True, "placeholder": "SubDL 账号面板里的 API Key"},
            {"key": "base_url", "label": "API 地址", "type": "text", "placeholder": "https://api.subdl.com"},
            {"key": "proxy", "label": "代理地址（可选）", "type": "text", "placeholder": "http://192.168.1.2:7890"},
        ],
    },
    {
        "id": "assrt",
        "name": "ASSRT（伪射手）",
        "badge": "API Token",
        "description": "射手字幕库的继承者，中文字幕质量高。注册后可在用户面板免费查看 API Token（每分钟 20 次配额）。",
        "homepage": "https://assrt.net",
        "auth_hint": "注册 assrt.net → 用户面板（usercp.php）复制 API 密钥 Token。",
        "supports": ["zh-Hans", "zh-Hant", "zh-Bi", "en"],
        "defaults": {"enabled": True, "base_url": "https://api.assrt.net", "token": "", "proxy": ""},
        "fields": [
            {"key": "token", "label": "API Token（必填）", "type": "password", "secret": True, "placeholder": "assrt.net 用户面板中的 API 密钥"},
            {"key": "base_url", "label": "API 地址", "type": "text", "placeholder": "https://api.assrt.net"},
            {"key": "proxy", "label": "代理地址（可选）", "type": "text", "placeholder": "http://192.168.1.2:7890"},
        ],
    },
    {
        "id": "zimuku",
        "name": "字幕库（Zimuku）",
        "badge": "实验性 / Cookie",
        "description": "老牌中文字幕库。站点域名经常变动且有网站防火墙，建议填写可用域名与浏览器 Cookie 后使用；解析规则可能随站点改版失效。",
        "homepage": "https://zimuku.org",
        "auth_hint": "如遇访问验证，请在浏览器完成验证后复制整段 Cookie 粘贴到下方；域名失效时改成最新可用域名。",
        "supports": ["zh-Hans", "zh-Hant", "zh-Bi"],
        "defaults": {"enabled": False, "base_url": "https://zimuku.org", "cookie": "", "proxy": ""},
        "fields": [
            {"key": "base_url", "label": "站点地址", "type": "text", "placeholder": "https://zimuku.org 或 https://zmk.pw"},
            {"key": "cookie", "label": "Cookie（推荐）", "type": "textarea", "secret": True, "placeholder": "浏览器请求头里的整段 Cookie"},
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
    except (TypeError, ValueError):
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
    for key in ("watch_enabled", "scan_enabled", "scan_on_start", "prefer_bilingual", "overwrite_existing", "convert_utf8"):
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
        order = [p for p in raw["provider_order"] if p in PROVIDER_IDS]
        for p in PROVIDER_IDS:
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
    return cfg


def load_settings(db: Database) -> dict[str, Any]:
    stored = db.get_setting(SETTINGS_KEY, {})
    return sanitize_settings(stored if isinstance(stored, dict) else {})


def save_settings(db: Database, patch: dict[str, Any]) -> dict[str, Any]:
    current = load_settings(db)
    merged = dict(current)
    merged.update(patch or {})
    cfg = sanitize_settings(merged, current)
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
        full = load_provider_configs(db, include_secrets=True)[spec["id"]]
        item["secrets_set"] = {
            f["key"]: bool(full.get(f["key"])) for f in spec["fields"] if f.get("secret")
        }
        out.append(item)
    return out


def public_settings(db: Database) -> dict[str, Any]:
    return load_settings(db)


def language_options() -> list[dict[str, str]]:
    return [{"value": k, "label": v} for k, v in LANG_LABELS.items()]