"""离线回归测试，记录每次实际调用的字幕库和下载项。"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from test_subhunter import EngineTestBase, SRT_ZH, SRT_ZH_HANT, default_search, touch
from subhunter.config import DEFAULT_SETTINGS, sanitize_settings
from subhunter.matcher import Candidate, _episode_info, media_from_query, score_candidate, strong_match, title_similarity
from subhunter.parser import build_media_info, parse_media_name, nfo_index
from subhunter.providers.base import DownloadResult, ProviderContext, ProviderError, language_wanted
from subhunter.providers.subtitlecat import SubtitleCatProvider
from subhunter.providers.subdl import SubDLProvider
from subhunter.providers.subf2m import Subf2mProvider
from subhunter.providers.opensubtitles import OpenSubtitlesProvider
from subhunter.providers.assrt import AssrtProvider
from subhunter.providers.subhd import SubHDProvider
from subhunter.providers.zimuku import ZimukuProvider
from subhunter.subtitles import SubtitleError, SubtitleFile, choose_best_file, extract_subtitle_files, validate_and_normalize
from subhunter.util import normalize_lang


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


class SearchLogicRegressionTests(unittest.TestCase):
    def test_each_http_attempt_obeys_the_provider_rate_limit_once(self):
        provider = AssrtProvider({"base_url": "https://example.invalid", "token": "token"}, "")
        client = provider.client()
        with patch.object(provider.limiter, "wait") as wait, patch.object(client._opener, "open") as request:
            response = request.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b'{"status":0, "sub":{"subs":[]}}'
            provider.search(media_from_query("Arrival", alt_title="降临"), ProviderContext())
            provider.get("/test")
        self.assertEqual(request.call_count, 3)
        self.assertEqual(wait.call_count, request.call_count)

    def test_assrt_direct_file_respects_language_and_numbered_folders(self):
        cand = Candidate("assrt", "id", language="zh-Hans", ref={"season": 2, "episode": 3})
        for prefix in ("Show.S02E03", "Season 2/03", "Season 2/03/Show"):
            with self.subTest(prefix=prefix):
                direct = [{"url": lang, "f": f"{prefix}.{lang}.srt"} for lang in ("en", "chs")]
                self.assertEqual(AssrtProvider._pick_direct_file(direct, cand), direct[1])
                files = extract_subtitle_files(direct[1]["f"], SRT_ZH)
                self.assertIs(choose_best_file(files, is_tv=True, season=2, episode=3, require_episode=True),
                              files[0])

    def test_disabling_conversion_preserves_original_bytes_after_validation(self):
        for encoding in ("gbk", "utf-16", "utf-8-sig"):
            with self.subTest(encoding=encoding):
                raw = SRT_ZH.decode().encode(encoding)
                self.assertEqual(validate_and_normalize(raw, "srt", to_utf8=False), raw)
                self.assertEqual(validate_and_normalize(raw, "srt"), SRT_ZH)
        with self.assertRaises(SubtitleError):
            validate_and_normalize(b"bad", "srt", to_utf8=False)

    def test_opensubtitles_matches_series_name_not_just_episode_title(self):
        provider = OpenSubtitlesProvider({"api_key": "key"}, "")
        media = parse_media_name("Breaking.Bad.S01E01.mkv")
        item = {"attributes": {
            "language": "en", "files": [{"file_id": 42, "file_name": "Pilot.srt"}],
            "feature_details": {"title": "Pilot", "parent_title": "Breaking Bad", "feature_type": "Episode",
                                "season_number": 1, "episode_number": 1},
        }}
        with patch.object(provider, "client") as client:
            response = client.return_value.request.return_value
            response.status = 200
            response.json.return_value = {"data": [item]}
            out = provider.search(media, ProviderContext(languages=["en"]))
        self.assertEqual([c.uid for c in out], ["opensubtitles:42"])
        self.assertTrue(strong_match(media, out[0], 50))

    def test_subdl_queries_all_distinct_requested_languages(self):
        provider = SubDLProvider({"api_key": "key"}, "")
        ctx = ProviderContext(languages=["zh-Hans", "zh-Bi", "zh-Hant", "en", "ja", "ko"])
        with patch.object(provider, "client") as client:
            request = client.return_value.request
            request.return_value.status = 200
            request.return_value.json.return_value = {"status": True, "subtitles": []}
            provider.search(media_from_query("Arrival"), ctx)
        self.assertEqual([c.kwargs["params"]["languages"] for c in request.call_args_list],
                         ["ZH", "ZHT", "EN", "JA", "KO"])

    def test_zimuku_network_failure_does_not_look_like_an_empty_search(self):
        provider = ZimukuProvider({}, "")
        with patch.object(provider, "_get_html", side_effect=ProviderError("超时", kind="network")):
            with self.assertRaises(ProviderError):
                provider.search(media_from_query("Arrival"), ProviderContext())

    def test_numbered_titles_keep_their_numbers_in_aliases(self):
        for filename, expected in [
            ("The.100.S01E01.mkv", ["The 100"]),
            ("Apollo.13.1995.mkv", ["Apollo 13"]),
            ("Blade.Runner.2049.2017.mkv", ["Blade Runner 2049"]),
            ("死侍2.Deadpool.2.2018.mkv", ["死侍2 Deadpool 2", "Deadpool 2", "死侍2"]),
            ("Deadpool.2.死侍2.2018.mkv", ["Deadpool 2 死侍2", "Deadpool 2", "死侍2"]),
        ]:
            with self.subTest(filename=filename):
                self.assertEqual(parse_media_name(filename).search_titles(), expected)

    def test_mixed_script_titles_still_require_word_boundaries(self):
        for title, wrong in [("Up", "Superman 超人"), ("Her", "Her Story 她的故事"),
                             ("Coco", "茧 Cocoon"), ("24", "剧集 x264")]:
            with self.subTest(title=title):
                self.assertLess(title_similarity(title, wrong), 0.5)
        self.assertGreaterEqual(title_similarity("Up", "飞屋环游记 Up (2009)"), 0.8)
        self.assertGreaterEqual(title_similarity("ER", "ER.S01E02.1080p"), 0.8)

    def test_movie_sequel_does_not_match_original_or_other_sequel(self):
        for title, wrong in [("Toy Story 2", "Toy Story"), ("Toy Story 2", "Toy Story 3"),
                             ("流浪地球", "流浪地球2"), ("流浪地球2", "流浪地球"), ("流浪地球2", "流浪地球3"),
                             ("死侍2 Deadpool 2", "Deadpool"), ("死侍2 Deadpool 2", "死侍")]:
            with self.subTest(title=title, wrong=wrong):
                media = parse_media_name(f"{title}.1080p.mkv")
                def score(label):
                    cand = Candidate("test", "id", title=label, release_name=label + ".1080p", language="en")
                    return score_candidate(media, cand, ["en"]).score
                self.assertLess(score(wrong), 0)
                self.assertGreaterEqual(score(title), 50)

    def test_sequel_filename_takes_precedence_over_collection_folder(self):
        media = parse_media_name("Toy.Story.2.1999.mkv", parent_dir="/movies/Toy Story")
        for title, accepted in [("Toy Story 2", True), ("Toy Story", False)]:
            cand = Candidate("test", "id", title=title, release_name=title + ".1080p", language="en")
            self.assertEqual(score_candidate(media, cand, ["en"]).score >= 0, accepted)

    def test_pixel_dimensions_and_episode_numbers_are_not_years(self):
        for label in ("Arrival.1920x1080", "Arrival.1920×1080"):
            with self.subTest(label=label):
                info = parse_media_name(label + ".BluRay.mkv")
                self.assertEqual((info.title, info.year, info.is_tv), ("Arrival", None, False))
                cand = Candidate("test", "id", title="Arrival", release_name=label, language="en")
                self.assertGreater(score_candidate(media_from_query("Arrival", year=2016), cand, ["en"]).score, 0)
        for label in ("Show.S01E2020", "Show.EP2020", "Show.第2020集"):
            with self.subTest(label=label):
                info = parse_media_name(label + ".mkv")
                self.assertEqual((info.title, info.year, info.episode), ("Show", None, 2020))

    def test_pack_search_with_optional_episode_and_separate_season(self):
        season_only = media_from_query("Show", is_tv=True, season=2)
        first = parse_media_name("Show.S01E05.mkv")
        second = parse_media_name("Show.S02E05.mkv")
        for label in ("第二季 第1-12集", "Season 2 E01-E12", "S02E01-12"):
            with self.subTest(label=label):
                cand = Candidate("test", "pack", title="Show", release_name=label, language="en")
                self.assertLess(score_candidate(first, cand, ["en"]).score, 0)
                self.assertGreater(score_candidate(second, cand, ["en"]).score, 0)
                self.assertGreater(score_candidate(season_only, cand, ["en"]).score, 0)
                self.assertTrue(cand.score_detail.get("pack"))

    def test_four_digit_episode_range(self):
        media = parse_media_name("海贼王.S01E1123.mkv")
        cand = Candidate("test", "pack", title="海贼王", release_name="S01E1101-E1150", language="en")
        self.assertGreater(score_candidate(media, cand, ["en"]).score, 0)
        self.assertTrue(cand.score_detail.get("pack"))
        self.assertFalse(_episode_info("Show.S01E1001-1080p")["ranges"])

    def test_range_folder_is_not_an_episode(self):
        for folder in ("Show.S02E01-E12", "第二季 第1-12集"):
            with self.subTest(folder=folder):
                files = [SubtitleFile(f"{folder}/{n:02d}.srt", SRT_ZH) for n in (2, 5)]
                self.assertIs(choose_best_file(files, is_tv=True, season=2, episode=5, require_episode=True),
                              files[1])
                for season, episode in [(1, 5), (2, 1), (2, 12)]:
                    with self.assertRaises(SubtitleError):
                        choose_best_file(files, is_tv=True, season=season, episode=episode, require_episode=True)

    def test_short_ascii_title_does_not_match_inside_longer_word(self):
        for short, longer in [("Up", "Superman"), ("Her", "Hercules"), ("It", "The Little Things"), ("Coco", "Cocoon")]:
            with self.subTest(short=short, longer=longer):
                self.assertLess(title_similarity(short, longer), 0.5)
        self.assertGreaterEqual(title_similarity("Up", "Up.2009.1080p.BluRay"), 0.8)
        self.assertGreaterEqual(title_similarity("Her", "Her.2013.720p"), 0.8)
        self.assertGreaterEqual(title_similarity("1917", "1917.2019.1080p.BluRay"), 0.9)
        media = parse_media_name("Up.2009.1080p.mkv")
        cand = Candidate("test", "id", title="Superman", release_name="Superman.1978.1080p", language="zh-Hans")
        self.assertLess(score_candidate(media, cand, ["zh-Hans"]).score, 0)

    def test_movie_with_conflicting_year_is_rejected(self):
        media = parse_media_name("Dune.2021.1080p.WEB-DL.mkv")
        wrong = Candidate("test", "a", title="Dune", release_name="Dune.1984.1080p.BluRay.x264", language="zh-Hans")
        scored = score_candidate(media, wrong, ["zh-Hans"])
        self.assertLess(scored.score, 0)
        self.assertIn("年份", scored.reject_reason)
        right = Candidate("test", "b", title="Dune", release_name="Dune.2021.1080p.WEB-DL", language="zh-Hans")
        self.assertGreaterEqual(score_candidate(media, right, ["zh-Hans"]).score, 50)
        # 片名自带年份（1917 / Blade Runner 2049）不能当成发布年份冲突
        numeric = parse_media_name("1917.2019.1080p.mkv")
        cand = Candidate("test", "c", title="1917", release_name="1917.2019.1080p.BluRay", language="zh-Hans")
        self.assertGreaterEqual(score_candidate(numeric, cand, ["zh-Hans"]).score, 50)
        sequel = parse_media_name("Blade.Runner.2049.2017.1080p.mkv")
        cand = Candidate("test", "d", title="Blade Runner 2049", release_name="Blade Runner 2049 2017 1080p", language="zh-Hans")
        self.assertGreaterEqual(score_candidate(sequel, cand, ["zh-Hans"]).score, 50)

    def test_season_pack_episode_range_matches_middle_episode(self):
        info = _episode_info("Show.S01E01-E12.1080p.WEB-DL")
        self.assertEqual(info["ranges"], {(1, 1, 12)})
        self.assertTrue(info["pack"])
        self.assertFalse(_episode_info("Show.S01E01-1080p")["ranges"])
        media = parse_media_name("Show.S01E05.1080p.mkv")
        for label in ("Show.S01E01-E12.1080p.WEB-DL", "Show.S01E01-12.1080p.WEB-DL", "Show.E01-E12.1080p"):
            with self.subTest(label=label):
                cand = Candidate("test", label, title="Show", release_name=label, is_tv=True, language="zh-Hans")
                scored = score_candidate(media, cand, ["zh-Hans"])
                self.assertGreaterEqual(scored.score, 50, scored.reject_reason)
                self.assertTrue(scored.score_detail.get("pack"))
                self.assertFalse(strong_match(media, scored, 50))
        wrong_season = Candidate("test", "s2", title="Show", release_name="Show.S02E01-E12.1080p",
                                 is_tv=True, language="zh-Hans")
        self.assertLess(score_candidate(media, wrong_season, ["zh-Hans"]).score, 0)

    def test_bilingual_language_normalization_and_fallback(self):
        self.assertEqual(normalize_lang("zh-Bi"), "zh-Bi")
        self.assertEqual(normalize_lang("zh-cn&eng"), "zh-Bi")
        self.assertEqual(normalize_lang("Movie.zh-Bi.srt"), "zh-Bi")
        self.assertTrue(language_wanted("zh-Hans", {"zh-Bi"}))
        self.assertTrue(language_wanted("zh-Bi", {"zh-Hans"}))
        self.assertFalse(language_wanted("en", {"zh-Hans"}))
        self.assertEqual(SubHDProvider._lang_of_labels(["简英"]), "zh-Bi")
        self.assertEqual(SubHDProvider._lang_of_labels(["简体", "英文"]), "zh-Bi")
        p = AssrtProvider({"enabled": True}, "", 5)
        subs = [{"id": 1, "native_name": "Show.S01E01", "videoname": "Show.S01E01",
                 "lang": {"desc": "简体", "langlist": {"langchs": 1}}}]
        self.assertEqual([c.uid for c in p._build_candidates(subs, {"zh-Bi"})], ["assrt:1"])
        self.assertEqual([c.uid for c in p._build_candidates(subs, {"zh-Hans"})], ["assrt:1"])
        self.assertEqual(p._build_candidates(subs, {"en"}), [])

    def test_assrt_direct_file_picks_target_episode(self):
        direct = [{"url": f"/f{n}", "f": f"Show.S01E{n:02d}.chs.srt"} for n in (1, 2, 3)]
        cand = Candidate("assrt", "assrt:1", fmt="srt", ref={"id": 1, "season": 1, "episode": 3})
        self.assertEqual(AssrtProvider._pick_direct_file(direct, cand)["f"], "Show.S01E03.chs.srt")
        movie = Candidate("assrt", "assrt:2", fmt="ass", ref={"id": 2})
        direct2 = [{"url": "/a", "f": "Movie.srt"}, {"url": "/b", "f": "Movie.ass"}]
        self.assertEqual(AssrtProvider._pick_direct_file(direct2, movie)["f"], "Movie.ass")
        missing = Candidate("assrt", "assrt:3", fmt="srt", ref={"id": 3, "season": 1, "episode": 9})
        self.assertIsNone(AssrtProvider._pick_direct_file(direct, missing))

    def test_subtitlecat_bilingual_request_accepts_chinese_srt(self):
        p = SubtitleCatProvider({"enabled": True}, "", 5)
        index = '<a href="subs/7/show.html">Show S01E01</a>'
        detail = '<a href="/subs/7/show-zh.srt">download</a>'
        with patch.object(p, "get", side_effect=[Mock(status=200, text=index), Mock(status=200, text=detail)]), \
                patch.object(p, "client"):
            out = p.search(parse_media_name("Show.S01E01.mkv"), ProviderContext(languages=["zh-Bi"]))
        self.assertEqual([c.language for c in out], ["zh-Hans"])

    def test_subtitlecat_original_language_is_scoped_to_search_row(self):
        p = SubtitleCatProvider({}, "")
        index = ('<td><a href="subs/1/a.html">Inception</a> (translated from Croatian)</td>'
                 '<td><a href="subs/2/b.html">Inception</a> (translated from English)</td>'
                 '<td><a href="subs/3/c.html">Inception</a></td>')
        pages = [index, "a-orig.srt", "b-orig.srt",
                 'c-orig.srt <a href="/subs/4/c-zh-TW.srt">Download</a>']
        with patch.object(p, "get", side_effect=[Mock(status=200, text=s) for s in pages]), \
                patch("subhunter.providers.subtitlecat.time.sleep"):
            out = p.search(parse_media_name("Inception.2010.mkv"), ProviderContext())
        self.assertEqual([(c.language, c.ref["srt_path"]) for c in out],
                         [("en", "/subs/2/b-orig.srt"), ("zh-Hant", "/subs/4/c-zh-TW.srt")])

    def test_subtitlecat_twi_is_not_traditional_chinese(self):
        p = SubtitleCatProvider({}, "")
        index = '<a href="subs/1/f.html">Inception</a>'
        detail = ('<a id="download_tw" href="/subs/1/f-tw.srt">Download</a>'
                  '<a id="download_zh-TW" href="/subs/2/f-zh-TW.srt">Download</a>')
        with patch.object(p, "get", side_effect=[Mock(status=200, text=s) for s in (index, detail)]), \
                patch("subhunter.providers.subtitlecat.time.sleep"):
            out = p.search(media_from_query("Inception"), ProviderContext(languages=["zh-Hant"]))
        self.assertEqual([c.ref["srt_path"] for c in out], ["/subs/2/f-zh-TW.srt"])

    def test_subtitlecat_continues_past_low_scores(self):
        provider = SubtitleCatProvider({}, "")
        index = ''.join(f'<a href="subs/{n}/film.html">Arrival (2016)</a>' for n in range(7))
        pages = [index] + [f'<a href="/subs/{n}/film-en.srt">Download</a>' for n in range(6)]
        pages.append('<a href="/subs/6/film-zh-CN.srt">Download</a>')
        with patch.object(provider, "get", side_effect=[Mock(status=200, text=s) for s in pages]), \
                patch("subhunter.providers.subtitlecat.time.sleep"):
            out = provider.search(media_from_query("Arrival", year=2016),
                                  ProviderContext(languages=["zh-Hans", "en"], min_score=60))
        self.assertIn("zh-Hans", [c.language for c in out])

    def test_subtitlecat_skips_wrong_year_and_continues_after_detail_error(self):
        p = SubtitleCatProvider({}, "")
        index = ''.join(f'<a href="subs/{n}/a.html">Dune (1984)</a>' for n in range(6))
        index += '<a href="subs/7/a.html">Dune (2021)</a><a href="subs/8/b.html">Dune (2021)</a>'
        def get(path, **kw):
            if path == "/index.php":
                return Mock(status=200, text=index)
            if path == "/subs/7/a.html":
                raise ProviderError("超时", kind="network", retryable=True)
            return Mock(status=200, text=f'<a href="{path[:-5]}-zh-CN.srt">Download</a>')
        with patch.object(p, "get", side_effect=get) as fetch, patch("subhunter.providers.subtitlecat.time.sleep"):
            out = p.search(parse_media_name("Dune.2021.mkv"), ProviderContext())
        self.assertEqual([c.ref["srt_path"] for c in out], ["/subs/8/b-zh-CN.srt"])
        self.assertEqual(fetch.call_count, 3)


class ZimukuSubhdParsingTests(unittest.TestCase):
    def test_zimuku_detail_rows_do_not_bleed_into_neighbors(self):
        p = ZimukuProvider({"enabled": True, "base_url": "https://zimuku.example"}, "", 5)
        html = """<html><body>
