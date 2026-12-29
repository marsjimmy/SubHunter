"""媒体名、字幕候选与压缩包共用的季集标记。"""
import re
from typing import Iterator, NamedTuple

ORDINALS = {
    1: "first", 2: "second", 3: "third", 4: "fourth", 5: "fifth", 6: "sixth", 7: "seventh",
    8: "eighth", 9: "ninth", 10: "tenth", 11: "eleventh", 12: "twelfth", 13: "thirteenth",
    14: "fourteenth", 15: "fifteenth", 16: "sixteenth", 17: "seventeenth", 18: "eighteenth",
    19: "nineteenth", 20: "twentieth",
}

_SEASONS = {word: n for n, word in ORDINALS.items()}

_DIGITS = {ch: n for n, ch in enumerate("零一二三四五六七八九")}
_DIGITS.update({"两": 2, "〇": 0})
_MARK = re.compile(
    r"s[ ._-]*(?P<s>\d{1,2})[ ._-]*e(?:p|pisode)?[ ._-]*(?P<e>\d{1,4})(?!\d)"
    r"|(?<![a-z0-9])(?P<xs>\d{1,2})x(?P<xe>\d{1,4})(?![0-9a-z])"
    r"|(?<![a-z0-9])(?:the[ ._-]+)?(?:(?P<ord>" + "|".join(_SEASONS) + r")|(?P<ns>\d{1,2})(?:st|nd|rd|th))[ ._-]+season\b"
    r"|(?<![a-z0-9])(?:season|series|s)[ ._-]*(?P<ss>\d{1,2})(?![a-z0-9])"
    r"|(?<![a-z0-9])(?:episode|ep|e)[ ._-]*(?P<ee>\d{1,4})(?![a-z0-9])"
    r"|第\s*(?P<cn>\d{1,4}|[零〇一二三四五六七八九十百千两]{1,9})\s*(?P<unit>[季集话話期回])"
    r"|(?<![a-z0-9全共第])(?P<bare>\d{1,4})\s*[集话話期回]", re.I,
)


class Marker(NamedTuple):
    start: int
    season: int | None
    episode: int | None


def number(text: str) -> int | None:
    if not text:
        return None
    if text.isdecimal():
        return int(text) if len(text) <= 4 else None
    if all(ch in _DIGITS for ch in text):
        return int("".join(str(_DIGITS[ch]) for ch in text))
    value, pending, previous = 0, None, 10000
    for ch in text:
        if ch in _DIGITS:
            pending = _DIGITS[ch]
        else:
            unit = {"千": 1000, "百": 100, "十": 10}.get(ch)
            if not unit or unit >= previous:
                return None
            value += (pending if pending is not None else 1) * unit
            pending, previous = None, unit
    return value + (pending or 0)


def markers(text: str) -> Iterator[Marker]:
    for m in _MARK.finditer(text):
        if m["bare"] and text[:m.start()].rstrip().endswith(("全", "共")):
            continue
        season = number(m["s"] or m["xs"] or m["ss"] or m["ns"] or "")
        if m["ord"]:
            season = _SEASONS[m["ord"].lower()]
        episode = number(m["e"] or m["xe"] or m["ee"] or m["bare"] or "")
        if m["ee"] and 1900 <= episode <= 2099 and not m[0].lower().startswith("ep"):
            continue  # WALL-E.2008
        if m["cn"]:
            if m["unit"] == "季":
                season = number(m["cn"])
            else:
                episode = number(m["cn"])
        if season is not None and season > 99:
            continue
        if episode is not None and not 1 <= episode <= 9999:
            continue
        if season is not None or episode is not None:
            yield Marker(m.start(), season, episode)


def season_episode(text: str) -> tuple[int | None, int | None]:
    season = episode = None
    for mark in markers(text):
        if mark.season is not None and mark.episode is not None:
            return mark.season, mark.episode
        if season is None:
            season = mark.season
        if episode is None:
            episode = mark.episode
    return season, episode


def bare_episode(text: str) -> int | None:
    if not re.fullmatch(r"\d{1,4}", text):
        return None
    n = int(text)
    if n in (0, 480, 576, 720, 1080, 2160, 4320) or 1900 <= n <= 2099:
        return None
    return n
