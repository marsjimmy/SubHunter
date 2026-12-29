"""离线回归测试，记录每次实际调用的字幕库和下载项。"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from test_subhunter import EngineTestBase, SRT_ZH, default_search, touch
from subhunter.config import DEFAULT_SETTINGS, sanitize_settings
from subhunter.matcher import Candidate, score_candidate, strong_match
from subhunter.parser import build_media_info, parse_media_name, nfo_index
from subhunter.providers.base import DownloadResult, ProviderContext, ProviderError
from subhunter.providers.subtitlecat import SubtitleCatProvider
from subhunter.providers.subdl import SubDLProvider
from subhunter.providers.subf2m import Subf2mProvider
from subhunter.providers.opensubtitles import OpenSubtitlesProvider
from subhunter.providers.assrt import AssrtProvider
from subhunter.subtitles import SubtitleError, SubtitleFile, choose_best_file


class MediaTests(unittest.TestCase):
    def test_numeric_titles_and_digits_in_quality(self):
        for name, title, year in [
            ("WALL-E.2008.1080p.mkv", "WALL-E", 2008),
            ("300.2006.mkv", "300", 2006),
            ("1917.2019.mkv", "1917", 2019),
            ("Apollo.13.1995.2160p.mkv", "Apollo 13", 1995),
            ("2001.A.Space.Odyssey.1968.mkv", "2001 A Space Odyssey", 1968),
        ]:
            with self.subTest(name=name):
                info = parse_media_name(name)
                self.assertEqual((info.title, info.year, info.is_tv), (title, year, False))
        self.assertEqual(parse_media_name("24.S01E01.mkv").title, "24")

    def test_folder_and_partial_names(self):
        for folder, file, title, season, episode in [
            ("剧集/三体 (2023)/Season 02", "03 - 归来.mkv", "三体", 2, 3),
            ("剧集/三体 第二季", "EP02.mkv", "三体", 2, 2),
            ("剧集/神秘博士/Specials", "01.mkv", "神秘博士", 0, 1),
            ("剧集/白夜追凶", "白夜追凶.01.1080p.mkv", "白夜追凶", 1, 1),
            ("剧集/三体", "《三体》第二季 第三话.strm", "三体", 2, 3),
            ("剧集/三体", "三体.2x03.mkv", "三体", 2, 3),
            ("剧集/三体", "三体.S02EP03.mkv", "三体", 2, 3),
        ]:
            with self.subTest(file=file):
                info = parse_media_name(file, parent_dir=folder)
                self.assertEqual((info.title, info.season, info.episode), (title, season, episode))
        self.assertFalse(parse_media_name("Apollo 13.mkv", parent_dir="/movies/Apollo").is_tv)

    def test_long_anime(self):
        for name in ("海贼王.S01E1123.mkv", "海贼王 第一千一百二十三话.mkv",
                     "[组][海贼王][1123][1080p].mkv", "[组] 海贼王 - 1123 [1080p].mkv"):
            with self.subTest(name=name):
                info = parse_media_name(name)
                self.assertEqual((info.title, info.season, info.episode), ("海贼王", 1, 1123))

    def test_strm_filename_and_opaque_ids(self):
        info = parse_media_name("01.strm", parent_dir="/tv/三体/Season 02", strm_url="https://example.invalid/302/1250")
        self.assertEqual((info.title, info.season, info.episode), ("三体", 2, 1))
        info = parse_media_name("play.strm", strm_url="https://example.invalid/302/7?filename=The%20Martian.2015.mkv")
        self.assertEqual((info.title, info.year), ("The Martian", 2015))
        info = parse_media_name("Arrival.2016.mkv.strm", strm_url="https://example.invalid/id")
        self.assertEqual((info.title, info.year), ("Arrival", 2016))
        info = parse_media_name("play.strm", parent_dir="/movies/流浪地球2 (2023) {tmdb-842675}",
                                strm_url="https://example.invalid/302/14207861348")
        self.assertEqual((info.title, info.year, info.from_nfo["tmdb_id"]), ("流浪地球2", 2023, "842675"))

    def test_show_not_episode_id_and_episode_tag_boundary(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / "Season 02"
            folder.mkdir()
            (folder.parent / "TVSHOW.NFO").write_text(
                '<tvshow><title>三体</title><uniqueid type="tmdb">101</uniqueid></tvshow>')
            (folder / "play.NfO").write_text(
                '<episodedetails><title>2024 归来</title><season>2</season><episode>9</episode>'
                '<uniqueid type="tmdb">999</uniqueid></episodedetails>')
            info = build_media_info(str(folder / "play.mkv"))
            self.assertEqual((info.title, info.season, info.episode, info.from_nfo["tmdb_id"]), ("三体", 2, 9, "101"))

    def test_tv_year_differs_and_wrong_season_rejected(self):
        info = parse_media_name("Doctor.Who.2005.S10E03.mkv")
        def candidate(label):
            return score_candidate(info, Candidate("test", "id", title="Doctor Who", release_name=label,
                                                   year=2017, language="zh-Hans"), ["zh-Hans"])
        self.assertTrue(strong_match(info, candidate("Doctor Who S10E03"), 50))
        self.assertLess(candidate("Doctor Who 第九季 第三集").score, 0)
        self.assertLess(candidate("Doctor Who S10E0301").score, 0)
        self.assertFalse(strong_match(info, candidate("Doctor Who EP03"), 50))
        self.assertFalse(strong_match(info, candidate("Doctor Who S10 Complete"), 50))

    def test_pack_requires_exact_episode(self):
        def choose(*names):
            return choose_best_file([SubtitleFile(name, SRT_ZH) for name in names],
                                    is_tv=True, season=2, episode=1123, require_episode=True)
        self.assertEqual(choose("S02E112.srt", "第二季/1123.zh.srt").name, "第二季/1123.zh.srt")
        with self.assertRaises(SubtitleError):
            choose("第一季/1123.srt", "第二季/112.srt", "字幕.srt")
        with self.assertRaises(SubtitleError):
            choose("字幕.srt")

    def test_subtitlecat_does_not_truncate_episode(self):
        p = SubtitleCatProvider({"enabled": True}, "", 5)
        index = '<a href="subs/42/op.html">海贼王 S01E1123</a><a href="subs/1/other.html">海贼王 S01E112</a>'
        detail = '<a href="/subs/42/op-zh.srt">download</a>'
        with patch.object(p, "get", side_effect=[Mock(status=200, text=s) for s in (index, detail)]) as get, \
                patch.object(p, "client"):
            out = p.search(parse_media_name("海贼王.S01E1123.mkv"), ProviderContext(languages=["zh-Hans"]))
        self.assertEqual(len(out), 1)
        self.assertEqual(get.call_args.args[0], "/subs/42/op.html")

    def test_single_han_title_is_searched_but_not_fuzzy_matched(self):
        media = parse_media_name("她.2013.mkv")
        ctx = ProviderContext(languages=["zh-Hans"])
        for cls, key in ((OpenSubtitlesProvider, "query"), (SubDLProvider, "film_name"), (AssrtProvider, "q")):
            provider = cls({"enabled": True, "token": "test", "api_key": "test"}, "", 5)
            with self.subTest(provider=key), patch.object(provider, "client") as client:
                response = client.return_value.request.return_value
                response.status = 200
                response.json.return_value = {"data": [], "status": 0, "sub": {"subs": []}}
                provider.search(media, ctx)
                self.assertEqual(client.return_value.request.call_args.kwargs["params"][key], "她")
        for title, ok in [("她 (2013)", True), ("她的故事", False)]:
            cand = Candidate("test", "id", title=title, language="zh-Hans")
            self.assertEqual(score_candidate(media, cand, ctx.languages).score >= 0, ok)

    def test_opensubtitles_keeps_searching_after_same_title_movie_or_wrong_episode(self):
        media = parse_media_name("三体.S01E03.mkv")
        media.aliases = ["Three-Body", "San Ti"]
        provider = OpenSubtitlesProvider({"enabled": True, "api_key": "key", "username": "user", "password": "pwd"}, "", 5)
        def hit(number, kind):
            response = Mock(status=200)
            response.json.return_value = {"data": [{"attributes": {
                "language": "zh-cn", "files": [{"file_id": number, "file_name": "三体.zh.srt"}],
                "feature_details": {"title": "三体", "feature_type": kind, "season_number": 1, "episode_number": number},
            }}]}
            return response
        with patch.object(provider, "client") as client, patch.object(provider, "_login") as login:
            request = client.return_value.request
            request.side_effect = [hit(1, "movie"), hit(2, "episode"), hit(3, "episode")]
            out = provider.search(media, ProviderContext(languages=["zh-Hans"]))
            login.assert_not_called()
            self.assertEqual([c.kwargs["params"]["query"] for c in request.call_args_list], ["Three-Body", "San Ti", "三体"])
        self.assertEqual([c.uid for c in out], ["opensubtitles:3"])

    def test_ordinal_season_and_correct_entry(self):
        media = parse_media_name("Doctor Who - The Thirteenth Season.E03.mkv")
        self.assertEqual((media.title, media.season, media.episode), ("Doctor Who", 13, 3))
        p = Subf2mProvider({"enabled": True}, "", 5)
        entries = [{"title": "Doctor Who - Third Season"}, {"title": "Doctor Who - 13th Season"}]
        self.assertEqual(p._pick_entry(entries, media), entries[1])
        cand = Candidate("subf2m", "id", title=entries[1]["title"], release_name="Episode 03", language="en")
        self.assertGreater(score_candidate(media, cand, ["en"]).score, 50)
        self.assertTrue(strong_match(media, cand, 50))

    def test_subdl_pack_preview_does_not_exclude_later_episode(self):
        media = parse_media_name("三体.S02E12.mkv")
        p = SubDLProvider({"enabled": True}, "", 5)
        preview = [{"name": f"三体.S02E{n:02d}.srt"} for n in range(1, 13)]
        payload = {"subtitles": [{"name": "三体.zip", "season": 2, "full_season": True,
                                   "url": "/pack", "unpack_files": preview}]}
        cand = p._build_candidates(payload, "zh-Hans", "ZH", media)[0]
        score_candidate(media, cand, ["zh-Hans"])
        self.assertGreaterEqual(cand.score, 50)
        self.assertTrue(cand.score_detail["pack"])
        self.assertFalse(strong_match(media, cand, 50))
        other = parse_media_name("三体.S03E12.mkv")
        self.assertLess(score_candidate(other, cand, ["zh-Hans"]).score, 0)

    def test_order_is_complete_unique_and_stable(self):
        default = DEFAULT_SETTINGS["provider_order"]
        got = sanitize_settings({"provider_order": ["assrt", "unknown", "assrt", None], "smart_search": "off"})
        self.assertEqual(got["provider_order"], ["assrt", *(k for k in default if k != "assrt")])
        self.assertFalse(got["smart_search"])


def match(pid, language=None):
    def search(media, ctx):
        cand = default_search(media, ctx)[0]
        cand.provider = pid
        cand.uid = pid + ":hit"
        if language:
            cand.language = language
        return [cand]
    return search


class AutoSearchTests(EngineTestBase):
    movie = "Arrival.2016.1080p.WEB-DL.mkv"

    def launch(self, providers, **settings):
        touch(str(Path(self.lib) / "movies" / self.movie), 30 * 1024 * 1024)
        self.handlers["active_providers"] = list(providers)
        self.handlers["search_by_provider"] = providers
        eng = self.make_engine(**settings)
        eng.start()
        eng.scan()
        self.wait_idle(eng)
        return eng, self.status_of(eng, self.movie)

    def searched(self):
        return [call["provider"] for call in self.handlers["search_calls"]]

    def test_smart_auto_stops_but_manual_keeps_all(self):
        providers = {"subf2m": match("subf2m"), "subtitlecat": match("subtitlecat")}
        eng, row = self.launch(providers)
        self.assertEqual(row["status"], "downloaded")
        self.assertEqual(self.searched(), ["subf2m"])
        self.assertEqual(eng.manual_search({"media_id": row["id"]})["total"], 2)
        self.assertEqual(self.searched(), ["subf2m", *providers])

    def test_custom_order(self):
        _, row = self.launch({k: match(k) for k in ("subf2m", "subtitlecat")}, provider_order=["subtitlecat"])
        self.assertEqual((row["provider"], self.searched()), ("subtitlecat", ["subtitlecat"]))

    def test_disable_smart_preserves_aggregate_search(self):
        providers = {k: match(k) for k in ("subf2m", "subtitlecat")}
        _, row = self.launch(providers, smart_search=False)
        self.assertEqual(self.searched(), list(providers))
        self.assertEqual(row["status"], "downloaded")
        self.assertEqual(len(self.handlers["download_calls"]), 1)

    def test_high_threshold_never_bypassed(self):
        providers = {k: match(k) for k in ("subf2m", "subtitlecat")}
        _, row = self.launch(providers, auto_threshold=100)
        self.assertEqual(self.searched(), list(providers))
        self.assertEqual(self.handlers["download_calls"], [])
        self.assertEqual(row["status"], "not_found")

    def test_empty_error_wrong_year_and_second_language_do_not_stop(self):
        def wrong_year(media, ctx):
            hit = match("subhd")(media, ctx)
            hit[0].year = 1988
            return hit
        providers = {
            "subf2m": lambda *_: [],
            "subtitlecat": Mock(side_effect=ProviderError("超时", kind="network")),
            "subhd": wrong_year,
            "opensubtitles": match("opensubtitles", "en"),
            "subdl": match("subdl"),
        }
        _, row = self.launch(providers)
        self.assertEqual(self.searched(), list(providers))
        self.assertEqual(row["provider"], "subdl")
        self.assertEqual(self.handlers["download_calls"], ["subdl:hit"])

    def test_bad_file_and_blocked_download_try_next(self):
        self.handlers["download_by_provider"] = {
            "subf2m": lambda _: DownloadResult(filename="bad.srt", data=b"<html>error</html>", language="zh-Hans"),
            "subtitlecat": Mock(side_effect=ProviderError("需要登录", kind="auth")),
        }
        providers = {k: match(k) for k in ("subf2m", "subtitlecat", "subhd")}
        _, row = self.launch(providers)
        self.assertEqual(row["provider"], "subhd")
        self.assertEqual(self.handlers["download_calls"], [k + ":hit" for k in providers])

    def test_seventh_source_gets_a_chance(self):
        sources = DEFAULT_SETTINGS["provider_order"]
        def download(cand):
            if cand.provider != sources[-1]:
                raise ProviderError("文件已删除", kind="download")
            return DownloadResult(filename="ok.srt", data=SRT_ZH, language="zh-Hans")
        self.handlers["download"] = download
        _, row = self.launch({k: match(k) for k in sources})
        self.assertEqual(self.handlers["download_calls"], [k + ":hit" for k in sources])
        self.assertEqual(row["provider"], sources[-1])

    def test_partial_timeout_has_retry_status(self):
        _, row = self.launch({"subf2m": lambda *_: [],
                              "subtitlecat": Mock(side_effect=ProviderError("超时", kind="network"))})
        self.assertEqual((row["status"], row["attempts"]), ("failed", 1))

    def test_unknown_title_nfo_later_requeues_once(self):
        path = Path(self.lib) / "movies" / "play.strm"
        path.parent.mkdir()
        path.write_text("https://example.invalid/stream")
        eng = self.make_engine()
        eng.start()
        eng.scan()
        self.wait_idle(eng)
        row = self.status_of(eng, path.name)
        self.assertEqual(row["status"], "not_found")
        self.assertIn("未识别片名", row["error"])
        self.assertEqual(self.searched(), [])
        path.with_suffix(".NFO").write_text('<movie><title>Arrival</title><year>2016</year>'
            '<uniqueid type="tmdb">329865</uniqueid><uniqueid type="imdb">tt2543164</uniqueid></movie>')
        for _ in range(2):
            eng.scan()
            self.wait_idle(eng)
        row = self.status_of(eng, path.name)
        self.assertEqual((row["title"], row["year"], row["status"]), ("Arrival", 2016, "downloaded"))
        self.assertEqual(self.searched(), ["subf2m"])
        nfo = build_media_info(str(path)).from_nfo
        self.assertEqual((nfo["tmdb_id"], nfo["imdb_id"]), ("329865", "tt2543164"))

    def test_nfo_index_reused_only_in_one_scan(self):
        for i in range(6):
            touch(str(Path(self.lib) / "movies" / f"Film{i}.2016.mkv"), 30 * 1024 * 1024)
        self.handlers["search"] = lambda *_: []
        eng = self.make_engine()
        eng.start()
        with patch("subhunter.engine.nfo_index", wraps=nfo_index) as idx:
            eng.scan()
            self.wait_idle(eng)
            self.assertEqual(idx.call_count, 2)
            eng.scan()
            self.wait_idle(eng)
            self.assertEqual(idx.call_count, 4)
        self.assertEqual(len(self.searched()), 6)

    def test_manual_correction_keeps_original_path(self):
        self.movie = "三体.S02.1080p.mkv"
        eng, row = self.launch({"subf2m": match("subf2m")})
        self.assertEqual(self.searched(), [])
        self.assertIn("未识别集数", row["error"])
        result = eng.manual_search({"media_id": row["id"], "title": "Corrected", "is_tv": True,
                                    "season": 2, "episode": 4, "languages": ["zh-Hans"]})
        self.assertEqual(result["media"]["title"], "Corrected")
        self.assertEqual(self.handlers["search_calls"][0]["episode"], 4)
        saved = eng.manual_download(result["search_id"], result["candidates"][0]["uid"])
        path = Path(saved["file_path"])
        self.assertTrue(path.is_file())
        self.assertEqual(path.parent, Path(row["path"]).parent)
        self.assertTrue(path.name.startswith(Path(self.movie).stem + "."))
