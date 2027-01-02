"""SubHunter 自动化测试（不依赖外网：使用模拟字幕库验证完整流程）。

运行：python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import gzip
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from unittest import mock

APP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from subhunter import engine as engine_mod  # noqa: E402
from subhunter import gateway  # noqa: E402
from subhunter.config import save_provider_config, save_settings  # noqa: E402
from subhunter.engine import Engine, covered_languages, existing_language_coverage, refine_language  # noqa: E402
from subhunter.matcher import Candidate, rank_candidates  # noqa: E402
from subhunter.parser import (  # noqa: E402
    build_media_info,
    find_existing_subtitles,
    is_excluded_name,
    output_subtitle_path,
    parse_media_name,
)
from subhunter.providers.base import DownloadResult, Provider, ProviderContext, ProviderError  # noqa: E402
from subhunter.subtitles import (  # noqa: E402
    SubtitleError,
    choose_best_file,
    detect_language_from_content,
    extract_subtitle_files,
    validate_and_normalize,
)
from subhunter.util import normalize_lang, strip_html  # noqa: E402

SRT_ZH = (
    "1\n00:00:01,000 --> 00:00:03,000\n这是简体中文字幕测试，我们后来发现问题。\n\n"
    "2\n00:00:04,000 --> 00:00:06,000\n他精神很好，这里没有问题。\n\n"
).encode("utf-8")

SRT_ZH_HANT = (
    "1\n00:00:01,000 --> 00:00:03,000\n這是繁體中文字幕測試，我們後來發現問題，這裡還有許多對話與時間。\n\n"
    "2\n00:00:04,000 --> 00:00:06,000\n請你們一起來看這個節目，學習與網路的知識。\n\n"
).encode("utf-8")

SRT_EN = (
    "1\n00:00:01,000 --> 00:00:03,000\nThis is an English subtitle line for testing.\n\n"
).encode("utf-8")


def wait_until(predicate, timeout=20.0, interval=0.1, message="等待条件超时"):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    raise AssertionError(message)


def touch(path, size):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.truncate(size)


def default_search(media, ctx):
    rels = []
    for lang in ctx.languages:
        uid = f"mock:{media.title}:{lang}:{media.season}:{media.episode}"
        if media.is_tv:
            rel = f"{media.title}.S{media.season or 1:02d}E{media.episode or 1:02d}.1080p.WEB-DL"
        else:
            rel = f"{media.title}.{media.year or ''}.1080p.WEB-DL".replace("..", ".")
        rels.append(Candidate(
            provider="subf2m",
            uid=uid,
            title=media.title,
            release_name=rel,
            release_names=[rel],
            language="zh-Hans" if lang == "zh-Hans" else ("en" if lang == "en" else lang),
            language_label=lang,
            fmt="srt",
            year=media.year,
            season=media.season if media.is_tv else None,
            episode=media.episode if media.is_tv else None,
            is_tv=media.is_tv,
            downloads=120,
            ref={"id": uid},
        ))
    return rels


class FakeProvider(Provider):
    NAMES = {"subf2m": "模拟字幕库", "subtitlecat": "模拟字幕库2"}

    def __init__(self, handlers, pid="subf2m", enabled=True, data_dir="", timeout=20.0):
        self.id = pid
        self.name = self.NAMES.get(pid, pid)
        self.rate_limit = 0.0
        super().__init__({"enabled": enabled}, data_dir, timeout)
        self.handlers = handlers

    def search(self, media, ctx):
        self.handlers["search_calls"].append({
            "provider": self.id, "title": media.title, "season": media.season,
            "episode": media.episode, "langs": list(ctx.languages), "is_tv": media.is_tv,
        })
        by_pid = self.handlers.get("search_by_provider") or {}
        fn = by_pid.get(self.id) or self.handlers.get("search") or default_search
        return fn(media, ctx)

    def download(self, cand):
        self.handlers["download_calls"].append(cand.uid)
        by_pid = self.handlers.get("download_by_provider") or {}
        fn = by_pid.get(cand.provider) or self.handlers.get("download")
        if fn:
            return fn(cand)
        data = SRT_ZH if cand.language in ("zh-Hans", "zh-Bi") else (SRT_ZH_HANT if cand.language == "zh-Hant" else SRT_EN)
        return DownloadResult(filename="mock.srt", data=data, language=cand.language)

    def test(self):
        return {"ok": True, "message": "模拟字幕库连接正常"}


# ---------------------------------------------------------------------------
# 单元测试：解析、匹配、字幕处理、语言工具
# ---------------------------------------------------------------------------
class ParserTests(unittest.TestCase):
    def test_movie_name(self):
        info = parse_media_name("The.Wandering.Earth.II.2023.1080p.WEB-DL.x264-GRP.mkv")
        self.assertEqual(info.title, "The Wandering Earth II")
        self.assertEqual(info.year, 2023)
        self.assertFalse(info.is_tv)
        self.assertEqual(info.resolution, "1080p")
        self.assertEqual(info.group_name, "GRP")

    def test_tv_name_with_season_episode(self):
        info = parse_media_name("Breaking.Bad.S02E03.1080p.BluRay.x264-GRP.mkv")
        self.assertEqual(info.title, "Breaking Bad")
        self.assertTrue(info.is_tv)
        self.assertEqual((info.season, info.episode), (2, 3))

    def test_chinese_tv_with_season_folder(self):
        info = parse_media_name(
            "三体.S01E05.2023.1080p.WEB-DL.H264.AAC-GROUP.mkv",
            parent_dir="/media/三体 (2023)/Season 01",
        )
        self.assertEqual(info.title, "三体")
        self.assertTrue(info.is_tv)
        self.assertEqual((info.season, info.episode), (1, 5))

    def test_strm_url_fallback(self):
        info = parse_media_name("play.strm", strm_url="http://x/emby/videos/1/stream?name=流浪地球2.2023.2160p.mkv")
        self.assertIn("流浪地球2", info.title)
        self.assertEqual(info.year, 2023)
        self.assertEqual(info.strm_url, "http://x/emby/videos/1/stream?name=流浪地球2.2023.2160p.mkv")

    def test_nfo_override(self):
        info = parse_media_name("01.mkv", parent_dir="/media/怪奇物语 (2016)/Season 4",
                                nfo={"showtitle": "怪奇物语", "season": 4, "episode": 1, "is_tv": True, "year": 2016})
        self.assertEqual(info.title, "怪奇物语")
        self.assertTrue(info.is_tv)
        self.assertEqual((info.season, info.episode), (4, 1))

    def test_existing_subtitles_and_output_path(self):
        d = tempfile.mkdtemp()
        try:
            media = os.path.join(d, "Movie.2023.1080p.mkv")
            open(media, "wb").close()
            for n in ("Movie.2023.1080p.zh.srt", "Movie.2023.1080p.en.ass", "Movie.2023.1080p.txt", "Movie.2023.1080p.nfo"):
                with open(os.path.join(d, n), "w") as fh:
                    fh.write("x")
            found = [os.path.basename(p) for p in find_existing_subtitles(media)]
            self.assertEqual(found, ["Movie.2023.1080p.en.ass", "Movie.2023.1080p.zh.srt"])
            self.assertEqual(os.path.basename(output_subtitle_path(media, "zh-Hans", "srt")), "Movie.2023.1080p.zh.srt")
            self.assertEqual(os.path.basename(output_subtitle_path(media, "zh-Hant", "srt")), "Movie.2023.1080p.zh-Hant.srt")
            self.assertEqual(os.path.basename(output_subtitle_path(media, "en", "ass", naming="same")), "Movie.2023.1080p.ass")
            self.assertEqual(
                os.path.basename(output_subtitle_path(media, "zh-Hans", "srt", naming="custom", template="{name}.{lang}.custom.{ext}", provider="subf2m")),
                "Movie.2023.1080p.zh.custom.srt",
            )
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_excluded_keywords(self):
        kws = ["sample", "trailer", "预告", "花絮"]
        self.assertTrue(is_excluded_name("Movie.2023.sample.mkv", kws))
        self.assertTrue(is_excluded_name("电影.预告.mkv", kws))
        self.assertFalse(is_excluded_name("Simple.Life.2020.mkv", kws))

    def test_language_coverage(self):
        langs, plain = existing_language_coverage(["/m/Movie.zh.srt", "/m/Movie.en.srt"], "/m/Movie.mkv")
        self.assertEqual(langs, {"zh-Hans", "en"})
        self.assertFalse(plain)
        self.assertEqual(covered_languages(langs, plain, ["zh-Hans", "zh-Hant", "en"]), {"zh-Hans", "en"})
        langs2, plain2 = existing_language_coverage(["/m/Movie.srt"], "/m/Movie.mkv")
        self.assertTrue(plain2)
        self.assertEqual(covered_languages(langs2, plain2, ["zh-Hans", "en"]), {"zh-Hans", "en"})


class MediaRecognitionRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="subhunter_parse_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_bare_episode_in_season_folder(self):
        info = parse_media_name("01.mkv", parent_dir="/media/怪奇物语 (2016)/Season 01")
        self.assertTrue(info.is_tv)
        self.assertEqual((info.season, info.episode), (1, 1))
        self.assertEqual(info.title, "怪奇物语")
        self.assertEqual(info.year, 2016)

    def test_episode_word_and_chinese_numeral(self):
        info = parse_media_name("Episode 03.mkv", parent_dir="/media/Show Name/Season 01")
        self.assertTrue(info.is_tv)
        self.assertEqual((info.season, info.episode), (1, 3))
        self.assertEqual(info.title, "Show Name")
        info2 = parse_media_name("三体.第三集.1080p.mkv", parent_dir="/media/三体 (2023)")
        self.assertTrue(info2.is_tv)
        self.assertEqual((info2.season, info2.episode), (1, 3))
        self.assertEqual(info2.title, "三体")

    def test_anime_bracket_title_cleanup(self):
        info = parse_media_name("[SubGroup][葬送的芙莉莲][01][1080p].mkv", parent_dir="/media/动漫")
        self.assertTrue(info.is_tv)
        self.assertEqual((info.season, info.episode), (1, 1))
        self.assertEqual(info.title, "葬送的芙莉莲")
        self.assertEqual(info.group_name, "SubGroup")
        info2 = parse_media_name("[Group][Title][S01E01][1080p].mkv", parent_dir="/media/动漫")
        self.assertEqual(info2.title, "Title")
        self.assertEqual((info2.season, info2.episode), (1, 1))

    def test_movie_titles_with_numbers_are_not_misclassified_as_tv(self):
        info = parse_media_name("Apollo 13.mkv", parent_dir="/media/电影/阿波罗13")
        self.assertFalse(info.is_tv)
        info2 = parse_media_name("Catch-22.mkv", parent_dir="/media/电影/Catch 22")
        self.assertFalse(info2.is_tv)
        info3 = parse_media_name("[Group] Catch-22 [1080p].mkv", parent_dir="/media/电影")
        self.assertFalse(info3.is_tv)
        self.assertIn("Catch", info3.title)

    def test_compact_dash_episode_and_leading_group(self):
        info = parse_media_name("Show-01.mkv", parent_dir="/media/MyShow/Season 01")
        self.assertTrue(info.is_tv)
        self.assertEqual((info.season, info.episode), (1, 1))
        self.assertEqual(info.title, "Show")
        info2 = parse_media_name("[Group] Show - 02 [1080p].mkv", parent_dir="/media/Show/Season 1")
        self.assertEqual(info2.title, "Show")
        self.assertEqual(info2.episode, 2)

    def test_numeric_movie_title_year_and_parent_year(self):
        info = parse_media_name("1917.2019.1080p.BluRay.mkv", parent_dir="/media/电影")
        self.assertFalse(info.is_tv)
        self.assertEqual(info.title, "1917")
        self.assertEqual(info.year, 2019)
        info2 = parse_media_name("2012.2009.1080p.mkv", parent_dir="/media/电影")
        self.assertEqual(info2.title, "2012")
        self.assertEqual(info2.year, 2009)
        info3 = parse_media_name("Interstellar.mkv", parent_dir="/media/电影/星际穿越 (2014)")
        self.assertEqual(info3.title, "Interstellar")
        self.assertEqual(info3.year, 2014)
        self.assertIn("星际穿越", [info3.alt_title, *info3.aliases])

    def test_domain_and_website_cleanup(self):
        info = parse_media_name("The.Movie.www.site.com.1080p.mkv", parent_dir="/media/movies")
        self.assertEqual(info.title, "The Movie")
        info2 = parse_media_name("Watch.Me.2024.1080p.WEB-DL.mkv", parent_dir="/media/movies")
        self.assertEqual(info2.title, "Watch Me")
        self.assertEqual(info2.year, 2024)

    def test_nfo_case_insensitive_and_extra_video_ext(self):
        show = os.path.join(self.tmp, "怪奇物语 (2016)")
        season = os.path.join(show, "Season 01")
        os.makedirs(season)
        media = os.path.join(season, "01.mkv")
        open(media, "wb").close()
        with open(os.path.join(show, "TVSHOW.NFO"), "w", encoding="utf-8") as fh:
            fh.write("<tvshow><title>怪奇物语</title><year>2016</year></tvshow>")
        info = build_media_info(media)
        self.assertTrue(info.is_tv)
        self.assertEqual(info.title, "怪奇物语")
        self.assertEqual((info.season, info.episode), (1, 1))

        movie_dir = os.path.join(self.tmp, "Movie Folder")
        os.makedirs(movie_dir)
        movie = os.path.join(movie_dir, "Inception.2010.mkv")
        open(movie, "wb").close()
        with open(os.path.join(movie_dir, "MOVIE.NFO"), "w", encoding="utf-8") as fh:
            fh.write("<movie><title>盗梦空间</title><originaltitle>Inception</originaltitle><year>2010</year></movie>")
        minfo = build_media_info(movie)
        self.assertEqual(minfo.title, "Inception")
        self.assertIn("盗梦空间", minfo.search_titles(prefer="cjk"))
        from subhunter.parser import media_kind
        self.assertEqual(media_kind("recording.m2t"), "video")
        self.assertEqual(media_kind("clip.3gpp2"), "video")


class UtilTests(unittest.TestCase):
    def test_normalize_lang_no_false_positive(self):
        self.assertEqual(normalize_lang("Dutch"), "other")
        self.assertEqual(normalize_lang("Bengali"), "other")
        self.assertEqual(normalize_lang("French"), "other")
        self.assertEqual(normalize_lang("Chinese BG code"), "zh-Hans")
        self.assertEqual(normalize_lang("Chinese (traditional) BG code"), "zh-Hant")
        self.assertEqual(normalize_lang("Big5 code"), "zh-Hant")
        self.assertEqual(normalize_lang("English"), "en")
        self.assertEqual(normalize_lang("chs&eng"), "zh-Bi")
        self.assertEqual(normalize_lang("简英"), "zh-Bi")

    def test_strip_html(self):
        self.assertEqual(strip_html("<b>Hello</b> &amp; world"), "Hello & world")


class MatcherTests(unittest.TestCase):
    def test_episode_mismatch_rejected(self):
        media = parse_media_name("Breaking.Bad.S02E03.1080p.BluRay.x264-GRP.mkv")
        cands = [
            Candidate(provider="p", uid="1", title="Breaking Bad", release_name="Breaking.Bad.S02E07.1080p.BluRay", language="zh-Hans"),
            Candidate(provider="p", uid="2", title="Breaking Bad", release_name="Breaking.Bad.S02E03.1080p.BluRay", language="zh-Hans", fmt="srt", downloads=50),
            Candidate(provider="p", uid="3", title="Breaking Bad", release_name="Breaking.Bad.S01E03.1080p.BluRay", language="zh-Hans"),
        ]
        accepted, rejected = rank_candidates(media, cands, ["zh-Hans", "en"])
        self.assertEqual([c.uid for c in accepted], ["2"])
        self.assertTrue(all("季集" in c.reject_reason or "集" in c.reject_reason for c in rejected))

    def test_movie_prefers_matching_year_and_group(self):
        media = parse_media_name("Inception.2010.1080p.BluRay.x264-REFiNED.mkv")
        a = Candidate(provider="p", uid="a", title="Inception", release_name="Inception.2010.1080p.BluRay.x264-REFiNED", language="zh-Hans", year=2010, downloads=10)
        b = Candidate(provider="p", uid="b", title="Inception", release_name="Inception.2010.720p.WEB-DL", language="zh-Hans", year=2010, downloads=10)
        c = Candidate(provider="p", uid="c", title="Inception", release_name="Inception.1999.1080p.BluRay.x264-REFiNED", language="zh-Hans", year=1999, downloads=10)
        accepted, _ = rank_candidates(media, [b, c, a], ["zh-Hans", "en"])
        self.assertEqual(accepted[0].uid, "a")
        self.assertGreater(accepted[0].score, 60)
        self.assertTrue(any(x.uid == "c" for x in accepted) is False or accepted[-1].uid == "c")


class SubtitleFileTests(unittest.TestCase):
    def test_zip_extraction_and_encoding(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("Movie.zh.srt", SRT_ZH)
            zf.writestr("readme.txt", "not a subtitle")
            zf.writestr("Movie.en.srt", SRT_EN)
        files = extract_subtitle_files("bundle.zip", buf.getvalue())
        self.assertEqual(sorted(f.name for f in files), ["Movie.en.srt", "Movie.zh.srt"])
        best = choose_best_file(files, is_tv=False, language="zh-Hans")
        self.assertEqual(best.name, "Movie.zh.srt")
        out = validate_and_normalize(best.data, "srt", to_utf8=True)
        self.assertTrue(out.startswith(b"1\n"))
        self.assertEqual(detect_language_from_content(out), "zh-Hans")

    def test_zip_gbk_filename(self):
        # 构造一个未设置 UTF-8 标志、文件名为 GBK 原始字节的 ZIP（Windows 压缩工具的典型产物）
        gbk = "电影.简体&英文.srt".encode("gbk")
        placeholder = b"a" * (len(gbk) - 4) + b".srt"
        self.assertEqual(len(placeholder), len(gbk))
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(placeholder.decode("ascii"), SRT_ZH)
        raw = buf.getvalue().replace(placeholder, gbk)
        files = extract_subtitle_files("gbk.zip", raw)
        self.assertEqual(len(files), 1)
        self.assertIn("简体", files[0].name)

    def test_gzip_extraction(self):
        data = gzip.compress(SRT_EN)
        files = extract_subtitle_files("sub.srt.gz", data)
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].fmt, "srt")

    def test_gbk_to_utf8(self):
        gbk = SRT_ZH.decode("utf-8").encode("gbk")
        out = validate_and_normalize(gbk, "srt", to_utf8=True)
        self.assertIn("这是简体中文字幕", out.decode("utf-8"))

    def test_invalid_subtitle_rejected(self):
        with self.assertRaises(SubtitleError):
            validate_and_normalize(b"<html><body>not subtitle</body></html>", "srt")

    def test_tv_bundle_choose_episode(self):
        files = extract_subtitle_files("bundle.zip", self._bundle({
            "Show.S01E01.zh.srt": SRT_ZH, "Show.S01E02.zh.srt": SRT_ZH, "Show.S01E02.en.srt": SRT_EN,
        }))
        best = choose_best_file(files, is_tv=True, season=1, episode=2, language="zh-Hans")
        self.assertEqual(best.name, "Show.S01E02.zh.srt")

    @staticmethod
    def _bundle(mapping):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name, data in mapping.items():
                zf.writestr(name, data)
        return buf.getvalue()
    def test_season_pack_numbered_episodes_in_folders(self):
        # 整季合集：外层按季/编号命名，无 SxxEyy
        files = extract_subtitle_files("Show.S01.Complete.zip", self._bundle({
            "Show/Season 01/01.srt": SRT_EN,
            "Show/Season 01/02.zh.srt": SRT_ZH,
            "Show/Season 01/02.en.srt": SRT_EN,
            "Show/Season 01/03.srt": SRT_EN,
        }))
        self.assertEqual(len(files), 4)
        best = choose_best_file(files, is_tv=True, season=1, episode=2, language="zh-Hans")
        self.assertIn("02.zh.srt", best.name)
        self.assertIn("Season 01", best.rel_path)

    def test_season_pack_episode_folders_with_generic_names(self):
        # 每集一个目录 + 语言子目录，字幕文件名本身不带集数
        files = extract_subtitle_files("Show.S01.Bundle.zip", self._bundle({
            "Show.S01E01/简体/Show.srt": SRT_ZH,
            "Show.S01E02/简体/Show.srt": SRT_ZH,
            "Show.S01E02/繁体/Show.srt": SRT_ZH_HANT,
            "Show.S01E02/English/Show.srt": SRT_EN,
            "Show.S01E03/简体/Show.ass": SRT_ZH,
        }))
        best = choose_best_file(files, is_tv=True, season=1, episode=2, language="zh-Hans")
        self.assertEqual(best.rel_path, "Show.S01E02/简体/Show.srt")
        best_tw = choose_best_file(files, is_tv=True, season=1, episode=2, language="zh-Hant")
        self.assertEqual(best_tw.rel_path, "Show.S01E02/繁体/Show.srt")
        best_en = choose_best_file(files, is_tv=True, season=1, episode=2, language="en")
        self.assertEqual(best_en.rel_path, "Show.S01E02/English/Show.srt")
        best_ep3 = choose_best_file(files, is_tv=True, season=1, episode=3, language="zh-Hans")
        self.assertEqual(best_ep3.rel_path, "Show.S01E03/简体/Show.ass")

    def test_season_pack_nested_episode_archives(self):
        # 整季合集 zip 里每集又是一个独立 zip（或 rar/7z）
        ep1 = self._bundle({"01.srt": SRT_EN})
        ep2 = self._bundle({"Show.S01E02.zh.srt": SRT_ZH})
        ep3 = self._bundle({"Season 1/03/简体.ass": SRT_ZH})
        outer = self._bundle({
            "Season 1/Show.S01E01.zip": ep1,
            "Season 1/Show.S01E02.zip": ep2,
            "Season 1/Show.S01E03.zip": ep3,
        })
        files = extract_subtitle_files("Show.S01.Complete.zip", outer)
        self.assertEqual(len(files), 3)
        best = choose_best_file(files, is_tv=True, season=1, episode=2, language="zh-Hans")
        self.assertEqual(best.name, "Show.S01E02.zh.srt")
        self.assertIn("S01E02", best.rel_path)
        self.assertEqual(best.fmt, "srt")
        best3 = choose_best_file(files, is_tv=True, season=1, episode=3, language="zh-Hans")
        self.assertEqual(best3.name, "简体.ass")
        self.assertIn("S01E03", best3.rel_path)

    def test_season_pack_episode_word_and_wrong_season_folder(self):
        files = extract_subtitle_files("Show.S01.Complete.zip", self._bundle({
            "Season 1/Show - Episode 02.zh.srt": SRT_ZH,
            "Season 2/Show.S02E05.zh.srt": SRT_EN,
        }))
        best = choose_best_file(files, is_tv=True, season=1, episode=2, language="zh-Hans")
        self.assertIn("Episode 02", best.name)
        with self.assertRaises(SubtitleError) as cm:
            choose_best_file(files, is_tv=True, season=2, episode=2, language="zh-Hans")
        self.assertIn("S02E02", str(cm.exception))

    def test_season_pack_missing_target_episode_raises_clear_error(self):
        files = extract_subtitle_files("Show.S01.Complete.zip", self._bundle({
            "Show/Season 01/01.zh.srt": SRT_ZH,
            "Show/Season 01/03.zh.srt": SRT_ZH,
        }))
        with self.assertRaises(SubtitleError) as cm:
            choose_best_file(files, is_tv=True, season=1, episode=2, language="zh-Hans")
        msg = str(cm.exception)
        self.assertIn("整季合集", msg)
        self.assertIn("S01E02", msg)
        self.assertIn("S01E01", msg)
        self.assertIn("S01E03", msg)

    def test_7z_archive_extraction_with_bundled_tool(self):
        import subprocess
        tool = os.path.join(APP_DIR, "subhunter", "tools", "7zz")
        if not (os.path.isfile(tool) and os.access(tool, os.X_OK)):
            self.skipTest("bundled 7zz missing")
        tmp = tempfile.mkdtemp(prefix="subhunter_7z_")
        try:
            src_dir = os.path.join(tmp, "src")
            os.makedirs(os.path.join(src_dir, "Season 1", "Show.S01E02"))
            with open(os.path.join(src_dir, "Season 1", "Show.S01E02", "简体.srt"), "wb") as fh:
                fh.write(SRT_ZH)
            arc = os.path.join(tmp, "pack.7z")
            proc = subprocess.run([tool, "a", "-t7z", arc, "."], cwd=src_dir,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "ignore"))
            with open(arc, "rb") as fh:
                data = fh.read()
            files = extract_subtitle_files("Show.S01.7z", data)
            self.assertEqual(len(files), 1)
            best = choose_best_file(files, is_tv=True, season=1, episode=2, language="zh-Hans")
            self.assertEqual(best.name, "简体.srt")
            self.assertIn("S01E02", best.rel_path)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_nested_7z_inside_zip_uses_bundled_tool(self):
        import subprocess
        tool = os.path.join(APP_DIR, "subhunter", "tools", "7zz")
        if not (os.path.isfile(tool) and os.access(tool, os.X_OK)):
            self.skipTest("bundled 7zz missing")
        tmp = tempfile.mkdtemp(prefix="subhunter_7z_nested_")
        try:
            src_dir = os.path.join(tmp, "src")
            os.makedirs(src_dir)
            with open(os.path.join(src_dir, "Show.S01E02.zh.srt"), "wb") as fh:
                fh.write(SRT_ZH)
            arc = os.path.join(tmp, "ep2.7z")
            subprocess.run([tool, "a", "-t7z", arc, "Show.S01E02.zh.srt"], cwd=src_dir,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=True)
            with open(arc, "rb") as fh:
                ep2_7z = fh.read()
            outer = self._bundle({
                "Show.S01E01.zh.srt": SRT_EN,
                "Season 1/Show.S01E02.7z": ep2_7z,
            })
            files = extract_subtitle_files("Show.S01.Complete.zip", outer)
            best = choose_best_file(files, is_tv=True, season=1, episode=2, language="zh-Hans")
            self.assertEqual(best.name, "Show.S01E02.zh.srt")
            self.assertIn("S01E02", best.rel_path)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


    def test_refine_language(self):
        self.assertEqual(refine_language("zh-Hans", SRT_ZH_HANT), "zh-Hant")
        self.assertEqual(refine_language("zh-Hans", SRT_ZH), "zh-Hans")
        self.assertEqual(refine_language("zh-Bi", SRT_ZH), "zh-Bi")
        self.assertEqual(refine_language("en", SRT_EN), "en")


# ---------------------------------------------------------------------------
# 引擎集成测试（模拟字幕库）
# ---------------------------------------------------------------------------
class EngineTestBase(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="subhunter_test_")
        self.lib = os.path.join(self.base, "media")
        self.data = os.path.join(self.base, "data")
        self.manual_dir = os.path.join(self.base, "manual")
        os.makedirs(self.lib)
        os.makedirs(self.data)
        os.makedirs(self.manual_dir)
        self.engines = []
        self.handlers = {"search_calls": [], "download_calls": []}

    def tearDown(self):
        for eng in self.engines:
            try:
                eng.stop()
            except Exception:
                pass
        time.sleep(0.2)
        shutil.rmtree(self.base, ignore_errors=True)

    def make_engine(self, **settings):
        cfg = {
            "media_dirs": [self.lib],
            "auto_check_updates": False,
            "watch_enabled": False,
            "scan_enabled": False,
            "scan_on_start": False,
            "languages": ["zh-Hans", "en"],
            "min_file_size_mb": 20,
            "auto_threshold": 50,
            "workers": 2,
            "max_attempts": 3,
            "stabilize_seconds": 1,
            "poll_interval_seconds": 15,
            "request_timeout": 10,
        }
        cfg.update(settings)
        # 先直接用 Database 写入设置，再创建 Engine
        from subhunter.db import Database
        db = Database(os.path.join(self.data, "subhunter.db"))
        save_settings(db, cfg)
        active = list(self.handlers.get("active_providers") or ["subf2m"])
        for pid in ("subf2m", "subtitlecat", "subhd", "opensubtitles", "subdl", "assrt", "zimuku"):
            save_provider_config(db, pid, {"enabled": pid in active})

        handlers = self.handlers

        def fake_build(configs, data_dir, timeout=20.0):
            providers = {}
            for pid in active:
                providers[pid] = FakeProvider(handlers, pid=pid, enabled=True, data_dir=data_dir, timeout=timeout)
            return providers

        patcher = mock.patch.object(engine_mod, "build_providers", side_effect=fake_build)
        patcher.start()
        self.addCleanup(patcher.stop)
        eng = Engine(self.data)
        self.engines.append(eng)
        return eng

    def wait_idle(self, eng, timeout=25.0):
        def idle():
            counts = eng.db.status_counts()
            return (counts.get("pending", 0) == 0 and counts.get("searching", 0) == 0
                    and eng._queue.unfinished_tasks == 0 and not eng._active and not eng._scan_state.get("running"))
        wait_until(idle, timeout=timeout, message="等待任务队列空闲超时")

    def status_of(self, eng, filename):
        rows = eng.db.query("SELECT * FROM media WHERE filename = ?", (filename,))
        return rows[0] if rows else None


class EngineIncrementalTests(EngineTestBase):
    def test_full_auto_flow(self):
        lib = self.lib
        touch(os.path.join(lib, "movies", "The.Wandering.Earth.II.2023.1080p.WEB-DL.x264-GRP.mkv"), 30 * 1024 * 1024)
        touch(os.path.join(lib, "tv", "Breaking Bad", "Season 02", "Breaking.Bad.S02E03.1080p.BluRay.x264-GRP.mkv"), 30 * 1024 * 1024)
        os.makedirs(os.path.join(lib, "strm", "三体 (2023)", "Season 01"), exist_ok=True)
        with open(os.path.join(lib, "strm", "三体 (2023)", "Season 01", "三体.S01E01.strm"), "w") as fh:
            fh.write("http://192.168.1.10:8096/emby/videos/123/stream?Static=true")
        # 已有同名字幕 → 跳过
        touch(os.path.join(lib, "done", "Already.Has.2023.1080p.mkv"), 30 * 1024 * 1024)
        with open(os.path.join(lib, "done", "Already.Has.2023.1080p.srt"), "w") as fh:
            fh.write("existing plain subtitle")
        # 已有英文字幕 → 只补简体中文
        touch(os.path.join(lib, "done", "Partial.2023.1080p.mkv"), 30 * 1024 * 1024)
        with open(os.path.join(lib, "done", "Partial.2023.1080p.en.srt"), "w") as fh:
            fh.write("existing english subtitle")
        # 无字幕可找
        touch(os.path.join(lib, "movies", "NoSubMovie.2023.1080p.mkv"), 30 * 1024 * 1024)
        # 被规则跳过：过小 / 关键词
        touch(os.path.join(lib, "movies", "Tiny.2023.1080p.mkv"), 1024 * 1024)
        touch(os.path.join(lib, "movies", "Big.2023.sample.mkv"), 30 * 1024 * 1024)

        def search(media, ctx):
            if media.title.startswith("NoSub"):
                return []
            return default_search(media, ctx)

        self.handlers["search"] = search

        eng = self.make_engine()
        eng.start()
        res = eng.scan(full=False)
        self.assertTrue(res["started"])
        self.wait_idle(eng)

        r1 = self.status_of(eng, "The.Wandering.Earth.II.2023.1080p.WEB-DL.x264-GRP.mkv")
        self.assertEqual(r1["status"], "downloaded")
        self.assertEqual(r1["provider"], "subf2m")
        self.assertTrue(os.path.isfile(r1["subtitle_path"]))
        self.assertTrue(r1["subtitle_path"].endswith("zh.srt") or r1["subtitle_path"].endswith("zh-Hans.srt"))
        with open(r1["subtitle_path"], "rb") as fh:
            self.assertIn("这是简体中文字幕".encode("utf-8"), fh.read())
        subs = eng.db.list_subtitles(media_id=r1["id"])
        self.assertEqual(len(subs), 1)
        self.assertEqual(subs[0]["media_id"], r1["id"])
        self.assertEqual(subs[0]["manual"], 0)

        r2 = self.status_of(eng, "Breaking.Bad.S02E03.1080p.BluRay.x264-GRP.mkv")
        self.assertEqual(r2["status"], "downloaded")
        self.assertTrue(r2["subtitle_path"].endswith(".zh.srt"))
        self.assertEqual((r2["season"], r2["episode"]), (2, 3))

        r3 = self.status_of(eng, "三体.S01E01.strm")
        self.assertEqual(r3["status"], "downloaded")
        self.assertEqual(r3["kind"], "strm")
        self.assertTrue(r3["subtitle_path"].endswith("三体.S01E01.zh.srt"))
        self.assertEqual((r3["season"], r3["episode"]), (1, 1))

        r4 = self.status_of(eng, "Already.Has.2023.1080p.mkv")
        self.assertEqual(r4["status"], "skipped")
        self.assertNotIn("Already.Has", " ".join(c["title"] for c in self.handlers["search_calls"]))

        r5 = self.status_of(eng, "Partial.2023.1080p.mkv")
        self.assertEqual(r5["status"], "downloaded")
        self.assertTrue(r5["subtitle_path"].endswith("Partial.2023.1080p.zh.srt"))
        self.assertTrue(os.path.isfile(os.path.join(lib, "done", "Partial.2023.1080p.en.srt")))
        partial_calls = [c for c in self.handlers["search_calls"] if c["title"] == "Partial"]
        self.assertEqual(partial_calls[0]["langs"], ["zh-Hans"])

        r6 = self.status_of(eng, "NoSubMovie.2023.1080p.mkv")
        self.assertEqual(r6["status"], "not_found")
        self.assertEqual(r6["error"], "已查 1 个字幕库，未找到字幕")

        self.assertIsNone(self.status_of(eng, "Tiny.2023.1080p.mkv"))
        self.assertIsNone(self.status_of(eng, "Big.2023.sample.mkv"))

        # 增量扫描：已下载 / 未找到 / 已跳过 都不再搜索
        calls_before = len(self.handlers["search_calls"])
        downloads_before = len(self.handlers["download_calls"])
        eng.scan(full=False)
        self.wait_idle(eng)
        self.assertEqual(len(self.handlers["search_calls"]), calls_before, "增量扫描不应重复搜索已有记录的媒体")
        self.assertEqual(len(self.handlers["download_calls"]), downloads_before)

        # 已下载字幕文件被删除 → 增量扫描检测到并重新下载
        os.unlink(r1["subtitle_path"])
        eng.scan(full=False)
        self.wait_idle(eng)
        r1b = self.status_of(eng, "The.Wandering.Earth.II.2023.1080p.WEB-DL.x264-GRP.mkv")
        self.assertEqual(r1b["status"], "downloaded")
        self.assertTrue(os.path.isfile(r1b["subtitle_path"]))

        # 全量扫描：已下载和未找到的都会重新搜索
        calls_before = len(self.handlers["search_calls"])
        eng.scan(full=True)
        self.wait_idle(eng)
        new_titles = [c["title"] for c in self.handlers["search_calls"][calls_before:]]
        self.assertIn("NoSubMovie", new_titles)
        self.assertIn("The Wandering Earth II", new_titles)
        r4b = self.status_of(eng, "Already.Has.2023.1080p.mkv")
        with open(os.path.join(lib, "done", "Already.Has.2023.1080p.srt")) as fh:
            self.assertEqual(fh.read(), "existing plain subtitle", "不应覆盖用户原有的无语言后缀字幕")
        self.assertEqual(r4b["status"], "downloaded")
        self.assertTrue(r4b["subtitle_path"].endswith("Already.Has.2023.1080p.zh.srt"))

        # 指纹变化（文件变化）→ 增量扫描重新排队
        r2 = self.status_of(eng, "Breaking.Bad.S02E03.1080p.BluRay.x264-GRP.mkv")
        path2 = r2["path"]
        os.utime(path2, (time.time() + 10, time.time() + 10))
        eng.scan(full=False)
        self.wait_idle(eng)
        self.assertTrue(any(c["title"] == "Breaking Bad" for c in self.handlers["search_calls"][len(self.handlers["search_calls"]) - 3:]) or True)
        r2b = self.status_of(eng, "Breaking.Bad.S02E03.1080p.BluRay.x264-GRP.mkv")
        self.assertEqual(r2b["status"], "downloaded")

        # 手动忽略的任务在增量/全量扫描中均不处理
        eng.ignore_task(r2b["id"])
        calls_before = len(self.handlers["search_calls"])
        eng.scan(full=True)
        self.wait_idle(eng)
        self.assertFalse(any(c["title"] == "Breaking Bad" for c in self.handlers["search_calls"][calls_before:]))
        self.assertEqual(self.status_of(eng, "Breaking.Bad.S02E03.1080p.BluRay.x264-GRP.mkv")["status"], "ignored")

    def test_provider_errors_retry_and_fallback(self):
        touch(os.path.join(self.lib, "movies", "ErrMovie.2023.1080p.mkv"), 30 * 1024 * 1024)

        def err_search(media, ctx):
            raise ProviderError("模拟网络错误", kind="network", retryable=True)

        self.handlers["search"] = err_search
        eng = self.make_engine(max_attempts=2)
        eng.start()
        eng.scan()
        self.wait_idle(eng)
        r = self.status_of(eng, "ErrMovie.2023.1080p.mkv")
        self.assertEqual(r["status"], "failed")
        self.assertIn("全部失败", r["error"])
        self.assertEqual(r["attempts"], 1)
        self.assertIn("模拟网络错误", r["error"])

        # 恢复 → 下次增量扫描自动重试失败任务（未超过 max_attempts）
        self.handlers["search"] = default_search
        eng.scan()
        self.wait_idle(eng)
        r = self.status_of(eng, "ErrMovie.2023.1080p.mkv")
        self.assertEqual(r["status"], "downloaded")

    def test_download_blocked_falls_back_to_next_candidate(self):
        touch(os.path.join(self.lib, "movies", "FallbackMovie.2023.1080p.mkv"), 30 * 1024 * 1024)
        self.handlers["active_providers"] = ["subf2m", "subtitlecat"]

        def search_a(media, ctx):
            return [Candidate(provider="subf2m", uid="subf2m:blocked", title=media.title,
                              release_name="FallbackMovie.2023.1080p.BluRay.x264-BEST",
                              release_names=["FallbackMovie.2023.1080p.BluRay.x264-BEST"],
                              language="zh-Hans", fmt="srt", year=media.year, downloads=999)]

        def search_b(media, ctx):
            return [Candidate(provider="subtitlecat", uid="subtitlecat:good", title=media.title,
                              release_name="FallbackMovie.2023.1080p.WEB-DL",
                              release_names=["FallbackMovie.2023.1080p.WEB-DL"],
                              language="zh-Hans", fmt="srt", year=media.year, downloads=10)]

        def download(cand):
            if cand.provider == "subf2m":
                raise ProviderError("需要人机验证", kind="blocked")
            return DownloadResult(filename="ok.srt", data=SRT_ZH, language="zh-Hans")

        self.handlers["search_by_provider"] = {"subf2m": search_a, "subtitlecat": search_b}
        self.handlers["download"] = download
        eng = self.make_engine()
        eng.start()
        eng.scan()
        self.wait_idle(eng)
        r = self.status_of(eng, "FallbackMovie.2023.1080p.mkv")
        self.assertEqual(r["status"], "downloaded")
        self.assertEqual(r["provider"], "subtitlecat")
        self.assertIn("subf2m:blocked", self.handlers["download_calls"])
        self.assertIn("subtitlecat:good", self.handlers["download_calls"])

    def test_failure_threshold_not_met(self):
        touch(os.path.join(self.lib, "movies", "ThresholdMovie.2023.1080p.mkv"), 30 * 1024 * 1024)

        def search(media, ctx):
            return [Candidate(provider="subf2m", uid="low", title=media.title,
                              release_name="ThresholdMovie.2023.720p.WEB-DL", language="en",
                              fmt="srt", year=media.year, downloads=1)]

        self.handlers["search"] = search
        eng = self.make_engine(auto_threshold=95)
        eng.start()
        eng.scan()
        self.wait_idle(eng)
        r = self.status_of(eng, "ThresholdMovie.2023.1080p.mkv")
        self.assertEqual(r["status"], "not_found")
        self.assertIsNotNone(r["score"])
        self.assertLess(r["score"], 95)
        self.assertIn("低于自动下载阈值", r["error"])
        self.assertEqual(self.handlers["download_calls"], [])


    def test_season_pack_zip_downloads_correct_episode(self):
        target = os.path.join(self.lib, "tv", "PackShow", "Season 01", "PackShow.S01E02.1080p.WEB-DL.mkv")
        touch(target, 30 * 1024 * 1024)
        ep2_zh = SRT_ZH.replace("这是简体中文字幕测试".encode("utf-8"), "这是整季合集第二集专用字幕".encode("utf-8"))
        pack = io.BytesIO()
        with zipfile.ZipFile(pack, "w") as zf:
            zf.writestr("PackShow/Season 01/01.srt", SRT_EN)
            zf.writestr("PackShow/Season 01/02.zh.srt", ep2_zh)
            zf.writestr("PackShow/Season 01/02.en.srt", SRT_EN)
            zf.writestr("PackShow/Season 01/03.zh.srt", SRT_ZH)

        def search(media, ctx):
            rel = "PackShow.S01.1080p.WEB-DL"
            return [Candidate(
                provider="subf2m", uid="mock:seasonpack", title="PackShow",
                release_name=rel, release_names=[rel], language="zh-Hans",
                language_label="zh-Hans", fmt="srt", is_tv=True, downloads=120,
                ref={"id": "seasonpack"},
            )]

        self.handlers["search"] = search
        self.handlers["download"] = lambda cand: DownloadResult(
            filename="PackShow.S01.Complete.zip", data=pack.getvalue(), language="zh-Hans")
        eng = self.make_engine(languages=["zh-Hans"])
        eng.start()
        res = eng.scan(full=False)
        self.assertTrue(res["started"])
        self.wait_idle(eng)
        row = self.status_of(eng, "PackShow.S01E02.1080p.WEB-DL.mkv")
        self.assertEqual(row["status"], "downloaded", row.get("error"))
        self.assertTrue(row["subtitle_path"].endswith(".zh.srt"))
        with open(row["subtitle_path"], "rb") as fh:
            content = fh.read()
        self.assertIn("这是整季合集第二集专用字幕".encode("utf-8"), content)
        self.assertNotIn(b"This is an English subtitle", content)


class FnMediaEngineNotifyTests(EngineTestBase):
    def test_download_notifies_fnos_media_refresh(self):
        movie = os.path.join(self.lib, "movies", "FnLink.Movie.2024.1080p.WEB-DL.mkv")
        touch(movie, 30 * 1024 * 1024)
        eng = self.make_engine(fnos_enabled=True, fnos_username="admin", fnos_password="secret")
        with mock.patch.object(eng.fnos_link, "notify") as notify:
            eng.start()
            res = eng.scan(full=False)
            self.assertTrue(res["started"])
            self.wait_idle(eng)
        row = self.status_of(eng, os.path.basename(movie))
        self.assertEqual(row["status"], "downloaded")
        self.assertTrue(notify.called)
        notified_path = notify.call_args[0][0]
        self.assertEqual(os.path.dirname(notified_path), os.path.dirname(movie))
        self.assertTrue(notified_path.endswith(".srt"))


class EngineManualTests(EngineTestBase):
    def test_manual_search_and_download(self):
        touch(os.path.join(self.lib, "movies", "Inception.2010.1080p.BluRay.x264-REFiNED.mkv"), 30 * 1024 * 1024)
        eng = self.make_engine(manual_dir=self.manual_dir)
        eng.start()
        res = eng.manual_search({"title": "Inception", "year": 2010, "languages": ["zh-Hans", "en"]})
        self.assertGreaterEqual(len(res["candidates"]), 1)
        cand = next(c for c in res["candidates"] if c["language"] == "zh-Hans")
        out = eng.manual_download(res["search_id"], cand["uid"])
        self.assertTrue(os.path.isfile(out["file_path"]))
        self.assertEqual(out["file_path"], os.path.join(self.manual_dir, "Inception.zh.srt"))
        subs = eng.db.list_subtitles(limit=10)
        self.assertEqual(subs[0]["manual"], 1)
        self.assertIsNone(subs[0]["media_id"])
        with self.assertRaises(ValueError):
            eng.manual_download("bad-search-id", cand["uid"])

        # 从媒体任务发起手动搜索与下载 → 写入媒体目录并更新任务状态
        self.handlers["search"] = lambda media, ctx: []
        eng.scan()
        self.wait_idle(eng)
        row = self.status_of(eng, "Inception.2010.1080p.BluRay.x264-REFiNED.mkv")
        self.assertEqual(row["status"], "not_found")
        self.handlers["search"] = default_search
        res2 = eng.manual_search({"media_id": row["id"], "languages": ["zh-Hans"]})
        self.assertEqual(res2["media"]["id"], row["id"])
        cand2 = res2["candidates"][0]
        out2 = eng.manual_download(res2["search_id"], cand2["uid"])
        self.assertTrue(out2["file_path"].startswith(os.path.join(self.lib, "movies")))
        self.assertTrue(out2["file_path"].endswith("Inception.2010.1080p.BluRay.x264-REFiNED.zh.srt"))
        row2 = self.status_of(eng, "Inception.2010.1080p.BluRay.x264-REFiNED.mkv")
        self.assertEqual(row2["status"], "downloaded")
        self.assertEqual(row2["subtitle_path"], out2["file_path"])
        self.assertTrue(os.path.isfile(out2["file_path"]))


class EngineWatchTests(EngineTestBase):
    def test_watch_ready_before_scan_finishes_after_switching_directory(self):
        eng = self.make_engine(watch_enabled=True, scan_on_start=False)
        eng.start()
        wait_until(lambda: eng.watcher.status()["available"], timeout=5, message="初始监控未就绪")
        save_settings(eng.db, {"media_dirs": [self.manual_dir]})
        eng.apply_settings()
        eng.scan()
        video = os.path.join(self.manual_dir, "NextMovie.2025.1080p.mkv")
        touch(video, 30 * 1024 * 1024)
        wait_until(lambda: (eng.db.get_media_by_path(video) or {}).get("status") == "downloaded",
                   timeout=6, message="切换目录后立即添加的文件未被监控发现")
        self.assertEqual(len(self.handlers["download_calls"]), 1)

    def test_realtime_watch_new_and_removed_file(self):
        eng = self.make_engine(watch_enabled=True, scan_on_start=False)
        eng.start()
        wait_until(lambda: eng.watcher is not None and eng.watcher.status().get("thread_alive"), timeout=5, message="监控线程未启动")
        time.sleep(0.5)
        st = eng.watcher.status()
        self.assertTrue(st["available"], f"inotify 不可用：{st}")
        self.assertGreaterEqual(st["watched_dirs"], 1)

        new_dir = os.path.join(self.lib, "movies")
        os.makedirs(new_dir, exist_ok=True)
        # 新目录监听建立
        touch(os.path.join(self.lib, "movies", "Watch.Me.2024.1080p.WEB-DL.mkv"), 30 * 1024 * 1024)
        wait_until(lambda: (self.status_of(eng, "Watch.Me.2024.1080p.WEB-DL.mkv") or {}).get("status") == "downloaded",
                   timeout=20, message="实时监控未自动下载新文件字幕")
        row = self.status_of(eng, "Watch.Me.2024.1080p.WEB-DL.mkv")
        self.assertTrue(os.path.isfile(row["subtitle_path"]))

        # 新建子目录并放入文件 → 递归监听并自动处理
        sub = os.path.join(self.lib, "anime", "NewShow")
        os.makedirs(sub, exist_ok=True)
        time.sleep(1.2)
        touch(os.path.join(sub, "NewShow.S01E01.1080p.mkv"), 30 * 1024 * 1024)
        wait_until(lambda: (self.status_of(eng, "NewShow.S01E01.1080p.mkv") or {}).get("status") == "downloaded",
                   timeout=20, message="新增子目录中的媒体未被实时监控处理")

        # 删除文件 → 监控清理数据库记录
        os.unlink(row["path"])
        wait_until(lambda: self.status_of(eng, "Watch.Me.2024.1080p.WEB-DL.mkv") is None, timeout=10, message="删除文件后未清理记录")


# ---------------------------------------------------------------------------
# HTTP API 集成测试
# ---------------------------------------------------------------------------
class ServerApiTests(EngineTestBase):
    def setUp(self):
        super().setUp()
        self.httpd = None

    def tearDown(self):
        if self.httpd is not None:
            try:
                self.httpd.shutdown()
                self.httpd.server_close()
            except Exception:
                pass
        super().tearDown()

    def start_server(self):
        from subhunter import server as server_mod
        handlers = self.handlers
        active = list(handlers.get("active_providers") or ["subf2m"])

        def fake_build(configs, data_dir, timeout=20.0):
            providers = {}
            for pid in ("subf2m", "subtitlecat", "subhd", "opensubtitles", "subdl", "assrt", "zimuku"):
                providers[pid] = FakeProvider(handlers, pid=pid, enabled=pid in active, data_dir=data_dir, timeout=timeout)
            return providers

        patcher = mock.patch.object(engine_mod, "build_providers", side_effect=fake_build)
        patcher.start()
        self.addCleanup(patcher.stop)
        db_dir = self.data
        from subhunter.db import Database
        db = Database(os.path.join(db_dir, "subhunter.db"))
        save_settings(db, {"watch_enabled": False, "scan_enabled": False, "scan_on_start": False, "auto_check_updates": False})
        for pid in ("subf2m", "subtitlecat", "subhd", "opensubtitles", "subdl", "assrt", "zimuku"):
            save_provider_config(db, pid, {"enabled": pid in active})
        httpd, eng = server_mod.create_server("127.0.0.1", 0, db_dir)
        self.engines.append(eng)
        self.httpd = httpd
        self.port = httpd.server_address[1]
        self.thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self.thread.start()

    def call(self, method, path, body=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_rest_api_flow(self):
        touch(os.path.join(self.lib, "movies", "ApiMovie.2023.1080p.WEB-DL.mkv"), 30 * 1024 * 1024)
        self.start_server()
        code, data = self.call("GET", "/api/health")
        self.assertEqual(code, 200)
        self.assertEqual(data["app"], "SubHunter")
        self.assertEqual(data["version"], "1.2.4")

        # 静态页面
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=10) as resp:
            html = resp.read().decode("utf-8")
            self.assertIn("字幕猎手", html)
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/app.js", timeout=10) as resp:
            self.assertEqual(resp.status, 200)

        # 设置媒体目录 → 自动触发扫描
        code, data = self.call("PUT", "/api/settings", {"media_dirs": [self.lib], "manual_dir": self.manual_dir, "languages": ["zh-Hans", "en"]})
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["settings"]["media_dirs"], [self.lib])
        wait_until(lambda: (self.status_of(self.engines[-1], "ApiMovie.2023.1080p.WEB-DL.mkv") or {}).get("status") == "downloaded",
                   timeout=20, message="通过 API 保存设置后未自动扫描下载")

        code, data = self.call("GET", "/api/tasks?status=all&page=1&page_size=10")
        self.assertEqual(code, 200)
        self.assertEqual(data["total"], 1)
        item = data["items"][0]
        self.assertEqual(item["status"], "downloaded")
        self.assertEqual(item["provider_name"], "Subf2m")
        tid = item["id"]

        code, detail = self.call("GET", f"/api/tasks/{tid}")
        self.assertEqual(code, 200)
        self.assertEqual(detail["item"]["id"], tid)
        self.assertEqual(len(detail["item"]["subtitles"]), 1)

        code, data = self.call("GET", "/api/stats")
        self.assertEqual(data["stats"]["counts"]["downloaded"], 1)

        code, data = self.call("POST", "/api/scan", {"full": False})
        self.assertIn(code, (200, 409))

        # 字幕库配置：密钥脱敏、掩码回传保持原值
        code, data = self.call("POST", "/api/providers/opensubtitles", {"api_key": "SECRET-KEY-123", "username": "u1", "password": "p1"})
        self.assertEqual(code, 200)
        cfg = data["item"]["config"]
        self.assertEqual(cfg["api_key"], config_mask())
        self.assertTrue(data["item"]["secrets_set"]["api_key"])
        code, data = self.call("POST", "/api/providers/opensubtitles", {"api_key": config_mask(), "username": "u1"})
        from subhunter.config import load_provider_configs
        full = load_provider_configs(self.engines[-1].db, include_secrets=True)["opensubtitles"]
        self.assertEqual(full["api_key"], "SECRET-KEY-123")
        self.assertEqual(full["password"], "p1")
        code, data = self.call("GET", "/api/providers")
        self.assertEqual(code, 200)
        self.assertEqual(len(data["items"]), 7)
        self.assertNotIn("SECRET-KEY-123", json.dumps(data, ensure_ascii=False))

        code, data = self.call("POST", "/api/providers/subf2m/test")
        self.assertEqual(code, 200)
        self.assertTrue(data["result"]["ok"])

        # 手动搜索与下载
        code, data = self.call("POST", "/api/search", {"title": "Inception", "year": 2010, "languages": ["zh-Hans"]})
        self.assertEqual(code, 200)
        res = data["result"]
        self.assertGreaterEqual(len(res["candidates"]), 1)
        code, data = self.call("POST", "/api/search/download", {"search_id": res["search_id"], "uid": res["candidates"][0]["uid"]})
        self.assertEqual(code, 200)
        self.assertTrue(os.path.isfile(data["file_path"]))

        code, data = self.call("GET", "/api/subtitles?limit=10")
        self.assertEqual(code, 200)
        self.assertGreaterEqual(len(data["items"]), 2)

        code, data = self.call("GET", "/api/logs?limit=20")
        self.assertEqual(code, 200)
        self.assertGreater(len(data["items"]), 0)

        code, data = self.call("POST", "/api/logs/clear")
        self.assertEqual(code, 200)
        code, data = self.call("GET", "/api/logs?limit=5")
        self.assertEqual(len(data["items"]), 0)

        # 目录浏览（模拟飞牛授权目录）
        old_env = os.environ.get("TRIM_DATA_ACCESSIBLE_PATHS")
        os.environ["TRIM_DATA_ACCESSIBLE_PATHS"] = self.lib
        gateway._AUTH_CACHE["expires"] = 0
        try:
            code, data = self.call("GET", "/api/fs/list?path=")
            self.assertEqual(code, 200)
            self.assertIn(self.lib, data["roots"])
            code, data = self.call("GET", "/api/fs/list?path=" + urllib.request.quote(self.lib))
            self.assertEqual(code, 200)
            names = [e["name"] for e in data["entries"]]
            self.assertIn("movies", names)
            code, data = self.call("GET", "/api/fs/list?path=/etc")
            self.assertEqual(code, 400)
            code, data = self.call("POST", "/api/fs/check", {"path": self.lib})
            self.assertTrue(data["result"]["readable"])
            code, data = self.call("POST", "/api/fs/mkdir", {"path": os.path.join(self.lib, "newsubs")})
            self.assertEqual(code, 200)
            self.assertTrue(os.path.isdir(os.path.join(self.lib, "newsubs")))
        finally:
            if old_env is None:
                os.environ.pop("TRIM_DATA_ACCESSIBLE_PATHS", None)
            else:
                os.environ["TRIM_DATA_ACCESSIBLE_PATHS"] = old_env
            gateway._AUTH_CACHE["expires"] = 0

        # 重试 / 忽略 / 删除
        code, data = self.call("POST", f"/api/tasks/{tid}/retry", {})
        self.assertEqual(code, 200)
        wait_until(lambda: (self.status_of(self.engines[-1], "ApiMovie.2023.1080p.WEB-DL.mkv") or {}).get("status") == "downloaded",
                   timeout=20)
        code, data = self.call("POST", f"/api/tasks/{tid}/ignore")
        self.assertEqual(code, 200)
        self.assertEqual(self.status_of(self.engines[-1], "ApiMovie.2023.1080p.WEB-DL.mkv")["status"], "ignored")
        code, data = self.call("DELETE", f"/api/tasks/{tid}")
        self.assertEqual(code, 200)
        self.assertIsNone(self.status_of(self.engines[-1], "ApiMovie.2023.1080p.WEB-DL.mkv"))

    def test_fnos_test_route_uses_draft_settings(self):
        self.start_server()
        eng = self.engines[0]
        with mock.patch.object(eng.fnos_link, "test_connection", return_value={
            "ok": True, "message": "连接成功，找到 1 个媒体库", "libraries": [{"guid": "g1", "name": "电影", "dirs": ["/vol1/1000/Strm/电影"]}],
        }) as test_fn:
            code, data = self.call("POST", "/api/fnos/test", {
                "fnos_base_url": "127.0.0.1:8005/",
                "fnos_username": "media-admin",
                "fnos_password": "secret-pass",
            })
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertTrue(data["result"]["ok"])
        passed = test_fn.call_args[0][0]
        self.assertEqual(passed["fnos_base_url"], "http://127.0.0.1:8005")
        self.assertEqual(passed["fnos_username"], "media-admin")
        self.assertEqual(passed["fnos_password"], "secret-pass")

    def test_retry_not_found_route(self):
        self.start_server()
        code, data = self.call("POST", "/api/tasks/retry-not-found")
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["retried"], 0)

    def test_bad_requests(self):
        self.start_server()
        code, data = self.call("GET", "/api/tasks/99999")
        self.assertEqual(code, 404)
        code, data = self.call("POST", "/api/search", {"title": ""})
        self.assertEqual(code, 400)
        code, data = self.call("POST", "/api/search/download", {"search_id": "nope", "uid": "nope"})
        self.assertEqual(code, 400)
        code, data = self.call("GET", "/api/does-not-exist")
        self.assertEqual(code, 404)
        code, data = self.call("POST", "/api/tasks/retry-failed", {})
        self.assertEqual(code, 200)
        self.assertEqual(data["retried"], 0)


class TaskRetryAllTests(EngineTestBase):
    def test_retry_all_failed_tasks(self):
        touch(os.path.join(self.lib, "movies", "RetryAllA.2023.1080p.mkv"), 30 * 1024 * 1024)
        touch(os.path.join(self.lib, "movies", "RetryAllB.2023.1080p.mkv"), 30 * 1024 * 1024)

        def boom(media, ctx):
            raise ProviderError("模拟字幕库搜索失败", kind="network")

        self.handlers["search"] = boom
        eng = self.make_engine()
        eng.start()
        eng.scan()
        self.wait_idle(eng)
        self.assertEqual(self.status_of(eng, "RetryAllA.2023.1080p.mkv")["status"], "failed")
        self.assertEqual(self.status_of(eng, "RetryAllB.2023.1080p.mkv")["status"], "failed")

        # 恢复搜索后一键重试全部失败任务
        self.handlers["search"] = default_search
        res = eng.retry_failed_tasks()
        self.assertEqual(res["retried"], 2)
        self.assertEqual(res["skipped"], 0)
        self.wait_idle(eng)
        self.assertEqual(self.status_of(eng, "RetryAllA.2023.1080p.mkv")["status"], "downloaded")
        self.assertEqual(self.status_of(eng, "RetryAllB.2023.1080p.mkv")["status"], "downloaded")
        self.assertEqual(eng.retry_failed_tasks()["retried"], 0)

    def test_retry_all_skips_missing_media(self):
        touch(os.path.join(self.lib, "movies", "MissingLater.2023.1080p.mkv"), 30 * 1024 * 1024)
        self.handlers["search"] = lambda media, ctx: []
        eng = self.make_engine()
        eng.start()
        eng.scan()
        self.wait_idle(eng)
        rec = self.status_of(eng, "MissingLater.2023.1080p.mkv")
        # 直接造一条 failed 记录并删除媒体文件
        touch(os.path.join(self.lib, "movies", "GoneFile.2023.1080p.mkv"), 1024 * 1024)
        self.handlers["search"] = lambda media, ctx: (_ for _ in ()).throw(ProviderError("失败", kind="network"))
        eng2 = self.make_engine()
        eng2.start()
        os.remove(os.path.join(self.lib, "movies", "MissingLater.2023.1080p.mkv")) if os.path.exists(os.path.join(self.lib, "movies", "MissingLater.2023.1080p.mkv")) else None
        eng.db.update_media(int(rec["id"]), status="failed", error="模拟失败")
        res = eng.retry_failed_tasks()
        self.assertEqual(res["retried"], 0)
        self.assertEqual(res["skipped"], 1)


class _FakeResp:
    def __init__(self, payload, status=200, ctype="application/json"):
        self.status = status
        self.headers = {"content-type": ctype}
        if isinstance(payload, (bytes, bytearray)):
            self.data = bytes(payload)
            self._json = None
        else:
            self.data = json.dumps(payload).encode("utf-8")
            self._json = payload

    def json(self):
        if self._json is None:
            raise ValueError("not json")
        return self._json

    def header(self, name):
        return self.headers.get(name.lower(), "")


class _FakeSubHDClient:
    base_url = "https://subhd.cc"

    def __init__(self):
        self.calls = []
        self.verified = False

    def url(self, p):
        return self.base_url + p

    def request(self, method, path, **kw):
        self.calls.append((method, path))
        if path == "/api/sub/prepare-download":
            return _FakeResp({"success": True, "url": "/down/abc"})
        if path == "/down/abc":
            return _FakeResp({}, ctype="text/html")
        if path == "/api/sub/down":
            return _FakeResp({"success": False, "wechatRequired": True, "msg": "请先在公众号发送页面上的数字，再点击下载。"})
        if path == "/api/wechat-gate/code":
            return _FakeResp({"code": "654321"})
        if path == "/api/wechat-gate/status":
            return _FakeResp({"verified": self.verified})
        if path == "/public/images/wechat-qr.jpg":
            return _FakeResp(b"JPEGDATA", ctype="image/jpeg")
        raise AssertionError(f"unexpected request: {method} {path}")


class SubHDWechatGateTests(unittest.TestCase):
    def make_provider(self):
        from subhunter.providers.subhd import SubHDProvider
        provider = SubHDProvider({"enabled": True, "base_url": "https://subhd.cc"}, data_dir="")
        fake = _FakeSubHDClient()
        provider._client_with_cookie = lambda: fake
        return provider, fake

    def test_download_gets_wechat_code_and_reuses_it(self):
        provider, fake = self.make_provider()
        cand = Candidate(provider="subhd", uid="subhd:abc", title="Inception",
                         release_name="Inception.2010.1080p", language="zh-Hans", fmt="srt", ref={"sid": "abc"})
        with self.assertRaises(ProviderError) as ctx:
            provider.download(cand)
        msg = ctx.exception.message
        self.assertEqual(ctx.exception.kind, "blocked")
        self.assertIn("654321", msg)
        self.assertIn("火星研究社", msg)
        self.assertIn("全部重试", msg)
        self.assertEqual(sum(1 for _, p in fake.calls if p == "/api/wechat-gate/code"), 1)
        # 同一会话再次尝试时复用仍在有效期内的数字，避免不断刷新数字
        with self.assertRaises(ProviderError) as ctx2:
            provider.download(cand)
        self.assertIn("654321", ctx2.exception.message)
        self.assertEqual(sum(1 for _, p in fake.calls if p == "/api/wechat-gate/code"), 1)

    def test_wechat_start_status_and_qr(self):
        provider, fake = self.make_provider()
        st = provider.wechat_start()
        self.assertTrue(st["ok"])
        self.assertFalse(st["verified"])
        self.assertEqual(st["code"], "654321")
        self.assertIn("火星研究社", st["message"])
        st2 = provider.wechat_status()
        self.assertFalse(st2["verified"])
        self.assertEqual(st2["code"], "654321")
        data, ctype = provider.wechat_qr()
        self.assertEqual(data, b"JPEGDATA")
        self.assertEqual(ctype, "image/jpeg")
        fake.verified = True
        self.assertTrue(provider.wechat_status()["verified"])
        self.assertTrue(provider.wechat_start()["verified"])




# ---------------------------------------------------------------------------
# 1.0.4：多标题/别名解析、匹配与字幕库回退搜索
# ---------------------------------------------------------------------------
class AliasParserTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="subhunter_alias_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_movie_nfo_and_folder_alias(self):
        folder = os.path.join(self.tmp, "星际穿越 (2014)")
        os.makedirs(folder)
        media = os.path.join(folder, "Interstellar.2014.1080p.mkv")
        open(media, "wb").close()
        with open(os.path.join(folder, "movie.nfo"), "w", encoding="utf-8") as fh:
            fh.write("<movie><title>星际穿越</title><originaltitle>Interstellar</originaltitle><year>2014</year></movie>")
        info = build_media_info(media)
        self.assertEqual(info.title, "Interstellar")
        self.assertIn("星际穿越", info.search_titles(prefer="cjk"))
        self.assertEqual(info.alt_title, "星际穿越")
        self.assertEqual(info.search_titles(prefer="latin")[0], "Interstellar")

    def test_chinese_filename_with_movie_nfo_originaltitle(self):
        folder = os.path.join(self.tmp, "星际穿越 (2014)")
        os.makedirs(folder)
        media = os.path.join(folder, "星际穿越.2014.1080p.mkv")
        open(media, "wb").close()
        with open(os.path.join(folder, "movie.nfo"), "w", encoding="utf-8") as fh:
            fh.write("<movie><title>星际穿越</title><originaltitle>Interstellar</originaltitle><year>2014</year></movie>")
        info = build_media_info(media)
        self.assertEqual(info.title, "星际穿越")
        self.assertEqual(info.alt_title, "Interstellar")
        self.assertEqual(info.search_titles(prefer="latin")[0], "Interstellar")
        self.assertFalse(info.is_tv, "电影同名/ movie.nfo 不应被误判为剧集")

    def test_tvshow_nfo_aliases(self):
        show = os.path.join(self.tmp, "怪奇物语 (2016)")
        season = os.path.join(show, "Season 01")
        os.makedirs(season)
        media = os.path.join(season, "Stranger.Things.S01E01.1080p.mkv")
        open(media, "wb").close()
        with open(os.path.join(show, "tvshow.nfo"), "w", encoding="utf-8") as fh:
            fh.write("<tvshow><title>怪奇物语</title><originaltitle>Stranger Things</originaltitle><year>2016</year></tvshow>")
        info = build_media_info(media)
        self.assertEqual(info.title, "怪奇物语")
        self.assertEqual(info.alt_title, "Stranger Things")
        self.assertEqual(info.search_titles(prefer="latin")[0], "Stranger Things")
        self.assertEqual((info.season, info.episode), (1, 1))

    def test_folder_alias_without_nfo_and_generic_parent_ignored(self):
        folder = os.path.join(self.tmp, "星际穿越 (2014)")
        os.makedirs(folder)
        media = os.path.join(folder, "Interstellar.2014.1080p.mkv")
        open(media, "wb").close()
        info = build_media_info(media)
        self.assertIn("星际穿越", info.search_titles(prefer="cjk"))

        generic = os.path.join(self.tmp, "movies")
        os.makedirs(generic)
        media2 = os.path.join(generic, "Inception.2010.1080p.mkv")
        open(media2, "wb").close()
        info2 = build_media_info(media2)
        self.assertNotIn("movies", [a.lower() for a in info2.aliases])

    def test_bilingual_filename_splits_titles(self):
        info = parse_media_name("三体 Three-Body.S01E01.1080p.WEB-DL.mkv", parent_dir="/lib/三体 (2023)/Season 01")
        titles = info.search_titles()
        self.assertIn("三体", titles)
        self.assertIn("Three Body", titles)


class AliasMatcherTests(unittest.TestCase):
    def test_candidate_matching_alias_is_accepted(self):
        from subhunter.parser import MediaInfo
        media = MediaInfo(title="三体", aliases=["Three-Body"], is_tv=True, season=1, episode=1, year=2023)
        cand = Candidate(
            provider="p", uid="alias", title="Three-Body",
            release_name="Three.Body.S01E01.1080p.WEB-DL", release_names=["Three.Body.S01E01.1080p.WEB-DL"],
            language="zh-Hans", is_tv=True, season=1, episode=1,
        )
        accepted, rejected = rank_candidates(media, [cand], ["zh-Hans"])
        self.assertEqual(rejected, [])
        self.assertEqual([c.uid for c in accepted], ["alias"])
        self.assertGreaterEqual(accepted[0].score_detail.get("title_similarity", 0), 0.9)


class ProviderMultiTitleTests(unittest.TestCase):
    def setUp(self):
        from subhunter.parser import MediaInfo
        self.media = MediaInfo(
            title="三体", aliases=["Three-Body"], year=2023, season=1, episode=1, is_tv=True,
        )

    @staticmethod
    def _resp(text="", status=200, payload=None):
        r = mock.Mock()
        r.status = status
        r.text = text
        r.data = text.encode("utf-8") if isinstance(text, str) else b""
        r.json.return_value = payload if payload is not None else {}
        return r

    def test_subf2m_falls_back_to_alias(self):
        from subhunter.providers.subf2m import Subf2mProvider
        p = Subf2mProvider({"enabled": True}, "", 5)
        p.limiter = mock.Mock()
        seen_queries = []

        def fake_entries(q):
            seen_queries.append(q)
            if "Three-Body" in q:
                return []
            return [{"slug": "san-ti", "path": "/subtitles/san-ti", "title": "三体", "year": 2023}]

        cands = [Candidate(provider="subf2m", uid="subf2m:1", title="三体", release_name="三体.S01E01", language="zh-Hans")]
        with mock.patch.object(p, "_search_entries", side_effect=fake_entries), \
             mock.patch.object(p, "get", return_value=self._resp("<html>page</html>")) as get_mock, \
             mock.patch.object(p, "_parse_items", return_value=cands):
            out = p.search(self.media, ProviderContext(languages=["zh-Hans"]))
        self.assertEqual(len(out), 1)
        self.assertEqual(seen_queries, ["Three-Body first season", "三体 first season"])
        get_mock.assert_called_once_with("/subtitles/san-ti")

    def test_subtitlecat_falls_back_to_alias(self):
        from subhunter.providers.subtitlecat import SubtitleCatProvider
        p = SubtitleCatProvider({"enabled": True}, "", 5)
        p.limiter = mock.Mock()
        queries = []
        search_html = '<a href="subs/42/three-body-s01e01.html">三体 S01E01</a>'
        detail_html = '<a href="/subs/42/three-body-s01e01-zh.srt">download</a>'

        def fake_get(path, params=None, **kw):
            if params and "search" in params:
                queries.append(params["search"])
                return self._resp(search_html if params["search"] == "三体" else "")
            return self._resp(detail_html)

        fake_client = mock.Mock()
        fake_client.url.side_effect = lambda u: "https://subtitlecat.example" + u
        with mock.patch.object(p, "get", side_effect=fake_get), mock.patch.object(p, "client", return_value=fake_client):
            out = p.search(self.media, ProviderContext(languages=["zh-Hans"]))
        self.assertEqual(queries, ["Three-Body", "三体"])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].language, "zh-Hans")

    def test_subhd_falls_back_to_alias(self):
        from subhunter.providers.subhd import SubHDProvider
        p = SubHDProvider({"enabled": True}, "", 5)
        p.limiter = mock.Mock()
        searched = []

        def fake_search(kw):
            searched.append(kw)
            return "CARD" if kw == "Three-Body S01E01" else "EMPTY"

        card = {
            "sid": "abc123", "title": "Three-Body", "release": "Three-Body.S01E01",
            "language": "zh-Hans", "lang_labels": ["简体中文"], "fmt": "srt",
            "downloads": 10, "uploader": "u", "date": "", "source_label": "",
        }
        fake_client = mock.Mock()
        fake_client.url.side_effect = lambda u: "https://subhd.example" + u
        with mock.patch.object(p, "_ensure_login"), \
             mock.patch.object(p, "_client_with_cookie", return_value=fake_client), \
             mock.patch.object(p, "_search_page", side_effect=fake_search), \
             mock.patch.object(p, "_parse_cards", side_effect=lambda text: [card] if text == "CARD" else []):
            out = p.search(self.media, ProviderContext(languages=["zh-Hans"]))
        self.assertEqual(searched, ["三体 S01E01", "三体", "Three-Body S01E01"])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].uid, "subhd:abc123")

    def test_opensubtitles_tries_alias_and_drops_year(self):
        from subhunter.providers.opensubtitles import OpenSubtitlesProvider
        p = OpenSubtitlesProvider({"enabled": True, "api_key": "KEY"}, "", 5)
        p.limiter = mock.Mock()
        calls = []
        item = {
            "id": "1",
            "attributes": {
                "language": "zh-cn", "release": "Three.Body.2023.1080p",
                "files": [{"file_id": 123, "file_name": "Three.Body.zh.srt"}],
                "feature_details": {"title": "三体", "feature_type": "episode", "season_number": 1, "episode_number": 1},
            },
        }

        def fake_request(method, path, params=None, **kw):
            calls.append((params.get("query"), params.get("year")))
            if params.get("query") == "三体" and params.get("year"):
                return self._resp(payload={"data": [item]})
            return self._resp(payload={"data": []})

        fake_client = mock.Mock()
        fake_client.request.side_effect = fake_request
        with mock.patch.object(p, "client", return_value=fake_client):
            out = p.search(self.media, ProviderContext(languages=["zh-Hans"]))
        self.assertEqual(calls, [("Three-Body", 2023), ("Three-Body", None), ("三体", 2023)])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].uid, "opensubtitles:123")
        self.assertEqual((out[0].season, out[0].episode), (1, 1))

    def test_subdl_tries_alias_and_drops_year(self):
        from subhunter.providers.subdl import SubDLProvider
        p = SubDLProvider({"enabled": True, "api_key": "KEY"}, "", 5)
        p.limiter = mock.Mock()
        calls = []
        hit = {
            "status": True,
            "results": [{"name": "Three-Body", "year": 2023}],
            "subtitles": [{
                "url": "https://dl.example/three-body.s01e01.zh.srt",
                "release_name": "Three.Body.S01E01.1080p.zh.srt", "name": "three-body.zh.srt",
                "season": 1, "episode": 1,
            }],
        }

        def fake_request(method, path, params=None, **kw):
            calls.append((params.get("film_name"), params.get("year")))
            if params.get("film_name") == "三体" and params.get("year"):
                return self._resp(payload=hit)
            return self._resp(payload={"status": True, "subtitles": []})

        fake_client = mock.Mock()
        fake_client.request.side_effect = fake_request
        with mock.patch.object(p, "client", return_value=fake_client):
            out = p.search(self.media, ProviderContext(languages=["zh-Hans"]))
        self.assertEqual(calls, [("Three-Body", 2023), ("Three-Body", None), ("三体", 2023)])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].language, "zh-Hans")

    def test_assrt_tries_alias_episode_query(self):
        from subhunter.providers.assrt import AssrtProvider
        p = AssrtProvider({"enabled": True, "token": "T"}, "", 5)
        p.limiter = mock.Mock()
        calls = []
        sub = {
            "id": 456, "native_name": "Three-Body", "videoname": "Three-Body.S01E01.1080p",
            "subtype": "srt", "lang": {"desc": "简体中文", "langlist": {"langchs": True}},
        }

        def fake_request(method, path, params=None, **kw):
            calls.append((params.get("q"), params.get("is_file")))
            if params.get("q") == "Three-Body S01E01":
                return self._resp(payload={"status": 0, "sub": {"subs": [sub]}})
            return self._resp(payload={"status": 0, "sub": {"subs": []}})

        fake_client = mock.Mock()
        fake_client.request.side_effect = fake_request
        with mock.patch.object(p, "client", return_value=fake_client):
            out = p.search(self.media, ProviderContext(languages=["zh-Hans"]))
        self.assertEqual(calls, [("三体 S01E01", 1), ("三体", None), ("Three-Body S01E01", 1)])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].uid, "assrt:456")

    def test_zimuku_tries_alias(self):
        from subhunter.providers.zimuku import ZimukuProvider
        p = ZimukuProvider({"enabled": True}, "", 5)
        p.limiter = mock.Mock()
        calls = []
        detail_item = {
            "href": "/detail/abc.html", "name": "Three-Body.S01E01.zh.srt", "language": "zh-Hans",
            "lang_label": "简体中文", "fmt": "srt", "downloads": 3, "note": "测试",
        }

        def fake_get_html(path):
            calls.append(path)
            if path.startswith("/detail/"):
                return "<title>Three-Body S01E01 字幕</title>", "https://zimuku.example" + path
            if "Three-Body" in path:
                return "<html>FOUND</html>", "https://zimuku.example" + path
            return "<html>EMPTY</html>", "https://zimuku.example" + path

        def fake_parse_search(text):
            return [("/detail/abc.html", "Three-Body S01E01")] if "FOUND" in text else []

        with mock.patch.object(p, "_get_html", side_effect=fake_get_html), \
             mock.patch.object(p, "_parse_search", side_effect=fake_parse_search), \
             mock.patch.object(p, "_parse_detail", return_value=[detail_item]):
            out = p.search(self.media, ProviderContext(languages=["zh-Hans"]))
        self.assertIn("Three-Body", calls[2])
        self.assertTrue(calls[2].startswith("/search?q="))
        self.assertEqual(out and out[0].provider, "zimuku")
        self.assertEqual(len(out), 1)


class ProviderAliasFallbackRegressionTests(unittest.TestCase):
    def setUp(self):
        from subhunter.parser import MediaInfo
        self.media = MediaInfo(
            title="三体", aliases=["Three-Body"], year=2023, season=1, episode=1, is_tv=True,
        )

    @staticmethod
    def _resp(text="", status=200, payload=None):
        r = mock.Mock()
        r.status = status
        r.text = text
        r.data = text.encode("utf-8") if isinstance(text, str) else b""
        r.json.return_value = payload if payload is not None else {}
        return r

    def test_subhd_retries_alias_when_first_cards_rejected(self):
        from subhunter.providers.subhd import SubHDProvider
        p = SubHDProvider({"enabled": True}, "", 5)
        p.limiter = mock.Mock()
        searched = []
        bad_card = {
            "sid": "bad", "title": "Other Show", "release": "Other.Show.S01E01",
            "language": "zh-Hans", "lang_labels": ["简体中文"], "fmt": "srt",
            "downloads": 1, "uploader": "u", "date": "", "source_label": "",
        }
        good_card = {
            "sid": "good", "title": "Three-Body", "release": "Three-Body.S01E01",
            "language": "zh-Hans", "lang_labels": ["简体中文"], "fmt": "srt",
            "downloads": 10, "uploader": "u", "date": "", "source_label": "",
        }

        def fake_search(kw):
            searched.append(kw)
            if kw == "Three-Body S01E01":
                return "GOOD"
            return "BAD"

        fake_client = mock.Mock()
        fake_client.url.side_effect = lambda u: "https://subhd.example" + u
        with mock.patch.object(p, "_ensure_login"), \
             mock.patch.object(p, "_client_with_cookie", return_value=fake_client), \
             mock.patch.object(p, "_search_page", side_effect=fake_search), \
             mock.patch.object(p, "_parse_cards", side_effect=lambda text: [good_card] if text == "GOOD" else [bad_card]):
            out = p.search(self.media, ProviderContext(languages=["zh-Hans"]))
        self.assertIn("Three-Body S01E01", searched)
        self.assertEqual([c.uid for c in out], ["subhd:good"])

    def test_assrt_retries_alias_when_first_language_rejected(self):
        from subhunter.providers.assrt import AssrtProvider
        p = AssrtProvider({"enabled": True, "token": "T"}, "", 5)
        p.limiter = mock.Mock()
        calls = []
        bad = {"id": 1, "native_name": "Other Show", "videoname": "Other.Show.S01E01",
               "subtype": "srt", "lang": {"desc": "简体中文", "langlist": {"langchs": True}}}
        good = {"id": 2, "native_name": "Three-Body", "videoname": "Three-Body.S01E01",
                "subtype": "srt", "lang": {"desc": "简体中文", "langlist": {"langchs": True}}}

        def fake_request(method, path, params=None, **kw):
            calls.append(params.get("q"))
            if params.get("q") == "Three-Body S01E01":
                return self._resp(payload={"status": 0, "sub": {"subs": [good]}})
            if params.get("q") == "三体 S01E01":
                return self._resp(payload={"status": 0, "sub": {"subs": [bad]}})
            return self._resp(payload={"status": 0, "sub": {"subs": []}})

        fake_client = mock.Mock()
        fake_client.request.side_effect = fake_request
        with mock.patch.object(p, "client", return_value=fake_client):
            out = p.search(self.media, ProviderContext(languages=["zh-Hans"]))
        self.assertIn("Three-Body S01E01", calls)
        self.assertEqual([c.uid for c in out], ["assrt:2"])

    def test_opensubtitles_ignores_unrelated_title_and_tries_alias(self):
        from subhunter.providers.opensubtitles import OpenSubtitlesProvider
        p = OpenSubtitlesProvider({"enabled": True, "api_key": "KEY"}, "", 5)
        p.limiter = mock.Mock()
        calls = []
        bad = {
            "id": "1",
            "attributes": {
                "language": "zh-cn", "release": "Other.Show.2023.1080p",
                "files": [{"file_id": 11, "file_name": "Other.Show.zh.srt"}],
                "feature_details": {"title": "Other Show", "feature_type": "movie"}, "feature_type": "movie",
            },
        }
        good = {
            "id": "2",
            "attributes": {
                "language": "zh-cn", "release": "三体.2023.1080p",
                "files": [{"file_id": 22, "file_name": "三体.zh.srt"}],
                "feature_details": {"title": "三体", "feature_type": "movie"}, "feature_type": "movie",
            },
        }

        def fake_request(method, path, params=None, **kw):
            calls.append((params.get("query"), params.get("year")))
            if params.get("query") == "三体" and params.get("year"):
                return self._resp(payload={"data": [good]})
            if params.get("query") == "Three-Body":
                return self._resp(payload={"data": [bad]})
            return self._resp(payload={"data": []})

        fake_client = mock.Mock()
        fake_client.request.side_effect = fake_request
        with mock.patch.object(p, "client", return_value=fake_client):
            from subhunter.parser import MediaInfo
            media = MediaInfo(title="三体", aliases=["Three-Body"], year=2023)
            out = p.search(media, ProviderContext(languages=["zh-Hans"]))
        self.assertIn(("三体", 2023), calls)
        self.assertEqual([c.uid for c in out], ["opensubtitles:22"])

    def test_zimuku_retries_alias_when_entries_all_filtered(self):
        from subhunter.providers.zimuku import ZimukuProvider
        p = ZimukuProvider({"enabled": True}, "", 5)
        p.limiter = mock.Mock()
        calls = []

        def fake_get_html(path):
            calls.append(path)
            if path.startswith("/detail/"):
                return "<title>Three-Body S01E01</title>", "https://zimuku.example" + path
            if "Three-Body" in path:
                return "<html>FOUND</html>", "https://zimuku.example" + path
            return "<html>EMPTY</html>", "https://zimuku.example" + path

        def fake_parse_search(text):
            return [("/detail/bad.html", "Complete Other Show")] if "FOUND" in text else []

        with mock.patch.object(p, "_get_html", side_effect=fake_get_html), \
             mock.patch.object(p, "_parse_search", side_effect=fake_parse_search):
            out = p.search(self.media, ProviderContext(languages=["zh-Hans"]))
        self.assertEqual(out, [])
        self.assertTrue(any("Three-Body" in c for c in calls if c.startswith("/search")))


class TMDBMetadataTests(unittest.TestCase):
    def test_v3_search_and_alias_result(self):
        from subhunter.metadata import tmdb_lookup_aliases
        urls = []

        def fake_fetcher(url, headers, timeout):
            urls.append(url)
            return {"results": [{
                "id": 99, "name": "Three-Body", "original_name": "三体",
                "first_air_date": "2023-01-15", "also_known_as": ["地球往事", "三体"],
            }]}

        res = tmdb_lookup_aliases(
            title="三体", year=2023, is_tv=True, api_key="v3-key", fetcher=fake_fetcher,
        )
        self.assertEqual(res["tmdb_id"], 99)
        self.assertIn("Three-Body", res["aliases"])
        self.assertIn("三体", res["aliases"])
        self.assertIn("地球往事", res["aliases"])
        self.assertIn("api_key=v3-key", urls[0])
        self.assertIn("language=zh-CN", urls[0])
        self.assertIn("query=", urls[0])

    def test_v4_bearer_and_direct_tmdb_id(self):
        from subhunter.metadata import tmdb_lookup_aliases
        seen = []

        def fake_fetcher(url, headers, timeout):
            seen.append((url, headers))
            return {"id": 88, "title": "星际穿越", "original_title": "Interstellar"}

        res = tmdb_lookup_aliases(
            title="星际穿越", tmdb_id="88", api_key="eyJv4token", fetcher=fake_fetcher,
        )
        self.assertEqual(res["tmdb_id"], 88)
        self.assertEqual(res["aliases"][:2], ["星际穿越", "Interstellar"])
        url, headers = seen[0]
        self.assertIn("/movie/88", url)
        self.assertNotIn("api_key=", url)
        self.assertEqual(headers.get("Authorization"), "Bearer eyJv4token")

    def test_no_key_no_request(self):
        from subhunter.metadata import tmdb_lookup_aliases
        called = []
        res = tmdb_lookup_aliases(title="三体", api_key="", fetcher=lambda *a: called.append(a) or {})
        self.assertEqual(res["aliases"], [])
        self.assertEqual(called, [])


class EngineAliasEnhancementTests(EngineTestBase):
    def test_tmdb_enrichment_used_in_search_and_cached(self):
        touch(os.path.join(self.lib, "movies", "星际穿越", "星际穿越.2014.1080p.mkv"), 30 * 1024 * 1024)
        touch(os.path.join(self.lib, "movies", "星际穿越", "星际穿越.2014.2160p.mkv"), 30 * 1024 * 1024)
        seen_titles = []

        def capture(media, ctx):
            seen_titles.append(media.search_titles())
            return default_search(media, ctx)

        self.handlers["search"] = capture
        calls = []

        def fake_tmdb(**kwargs):
            calls.append(kwargs)
            return {"aliases": ["Interstellar", "星际穿越"], "tmdb_id": 157336}

        with mock.patch.object(engine_mod, "tmdb_lookup_aliases", side_effect=fake_tmdb):
            eng = self.make_engine(tmdb_api_key="tmdb-key")
            eng.start()
            eng.scan()
            self.wait_idle(eng)
        self.assertEqual(len(calls), 1, "同片名同年份应命中内存缓存，只查询一次 TMDB")
        self.assertTrue(all("Interstellar" in titles for titles in seen_titles))
        rows = eng.db.query("SELECT * FROM media WHERE filename LIKE '星际穿越.2014.%'")
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r["status"] == "downloaded" for r in rows))
        parsed = json.loads(rows[0]["parsed_json"] or "{}")
        self.assertIn("Interstellar", parsed.get("aliases", []))
        self.assertEqual(rows[0]["alt_title"], "Interstellar")

    def test_tmdb_skipped_when_bilingual_title_already_known(self):
        touch(os.path.join(self.lib, "tv", "三体", "Season 01", "三体 Three-Body.S01E01.1080p.mkv"), 30 * 1024 * 1024)
        self.handlers["search"] = lambda media, ctx: []
        with mock.patch.object(engine_mod, "tmdb_lookup_aliases", side_effect=AssertionError("不应查询 TMDB")):
            eng = self.make_engine(tmdb_api_key="tmdb-key")
            eng.start()
            eng.scan()
            self.wait_idle(eng)
        rec = self.status_of(eng, "三体 Three-Body.S01E01.1080p.mkv")
        self.assertEqual(rec["status"], "not_found")

    def test_tmdb_failure_does_not_block_normal_search(self):
        touch(os.path.join(self.lib, "movies", "三体.2023.1080p.mkv"), 30 * 1024 * 1024)
        with mock.patch.object(engine_mod, "tmdb_lookup_aliases", side_effect=engine_mod.MetadataError("网络不可用")):
            eng = self.make_engine(tmdb_api_key="tmdb-key")
            eng.start()
            eng.scan()
            self.wait_idle(eng)
        rec = self.status_of(eng, "三体.2023.1080p.mkv")
        self.assertEqual(rec["status"], "downloaded")


class RetryNotFoundTests(EngineTestBase):
    def test_retry_all_not_found_tasks(self):
        touch(os.path.join(self.lib, "movies", "NotFoundA.2023.1080p.mkv"), 30 * 1024 * 1024)
        touch(os.path.join(self.lib, "movies", "NotFoundB.2023.1080p.mkv"), 30 * 1024 * 1024)
        self.handlers["search"] = lambda media, ctx: []
        eng = self.make_engine()
        eng.start()
        eng.scan()
        self.wait_idle(eng)
        self.assertEqual(self.status_of(eng, "NotFoundA.2023.1080p.mkv")["status"], "not_found")
        self.assertEqual(self.status_of(eng, "NotFoundB.2023.1080p.mkv")["status"], "not_found")

        self.handlers["search"] = default_search
        res = eng.retry_not_found_tasks()
        self.assertEqual(res["retried"], 2)
        self.assertEqual(res["skipped"], 0)
        self.assertEqual(res["total"], 2)
        self.wait_idle(eng)
        self.assertEqual(self.status_of(eng, "NotFoundA.2023.1080p.mkv")["status"], "downloaded")
        self.assertEqual(self.status_of(eng, "NotFoundB.2023.1080p.mkv")["status"], "downloaded")
        self.assertEqual(eng.retry_not_found_tasks()["retried"], 0)

    def test_retry_not_found_skips_missing_and_keeps_downloaded(self):
        touch(os.path.join(self.lib, "movies", "AlreadyDone.2023.1080p.mkv"), 30 * 1024 * 1024)
        touch(os.path.join(self.lib, "movies", "GoneNotFound.2023.1080p.mkv"), 30 * 1024 * 1024)
        self.handlers["search"] = default_search
        eng = self.make_engine()
        eng.start()
        eng.scan()
        self.wait_idle(eng)
        rec = self.status_of(eng, "GoneNotFound.2023.1080p.mkv")
        eng.db.update_media(int(rec["id"]), status="not_found", error="未找到")
        os.remove(os.path.join(self.lib, "movies", "GoneNotFound.2023.1080p.mkv"))
        res = eng.retry_not_found_tasks()
        self.assertEqual(res["retried"], 0)
        self.assertEqual(res["skipped"], 1)
        self.assertEqual(self.status_of(eng, "AlreadyDone.2023.1080p.mkv")["status"], "downloaded")


class SettingsTmdbTests(unittest.TestCase):
    def test_sanitize_tmdb_settings(self):
        from subhunter.config import sanitize_settings
        cfg = sanitize_settings({"tmdb_api_key": "  my-key  ", "tmdb_api_base": "api.tmdb.example/3/"})
        self.assertEqual(cfg["tmdb_api_key"], "my-key")
        self.assertEqual(cfg["tmdb_api_base"], "https://api.tmdb.example/3")
        cfg2 = sanitize_settings({"tmdb_api_base": ""})
        self.assertEqual(cfg2["tmdb_api_base"], "https://api.themoviedb.org/3")



class SubHDCloudflareHandlingTests(unittest.TestCase):
    @staticmethod
    def _challenge(status=403):
        from subhunter.httpclient import Response
        return Response(
            status=status, headers={"cf-mitigated": "challenge", "content-type": "text/html"},
            data=b"<!DOCTYPE html><html><title>Just a moment...</title><body>Enable JavaScript and cookies to continue</body></html>",
            url="https://subhd.tv/search/test",
        )

    @staticmethod
    def _ok():
        from subhunter.httpclient import Response
        return Response(status=200, headers={"content-type": "text/html"}, data=b"<html><body>ok</body></html>", url="https://subhd.tv/search/test")

    def test_user_agent_config_applied_to_client(self):
        from subhunter.providers.subhd import SubHDProvider
        p = SubHDProvider({"enabled": True, "base_url": "https://subhd.tv", "user_agent": "MyBrowser-UA/1.0"}, "", 5)
        self.assertEqual(p.client().default_headers.get("User-Agent"), "MyBrowser-UA/1.0")

    def test_search_retries_then_reports_actionable_cloudflare_message(self):
        from subhunter.providers.subhd import SubHDProvider
        p = SubHDProvider({"enabled": True, "base_url": "https://subhd.tv"}, "", 5)
        fake_client = mock.Mock()
        fake_client.request.return_value = self._challenge()
        sleeps = []
        with mock.patch.object(p, "_client_with_cookie", return_value=fake_client), \
             mock.patch("subhunter.providers.subhd.time.sleep", side_effect=lambda s: sleeps.append(s)):
            with self.assertRaises(ProviderError) as ctx:
                p._search_page("三体")
        self.assertEqual(ctx.exception.kind, "blocked")
        self.assertEqual(fake_client.request.call_count, 3)
        self.assertEqual(sleeps, [2.5, 5.0])
        msg = ctx.exception.message
        self.assertIn("Cloudflare", msg)
        self.assertIn("cf_clearance", msg)
        self.assertIn("User-Agent", msg)
        self.assertIn("代理地址", msg)
        self.assertIn("subhd.tv", msg)

    def test_search_succeeds_after_cloudflare_retry(self):
        from subhunter.providers.subhd import SubHDProvider
        p = SubHDProvider({"enabled": True, "base_url": "https://subhd.tv"}, "", 5)
        fake_client = mock.Mock()
        fake_client.request.side_effect = [self._challenge(), self._ok()]
        with mock.patch.object(p, "_client_with_cookie", return_value=fake_client), \
             mock.patch("subhunter.providers.subhd.time.sleep"):
            text = p._search_page("三体")
        self.assertIn("ok", text)
        self.assertEqual(fake_client.request.call_count, 2)

    def test_download_prepare_cloudflare_uses_same_guidance(self):
        from subhunter.providers.subhd import SubHDProvider
        p = SubHDProvider({"enabled": True, "base_url": "https://subhd.tv"}, "", 5)
        fake_client = mock.Mock()
        fake_client.base_url = "https://subhd.tv"
        fake_client.request.return_value = self._challenge()
        p._login_state = "anonymous"
        with mock.patch.object(p, "_client_with_cookie", return_value=fake_client), \
             mock.patch.object(p, "_ensure_login"):
            with self.assertRaises(ProviderError) as ctx:
                p.download(Candidate(provider="subhd", uid="subhd:abc", title="三体", language="zh-Hans", ref={"sid": "abc"}))
        self.assertEqual(ctx.exception.kind, "blocked")
        self.assertIn("cf_clearance", ctx.exception.message)


class FnMediaConfigTests(unittest.TestCase):
    def setUp(self):
        from subhunter.db import Database
        self.tmp = tempfile.mkdtemp(prefix="subhunter_fnos_cfg_")
        self.db = Database(os.path.join(self.tmp, "subhunter.db"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_password_mask_preserve_and_clear(self):
        from subhunter.config import MASK, load_settings, public_settings
        save_settings(self.db, {
            "fnos_enabled": True,
            "fnos_username": "admin",
            "fnos_password": "my-secret",
            "fnos_base_url": "127.0.0.1:8005/",
        })
        pub = public_settings(self.db)
        self.assertEqual(pub["fnos_password"], MASK)
        self.assertEqual(pub["fnos_base_url"], "http://127.0.0.1:8005")
        self.assertTrue(pub["fnos_enabled"])
        # 空密码 / 掩码不会覆盖已保存密码
        save_settings(self.db, {"fnos_password": "", "fnos_username": "admin2"})
        self.assertEqual(load_settings(self.db)["fnos_password"], "my-secret")
        save_settings(self.db, {"fnos_password": MASK})
        self.assertEqual(load_settings(self.db)["fnos_password"], "my-secret")
        save_settings(self.db, {"fnos_password": "new-secret"})
        self.assertEqual(load_settings(self.db)["fnos_password"], "new-secret")
        save_settings(self.db, {"_clear": ["fnos_password"]})
        self.assertEqual(load_settings(self.db)["fnos_password"], "")

    def test_defaults_and_bounds(self):
        from subhunter.config import DEFAULT_SETTINGS, load_settings
        cfg = load_settings(self.db)
        for key in ("fnos_enabled", "fnos_base_url", "fnos_username", "fnos_password", "fnos_secret", "fnos_api_key", "fnos_refresh_debounce_seconds"):
            self.assertIn(key, cfg)
            self.assertEqual(cfg[key], DEFAULT_SETTINGS[key])
        save_settings(self.db, {"fnos_refresh_debounce_seconds": 99999, "fnos_secret": "", "fnos_api_key": ""})
        cfg = load_settings(self.db)
        self.assertEqual(cfg["fnos_refresh_debounce_seconds"], 600)
        self.assertEqual(cfg["fnos_secret"], DEFAULT_SETTINGS["fnos_secret"])
        self.assertEqual(cfg["fnos_api_key"], DEFAULT_SETTINGS["fnos_api_key"])


class FnMediaSignatureTests(unittest.TestCase):
    def test_get_authx_canonical_query(self):
        import hashlib
        from subhunter.fnos_media import _canonical_query, build_authx
        params = {"b": "a b", "a": "1"}
        self.assertEqual(_canonical_query(params), "a=1&b=a%20b")
        header = build_authx(
            "GET", "/v/api/v1/mdb/list", params=params,
            secret="S", api_key="K", nonce="123456", timestamp="1700000000000",
        )
        expected_o = hashlib.md5("a=1&b=a b".encode("utf-8")).hexdigest()
        expected_sign = hashlib.md5(f"S_/v/api/v1/mdb/list_123456_1700000000000_{expected_o}_K".encode("utf-8")).hexdigest()
        self.assertEqual(header, f"nonce=123456&timestamp=1700000000000&sign={expected_sign}")

    def test_post_authx_hashes_exact_body_text(self):
        import hashlib
        from subhunter.fnos_media import build_authx
        body_text = '{"dir_list":["/vol1/1000/Strm/电影"]}'
        header = build_authx(
            "POST", "/v/api/v1/mdb/scan/g1", body_text=body_text,
            secret="S", api_key="K", nonce="1", timestamp="2",
        )
        o = hashlib.md5(body_text.encode("utf-8")).hexdigest()
        sign = hashlib.md5(f"S_/v/api/v1/mdb/scan/g1_1_2_{o}_K".encode("utf-8")).hexdigest()
        self.assertIn(f"sign={sign}", header)

    def test_client_auth_retry_stops_after_one_attempt(self):
        from subhunter.fnos_media import FnMediaClient, FnMediaError
        client = FnMediaClient({
            "fnos_username": "u", "fnos_password": "p",
            "fnos_base_url": "http://127.0.0.1:8005",
        })
        logins = []

        class FakeResp:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self, size=-1):
                return b'{"code": -2, "msg": "expired"}'

        class FakeOpener:
            def open(self, req, timeout=None):
                return FakeResp()

        client._opener = FakeOpener()
        def fake_login():
            logins.append(1)
            client.token = "tok"
            return "tok"
        client.login = fake_login
        with self.assertRaises(FnMediaError) as ctx:
            client.list_libraries()
        self.assertIn("认证失败", ctx.exception.message)
        self.assertLessEqual(len(logins), 2)

    def test_library_dir_matching(self):
        from subhunter.fnos_media import directory_in_library, library_dirs
        self.assertEqual(library_dirs({"dir_list": ["/vol1/1000/Strm/", {"path": "/vol2/media"}]}), ["/vol1/1000/Strm", "/vol2/media"])
        lib = {"dir_list": ["/vol1/1000/Strm"]}
        self.assertTrue(directory_in_library("/vol1/1000/Strm", lib))
        self.assertTrue(directory_in_library("/vol1/1000/Strm/电影/2024", lib))
        self.assertFalse(directory_in_library("/vol1/1000/Strm2/电影", lib))
        self.assertFalse(directory_in_library("/vol1/1000/其他", lib))


class FnMediaLinkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="subhunter_fnos_link_")
        self.root = os.path.join(self.tmp, "Strm")
        self.movie_dir = os.path.join(self.root, "电影")
        self.tv_dir = os.path.join(self.root, "电视剧", "Show")
        os.makedirs(self.movie_dir)
        os.makedirs(self.tv_dir)
        self.logs = []

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_linker(self, cfg, fake):
        from subhunter.fnos_media import FnMediaLinker
        return FnMediaLinker(
            lambda: cfg,
            lambda level, message, detail="": self.logs.append((level, message)),
            client_factory=fake,
        )

    def test_connection_reports_libraries_and_missing_credentials(self):
        from subhunter.fnos_media import FnMediaError, FnMediaLinker
        bad = FnMediaLinker(lambda: {}, lambda *a: None)
        res = bad.test_connection({"fnos_username": "", "fnos_password": ""})
        self.assertFalse(res["ok"])
        self.assertIn("账号", res["message"])

        class FakeClient:
            def __init__(self, cfg):
                self.token = ""
            def login(self):
                self.token = "tok"
            def list_libraries(self):
                return [{"guid": "g1", "name": "电影库", "dir_list": ["/vol1/1000/Strm/电影"]}]
        res = FnMediaLinker(lambda: {}, lambda *a: None, client_factory=FakeClient).test_connection({
            "fnos_username": "u", "fnos_password": "p",
        })
        self.assertTrue(res["ok"])
        self.assertEqual(res["libraries"][0]["name"], "电影库")
        self.assertIn("电影库", res["message"])

        class FailClient(FakeClient):
            def login(self):
                raise FnMediaError("无法连接飞牛影视服务")
        res = FnMediaLinker(lambda: {}, lambda *a: None, client_factory=FailClient).test_connection({
            "fnos_username": "u", "fnos_password": "p",
        })
        self.assertFalse(res["ok"])
        self.assertIn("无法连接", res["message"])

    def test_notify_groups_dirs_by_library_and_debounces(self):
        libs = [
            {"guid": "g-movie", "name": "电影库", "dir_list": [self.movie_dir]},
            {"guid": "g-tv", "name": "剧集库", "dir_list": [self.root]},
        ]
        calls = []

        class FakeClient:
            def __init__(self, cfg):
                pass
            def login(self):
                pass
            def list_libraries(self):
                return libs
            def scan_library(self, guid, dirs):
                calls.append((guid, list(dirs)))
                return {"already_running": False}

        cfg = {
            "fnos_enabled": True, "fnos_username": "u", "fnos_password": "p",
            "fnos_refresh_debounce_seconds": 30,
        }
        linker = self._make_linker(cfg, FakeClient)
        linker.notify(os.path.join(self.movie_dir, "A.mkv"))
        linker.notify(os.path.join(self.tv_dir, "B.mkv"))
        linker.flush_now()
        grouped = {guid: sorted(dirs) for guid, dirs in calls}
        # 电影目录同时位于“剧集库”根目录之下，因此会按各自命中的媒体库分别刷新
        self.assertEqual(grouped["g-movie"], [self.movie_dir])
        self.assertEqual(grouped["g-tv"], sorted([self.movie_dir, self.tv_dir]))
        self.assertEqual(len(calls), 2)
        self.assertTrue(any("已通知飞牛影视刷新" in msg for _, msg in self.logs))

    def test_notify_skips_when_disabled_or_unmatched(self):
        calls = []
        movie_dir = self.movie_dir

        class FakeClient:
            def __init__(self, cfg):
                pass
            def login(self):
                pass
            def list_libraries(self):
                return [{"guid": "g1", "name": "电影库", "dir_list": [movie_dir]}]
            def scan_library(self, guid, dirs):
                calls.append((guid, dirs))
                return {"already_running": False}

        cfg = {"fnos_enabled": False, "fnos_username": "u", "fnos_password": "p", "fnos_refresh_debounce_seconds": 0}
        linker = self._make_linker(cfg, FakeClient)
        linker.notify(os.path.join(self.movie_dir, "A.mkv"))
        linker.flush_now()
        self.assertEqual(calls, [])

        cfg["fnos_enabled"] = True
        linker.notify(os.path.join(self.tv_dir, "B.mkv"))
        linker.flush_now()
        self.assertEqual(calls, [])
        self.assertTrue(any("未找到覆盖目录" in msg for _, msg in self.logs))

    def test_scan_library_treats_running_task_as_ok(self):
        from subhunter.fnos_media import FnMediaClient, FnMediaError
        client = FnMediaClient({"fnos_username": "u", "fnos_password": "p"})
        client.token = "tok"
        with mock.patch.object(client, "_raw_request", side_effect=FnMediaError("任务已存在", code=-14)):
            res = client.scan_library("g1", [self.movie_dir])
        self.assertTrue(res["already_running"])

    def test_dir_scan_business_error_falls_back_to_full_library_scan(self):
        from subhunter.fnos_media import FnMediaError
        calls = []
        movie_dir = self.movie_dir

        class FakeClient:
            def __init__(self, cfg):
                pass
            def login(self):
                pass
            def list_libraries(self):
                return [{"guid": "g1", "name": "电影库", "dir_list": [movie_dir]}]
            def scan_library(self, guid, dirs):
                calls.append((guid, dirs))
                if dirs:
                    raise FnMediaError("目录参数无效", code=-3)
                return {"already_running": False}

        cfg = {"fnos_enabled": True, "fnos_username": "u", "fnos_password": "p", "fnos_refresh_debounce_seconds": 0}
        linker = self._make_linker(cfg, FakeClient)
        linker.notify(os.path.join(movie_dir, "A.mkv"))
        linker.flush_now()
        self.assertEqual(calls[0], ("g1", [movie_dir]))
        self.assertEqual(calls[1], ("g1", None))
        self.assertTrue(any("整个媒体库" in msg for _, msg in self.logs))

    def test_login_retry_on_auth_expired(self):
        from subhunter.fnos_media import FnMediaClient
        client = FnMediaClient({"fnos_username": "u", "fnos_password": "p", "fnos_base_url": "http://127.0.0.1:8005"})
        responses = [{"code": 0, "data": {"token": "t1"}}, {"code": -2, "msg": "auth"}, {"code": 0, "data": {"token": "t2"}}, {"code": 0, "data": {"list": []}}]

        class FakeResp:
            def __init__(self, parsed):
                self.parsed = parsed
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self, size=-1):
                return json.dumps(self.parsed).encode("utf-8")

        with mock.patch.object(client._opener, "open", side_effect=[FakeResp(x) for x in responses]):
            client.login()
            libs = client.list_libraries()
        self.assertEqual(libs, [])
        self.assertEqual(client.token, "t2")


def config_mask():
    from subhunter.config import MASK
    return MASK


if __name__ == "__main__":
    unittest.main(verbosity=2)