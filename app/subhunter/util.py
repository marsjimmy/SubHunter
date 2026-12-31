"""通用工具：文本归一化、语言映射、限速器、日志时间格式化等。"""
from __future__ import annotations

import html
import re
import threading
import time
import unicodedata
from typing import Iterable

# ---------------------------------------------------------------------------
# 语言
# ---------------------------------------------------------------------------

LANG_LABELS = {
    "zh-Hans": "简体中文",
    "zh-Hant": "繁体中文",
    "zh-Bi": "双语字幕",
    "en": "英文",
    "ja": "日文",
    "ko": "韩文",
    "other": "其他",
}

LANG_SHORT = {
    "zh-Hans": "zh",
    "zh-Hant": "zh-Hant",
    "zh-Bi": "zh",
    "en": "en",
    "ja": "ja",
    "ko": "ko",
    "other": "und",
}

# 用于按文件名 / 发布名识别语言的标记
_ZH_HANS_HINTS = (
    "zh-cn", "zh_cn", "zh-hans", "zh_hans", "chinese bg code", "chinese simplified", "简体", "简中", "简英", "简日", "簡", "中文",
)
_ZH_HANS_TOKENS = {"chs", "sc", "gb", "gbk", "chi", "zho", "simplified", "hans"}
_ZH_HANT_HINTS = (
    "zh-tw", "zh_tw", "zh-hk", "zh-hant", "zh_hant", "big_5_code", "big-5", "chinese traditional", "繁体", "繁中", "繁英", "繁體", "香港",
)
_ZH_HANT_TOKENS = {"cht", "tc", "big5", "traditional", "hant"}
_ZH_BI_HINTS = ("双语", "雙語", "bilingual", "中英", "简英", "簡英", "简繁", "chs&eng", "chs_eng", "zh-bi", "zh_bi")
_EN_HINTS = ("english", "eng", "英语", "英文", "en-us", "en-gb")
_JA_HINTS = ("japanese", "jpn", "日语", "日文", "日語")
_KO_HINTS = ("korean", "kor", "韩语", "韩文", "韓語")


def normalize_lang(raw: str | Iterable[str] | None) -> str:
    """把不同字幕站的语言描述归一化为内部语言代码。"""
    if raw is None:
        return "other"
    if not isinstance(raw, str):
        raw = " ".join(str(x) for x in raw if x)
    text = str(raw).strip().lower()
    if not text:
        return "other"
    compact = re.sub(r"[\s_]+", " ", text)
    tokens = {t for t in re.split(r"[^a-z0-9\u3400-\u9fff]+", compact) if t}
    if any(h in compact for h in _ZH_BI_HINTS):
        return "zh-Bi"
    if re.search(
        r"(?:chs|cht|zh(?:-(?:cn|tw|hk|hans|hant))?|sc|tc)\s*[&+]\s*(?:eng|en)\b"
        r"|(?:eng|en)\s*[&+]\s*(?:chs|cht|zh(?:-(?:cn|tw|hk|hans|hant))?|sc|tc)\b",
        compact,
    ):
        return "zh-Bi"
    if any(h in compact for h in _ZH_HANT_HINTS) or (tokens & _ZH_HANT_TOKENS):
        return "zh-Hant"
    if any(h in compact for h in _ZH_HANS_HINTS) or (tokens & _ZH_HANS_TOKENS):
        return "zh-Hans"
    if ("english" in compact or "英语" in compact or "英文" in compact or "en-us" in compact
            or "en-gb" in compact or (tokens & {"en", "eng"}) or compact == "e"):
        return "en"
    if ("japanese" in compact or "日语" in compact or "日文" in compact or "日語" in compact
            or (tokens & {"ja", "jpn"})):
        return "ja"
    if ("korean" in compact or "韩语" in compact or "韩文" in compact or "韓語" in compact
            or (tokens & {"ko", "kor"})):
        return "ko"
    if compact in ("zh", "zho", "chinese", "cn", "tw", "hk"):
        return "zh-Hant" if compact in ("tw", "hk") else "zh-Hans"
    return "other"


def lang_label(code: str) -> str:
    return LANG_LABELS.get(code, code or "其他")


def lang_short(code: str) -> str:
    return LANG_SHORT.get(code, "und")


def language_suffix_candidates(ext: str) -> dict[str, list[str]]:
    """生成放在媒体同目录下的语言后缀字幕文件名片段，例如 .zh.srt / .chs.srt。"""
    return {
        "zh-Hans": [f"zh.{ext}", f"zh-Hans.{ext}", f"chs.{ext}", f"chi.{ext}", f"sc.{ext}", f"zh-CN.{ext}", f"zh_cn.{ext}"],
        "zh-Hant": [f"zh-Hant.{ext}", f"zh-TW.{ext}", f"zh-HK.{ext}", f"cht.{ext}", f"tc.{ext}", f"big5.{ext}"],
        "zh-Bi": [f"zh.{ext}", f"zh-Bi.{ext}", f"chs&eng.{ext}", f"zh_bi.{ext}"],
        "en": [f"en.{ext}", f"eng.{ext}", f"english.{ext}"],
        "ja": [f"ja.{ext}", f"jpn.{ext}", f"jp.{ext}"],
        "ko": [f"ko.{ext}", f"kor.{ext}"],
    }


# ---------------------------------------------------------------------------
# 文本
# ---------------------------------------------------------------------------


def clean_text(value: object) -> str:
    if value is None:
        return ""
    text = html.unescape(str(value))
    text = text.replace("\u00a0", " ")
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def strip_html(value: str) -> str:
    return clean_text(re.sub(r"<[^>]+>", " ", value or ""))


def normalize_title(title: str) -> str:
    """标题归一化：全角转半角、小写、去标点、压缩空格。"""
    if not title:
        return ""
    text = unicodedata.normalize("NFKC", title).lower()
    text = text.replace("&", " and ")
    text = re.sub(r"[\u3000\s]+", " ", text)
    text = re.sub(r"[·•・:：,，.。!！?？'\"“”‘’()（）\[\]【】《》<>/\\|~_\-–—+]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def parse_float(value: object, default: float = 0.0) -> float:
    try:
        m = re.search(r"[\d.]+", str(value))
        return float(m.group(0)) if m else default
    except (TypeError, ValueError):
        return default


def parse_count(value: object) -> int:
    """解析 1.2k / 3.4万 之类的数量。"""
    text = str(value or "").strip().lower().replace(",", "")
    m = re.match(r"([\d.]+)\s*([kwm万千]?)", text)
    if not m:
        return 0
    num = float(m.group(1))
    unit = m.group(2)
    if unit in ("k", "千"):
        num *= 1000
    elif unit in ("w", "万"):
        num *= 10000
    elif unit == "m":
        num *= 1000000
    return int(num)


def now_ts() -> float:
    return time.time()


def format_ts(ts: float | None) -> str:
    if not ts:
        return ""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


# ---------------------------------------------------------------------------
# 限速
# ---------------------------------------------------------------------------


class RateLimiter:
    """简单的间隔限速器，同一 Provider 的请求串行化并保持最小间隔。"""

    def __init__(self, min_interval: float = 0.0):
        self.min_interval = float(min_interval)
        self._lock = threading.Lock()
        self._last = 0.0

    def wait(self) -> None:
        if self.min_interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            delay = self._last + self.min_interval - now
            if delay > 0:
                time.sleep(delay)
            self._last = time.monotonic()


def safe_join(base: str, *parts: str) -> str:
    import os

    return os.path.join(base, *parts)