<nav>简体中文 繁体中文 首页</nav>
<div class="container">
<table class="table"><tbody>
<tr><td>双语字幕</td><td>The.Movie.2024.1080p.WEB-DL.chs.eng.srt</td><td>ASS</td><td>12.3 GB</td><td><a href="/dld/aaa.html">下载</a></td><td>88次下载</td><td>2024-01-02</td></tr>
<tr><td>简体中文</td><td>The.Movie.2024.1080p.WEB-DL.chs.srt</td><td>SRT</td><td>85 KB</td><td><a href="/dld/bbb.html">下载</a></td><td>7次下载</td><td>2024-01-03</td></tr>
<tr><td>英文</td><td>The.Movie.2024.1080p.WEB-DL.en.srt</td><td>SRT</td><td>90 KB</td><td><a href="/dld/ccc.html">下载</a></td><td>5次下载</td><td>2024-01-04</td></tr>
</tbody></table>
</div></body></html>"""
        items = p._parse_detail(html, "https://zimuku.example/detail/x.html")
        self.assertEqual([it["href"].rsplit("/", 1)[-1] for it in items],
                         ["aaa.html", "bbb.html", "ccc.html"])
        self.assertEqual([(it["language"], it["lang_label"]) for it in items],
                         [("zh-Bi", "双语字幕"), ("zh-Hans", "简体中文"), ("en", "英文")])
        self.assertEqual([it["fmt"] for it in items], ["ass", "srt", "srt"])
        self.assertEqual([it["name"] for it in items], [
            "The.Movie.2024.1080p.WEB-DL.chs.eng.srt",
            "The.Movie.2024.1080p.WEB-DL.chs.srt",
            "The.Movie.2024.1080p.WEB-DL.en.srt",
        ])
        self.assertEqual([it["downloads"] for it in items], [88, 7, 5])
        self.assertEqual([it["note"] for it in items], ["2024-01-02", "2024-01-03", "2024-01-04"])

    def test_zimuku_onclick_download_ignores_page_nav_language(self):
        p = ZimukuProvider({"enabled": True, "base_url": "https://zimuku.example"}, "", 5)
        html = """<html><body>
<nav>简体中文 首页</nav>
<table><tr>
<td>英文</td><td>Movie.en.srt</td><td>SRT</td>
<td><button onclick="location.href='/dld/on1.html'">下载</button></td>
<td>3次下载</td>
</tr></table>
</body></html>"""
        items = p._parse_detail(html, "https://zimuku.example/detail/x.html")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["href"], "https://zimuku.example/dld/on1.html")
        self.assertEqual((items[0]["language"], items[0]["lang_label"]), ("en", "英文"))
        self.assertEqual(items[0]["fmt"], "srt")
        self.assertEqual(items[0]["name"], "Movie.en.srt")
        self.assertEqual(items[0]["downloads"], 3)

    def test_zimuku_detect_lang_word_boundaries(self):
        self.assertEqual(ZimukuProvider._detect_lang("大小 1.2 GB 英文"), ("en", "英文"))
        self.assertEqual(ZimukuProvider._detect_lang("1.2GB 繁体"), ("zh-Hant", "繁体中文"))
        self.assertEqual(ZimukuProvider._detect_lang("Revenge.2024.1080p x264"), ("zh-Hans", "中文"))
        self.assertEqual(ZimukuProvider._detect_lang("Movie.2024.chs&eng.srt"), ("zh-Bi", "双语字幕"))
        self.assertEqual(ZimukuProvider._detect_lang("BDrip 1080p 简体"), ("zh-Hans", "简体中文"))

    def test_subhd_cards_isolated_and_class_tolerant(self):
        p = SubHDProvider({"enabled": True, "base_url": "https://subhd.example"}, "", 5)
        page = """<html><body>
<aside><a class="link-dark align-middle" href="/a/side1">推荐字幕</a></aside>
<div class="bg-white shadow-sm rounded-3 mb-4 p-3">
  <a href="/a/abc123" class="align-middle link-dark">三体 S01E01</a>
  <div class="view-text text-secondary text-truncate"><a href="/d/m1">Three.Body.S01E01.1080p.WEB-DL</a></div>
  <div class="text-truncate py-2 f11 mb-1">
    <span class="fw-bold p-1">简体中文</span>
    <span class="p-1 text-secondary">SRT</span>
    <span class="rounded p-1 me-1 text-white">官方</span>
  </div>
  <div><span class="me-3 align-text-top">1.2k</span><span class="align-text-top me-3">88</span></div>
  <a class="text-dark fw-bold" href="/u/u1">上传者</a>
  <time datetime="2024-02-03T12:00:00">2024-02-03</time>
</div>
<div class="bg-white shadow-sm rounded-3 mb-4">
  <a class="link-dark align-middle" href='/a/def456'>三体 S01E01 双语</a>
  <div class="view-text text-secondary"><a href="/d/m2">Three.Body.S01E01.BluRay</a></div>
  <div class="text-truncate py-2 f11">
    <span class="p-1 fw-bold">简英</span>
    <span class="p-1 text-secondary">ASS</span>
  </div>
  <div><span class="align-text-top me-3">66</span></div>
</div>
</body></html>"""
        cards = p._parse_cards(page)
        self.assertEqual([c["sid"] for c in cards], ["abc123", "def456"])
        first, second = cards
        self.assertEqual(first["title"], "三体 S01E01")
        self.assertEqual(first["release"], "Three.Body.S01E01.1080p.WEB-DL")
        self.assertEqual((first["language"], first["lang_labels"]), ("zh-Hans", ["简体中文"]))
        self.assertEqual(first["fmt"], "srt")
        self.assertEqual(first["downloads"], 88)
        self.assertEqual(first["uploader"], "上传者")
        self.assertEqual(first["date"], "2024-02-03")
        self.assertEqual(first["source_label"], "官方")
        self.assertEqual(second["title"], "三体 S01E01 双语")
        self.assertEqual(second["release"], "Three.Body.S01E01.BluRay")
        self.assertEqual((second["language"], second["lang_labels"]), ("zh-Bi", ["简英"]))
        self.assertEqual(second["fmt"], "ass")
        self.assertEqual(second["downloads"], 66)

    def test_subhd_card_labels_before_title_are_still_scoped_to_card(self):
        p = SubHDProvider({"enabled": True, "base_url": "https://subhd.example"}, "", 5)
        page = """<html><body>
<div class="bg-white shadow-sm rounded-3 mb-4">
  <div class="text-truncate py-2 f11"><span class="p-1 fw-bold">繁體中文</span><span class="p-1 text-secondary">SRT</span></div>
  <a class="link-dark align-middle" href="/a/xyz789">三体 S01E02</a>
  <div class="view-text text-secondary"><a href="/d/m3">Three.Body.S01E02</a></div>
  <div><span class="align-text-top me-3">12</span></div>
</div>
<div class="bg-white shadow-sm rounded-3 mb-4">
  <a class="link-dark align-middle" href="/a/uvw000">三体 S01E03</a>
  <div class="view-text text-secondary"><a href="/d/m4">Three.Body.S01E03</a></div>
  <div class="text-truncate py-2 f11"><span class="p-1 fw-bold">英文</span><span class="p-1 text-secondary">SRT</span></div>
</div>
</body></html>"""
        cards = p._parse_cards(page)
        self.assertEqual([(c["sid"], c["language"]) for c in cards],
                         [("xyz789", "zh-Hant"), ("uvw000", "en")])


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

    def test_season_search_lists_pack_without_downloading_an_arbitrary_episode(self):
        self.handlers["search"] = lambda *_: [
            Candidate("subf2m", "pack", title="Show", release_name="Show S02E01-E12", language="en"),
        ]
        eng = self.make_engine(manual_dir=self.manual_dir)
        result = eng.manual_search({"title": "Show", "is_tv": True, "season": 2, "languages": ["en"]})
        self.assertEqual([c["uid"] for c in result["candidates"]], ["pack"])
        with self.assertRaisesRegex(ValueError, "集数"):
            eng.manual_download(result["search_id"], "pack")
        self.assertEqual(self.handlers["download_calls"], [])

    def test_low_score_allows_new_query_but_manual_keeps_low_score(self):
        provider = OpenSubtitlesProvider({"api_key": "key"}, "")
        def response(method, path, params, headers):
            # 首次返回英文，只有去掉年份重搜才有达到自设阈值的中文。
            first = "year" in params
            resp = Mock(status=200)
            resp.json.return_value = {"data": [{"attributes": {
                "language": "en" if first else "zh-cn", "files": [{"file_id": 1 if first else 2}],
                "feature_details": {"title": "Arrival", "feature_type": "movie", "year": 2016},
            }}]}
            return resp
        with patch.object(provider, "client") as client:
            request = client.return_value.request
            request.side_effect = response
            eng, row = self.launch({"opensubtitles": provider.search}, auto_threshold=70)
            self.assertEqual(row["status"], "downloaded", row["error"])
            self.assertEqual(self.handlers["download_calls"], ["opensubtitles:2"])
            self.assertEqual(request.call_count, 2)
            result = eng.manual_search({"media_id": row["id"]})
            self.assertEqual([c["uid"] for c in result["candidates"]], ["opensubtitles:1"])
            self.assertEqual(request.call_count, 3)

    def test_best_score_is_available_if_every_alias_misses_threshold(self):
        provider = OpenSubtitlesProvider({"api_key": "key"}, "")
        with patch.object(provider, "client") as client:
            request = client.return_value.request
            request.return_value.status = 200
            request.return_value.json.return_value = {"data": [{"attributes": {
                "language": "en", "files": [{"file_id": 1}],
                "feature_details": {"title": "Arrival", "year": 2016},
            }}]}
            _, row = self.launch({"opensubtitles": provider.search}, auto_threshold=90)
        self.assertEqual(request.call_count, 2)
        self.assertEqual(row["status"], "not_found")
        self.assertIn("低于自动下载阈值", row["error"])
        self.assertEqual(self.handlers["download_calls"], [])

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

    def test_corrected_language_must_still_be_missing_before_saving(self):
        self.handlers["download_by_provider"] = {
            "subf2m": lambda _: DownloadResult(filename="bad.srt", data=SRT_ZH_HANT, language="zh-Hans"),
        }
        providers = {k: match(k) for k in ("subf2m", "subtitlecat")}
        _, row = self.launch(providers, languages=["zh-Hans"])
        self.assertEqual(row["provider"], "subtitlecat")
        self.assertEqual(row["subtitle_lang"], "zh-Hans")
        self.assertEqual(self.handlers["download_calls"], ["subf2m:hit", "subtitlecat:hit"])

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
