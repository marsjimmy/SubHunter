"""整季包复用的离线测试，分别统计下载、解压和实际写入。"""
import io
import unittest
import zipfile
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

from test_subhunter import EngineTestBase, SRT_EN, SRT_ZH, touch
from subhunter.matcher import Candidate
from subhunter.providers.base import DownloadResult, Provider, ProviderError
from subhunter.season_cache import SeasonPackCache, SubtitleDownload
from subhunter.subtitles import SubtitleFile, extract_subtitle_files


def track_waiter(waiting):
    """确定第二个任务已开始等待同一次下载，避免依赖线程调度速度。"""
    class WaitingFuture(Future):
        def result(self, timeout=None):
            waiting.set()
            return super().result(timeout=5)

    return patch("subhunter.season_cache.Future", WaitingFuture)


def season_zip(episodes):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for n in episodes:
            for lang, body in (("zh", SRT_ZH), ("en", SRT_EN)):
                marker = f"episode-{n:02d}-{lang}".encode()
                archive.writestr(f"Season 01/{n:02d}.{lang}.srt", body.replace(b"\n\n", b"\n" + marker + b"\n\n", 1))
    return DownloadResult("PackShow.S01.zip", buf.getvalue())


def pack(media, ctx):
    return [Candidate("subf2m", "pack:1", title="PackShow", release_name="PackShow.S01.Complete.1080p.WEB-DL",
                      language=ctx.languages[0], is_tv=True)]


class SeasonDownloadTests(EngineTestBase):
    def add_video(self, n):
        name = f"PackShow.S01E{n:02d}.1080p.WEB-DL.mkv"
        touch(str(Path(self.lib) / "PackShow" / "Season 01" / name), 30 * 1024 * 1024)
        return name

    def test_36_episodes_share_download_and_extraction(self):
        videos = [self.add_video(n) for n in range(1, 37)]
        archive = season_zip(range(1, 37))
        self.handlers.update(search=pack, download=lambda cand: archive)
        eng = self.make_engine(workers=4, languages=["zh-Hans"])
        eng.start()
        with patch("subhunter.engine.extract_subtitle_files", wraps=extract_subtitle_files) as extract:
            eng.scan()
            self.wait_idle(eng)
        for n, name in enumerate(videos, 1):
            row = self.status_of(eng, name)
            self.assertEqual(row["status"], "downloaded", row["error"])
            self.assertIn(f"episode-{n:02d}-zh".encode(), Path(row["subtitle_path"]).read_bytes())
        self.assertEqual(len(eng.db.list_subtitles(limit=50)), 36)
        self.assertEqual((len(self.handlers["download_calls"]), extract.call_count), (1, 1))
        self.assertEqual(eng.db.usage_totals()["subf2m"]["downloaded"], 1)

    def manual(self, eng, episode, language="zh-Hans"):
        res = eng.manual_search({"title": "PackShow", "is_tv": True, "season": 1,
                                 "episode": episode, "languages": [language]})
        return eng.manual_download(res["search_id"], res["candidates"][0]["uid"])

    def test_manual_and_auto_reselect_language_and_refresh_on_full_scan(self):
        archive = season_zip([1, 2])
        self.handlers.update(search=pack, download=lambda cand: archive)
        name = self.add_video(1)
        eng = self.make_engine(languages=["zh-Hans"], manual_dir=self.manual_dir)
        eng.start()
        eng.scan()
        self.wait_idle(eng)
        path = self.status_of(eng, name)["subtitle_path"]
        self.assertIn(b"episode-01-zh", Path(path).read_bytes())
        out = self.manual(eng, 2, "en")
        self.assertIn(b"episode-02-en", Path(out["file_path"]).read_bytes())
        self.assertEqual(self.handlers["download_calls"], ["pack:1"])
        eng.scan(full=True)
        self.wait_idle(eng)
        self.assertEqual(self.handlers["download_calls"], ["pack:1"] * 2)
        eng.invalidate_providers()
        self.manual(eng, 1, "en")
        self.assertEqual(self.handlers["download_calls"], ["pack:1"] * 3)

    def test_missing_episode_falls_back_without_losing_the_other_episodes(self):
        first, second = season_zip([1, 3]), season_zip([2, 4])

        def search(media, ctx):
            candidates = pack(media, ctx)
            fallback = pack(media, ctx)[0]
            fallback.uid = "pack:2"
            candidates[0].downloads = 1000
            return candidates + [fallback]

        self.handlers.update(search=search, download=lambda c: first if c.uid == "pack:1" else second)
        videos = [self.add_video(n) for n in (1, 2, 3)]
        eng = self.make_engine(languages=["zh-Hans"])
        eng.start()
        eng.scan()
        self.wait_idle(eng)
        for n, name in enumerate(videos, 1):
            row = self.status_of(eng, name)
            self.assertEqual(row["status"], "downloaded", row["error"])
            self.assertIn(f"episode-{n:02d}-zh".encode(), Path(row["subtitle_path"]).read_bytes())
        self.assertCountEqual(self.handlers["download_calls"], ["pack:1", "pack:2"])

    def test_single_episode_direct_download_is_not_a_shared_pack(self):
        def search(media, ctx):
            cand = pack(media, ctx)[0]
            cand.ref["episode"] = media.episode
            return [cand]

        def direct(cand):
            n = cand.ref["episode"]
            return DownloadResult(f"S01E{n:02d}.srt", SRT_ZH.replace(b"\n\n", f" ep{n}\n\n".encode()))

        self.handlers.update(search=search, download=direct)
        eng = self.make_engine(manual_dir=self.manual_dir)
        for n in (1, 2):
            self.assertIn(f"ep{n}".encode(), Path(self.manual(eng, n)["file_path"]).read_bytes())
        self.assertEqual(self.handlers["download_calls"], ["pack:1"] * 2)

    def test_cancel_first_downloader_still_saves_the_waiting_episode(self):
        waiting, release = Event(), Event()
        videos = {n: self.add_video(n) for n in (1, 2)}
        owner = []

        def search(media, ctx):
            cand = pack(media, ctx)[0]
            cand.ref["episode"] = media.episode
            return [cand]

        def download(cand):
            owner.append(cand.ref["episode"])
            self.assertTrue(release.wait(10))
            return season_zip([1, 2])

        self.handlers.update(search=search, download=download)
        eng = self.make_engine(workers=2, languages=["zh-Hans"])
        eng.start()
        with track_waiter(waiting):
            try:
                eng.scan()
                self.assertTrue(waiting.wait(5))
                cancelled = videos[owner[0]]
                eng.cancel_task(self.status_of(eng, cancelled)["id"])
            finally:
                release.set()
            self.wait_idle(eng)
        self.assertEqual(len(owner), 1)
        self.assertEqual(self.status_of(eng, cancelled)["status"], "cancelled")
        self.assertEqual(self.status_of(eng, cancelled)["subtitle_path"], "")
        other = next(name for name in videos.values() if name != cancelled)
        self.assertEqual(self.status_of(eng, other)["status"], "downloaded")
        self.assertEqual(len(eng.db.list_subtitles()), 1)
        self.assertEqual(eng.db.usage_totals()["subf2m"]["downloaded"], 1)

    def test_failed_download_and_broken_zip_can_retry(self):
        download = Mock(side_effect=[ProviderError("超时"), DownloadResult("pack.zip", b"PK\x03\x04bad"),
                                     season_zip([1, 2])])
        self.handlers.update(search=pack, download=download)
        eng = self.make_engine(manual_dir=self.manual_dir)
        for message in ("超时", "压缩包损坏"):
            with self.assertRaisesRegex(ValueError, message):
                self.manual(eng, 1)
        self.assertIn(b"episode-01-zh", Path(self.manual(eng, 1)["file_path"]).read_bytes())
        self.assertEqual(download.call_count, 3)
        self.assertEqual(eng.db.usage_totals()["subf2m"]["downloaded"], 1)


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.provider = Provider({}, "")
        self.load = Mock(side_effect=lambda: SubtitleDownload([
            SubtitleFile("01.srt", b"1"), SubtitleFile("02.srt", b"2")]))

    def test_source_isolation_expiry_and_lru(self):
        cache = SeasonPackCache(ttl=60, max_packs=2)
        other = Provider({}, "")
        with patch("subhunter.season_cache.monotonic", return_value=100) as clock:
            first = cache.get(self.provider, "1", self.load)
            second = cache.get(other, "1", self.load)
            self.assertIsNot(first, second)
            self.assertIs(cache.get(self.provider, "1", self.load), first)
            cache.get(self.provider, "2", self.load)
            self.assertIs(cache.get(self.provider, "1", self.load), first)
            self.assertIsNot(cache.get(other, "1", self.load), second)
            clock.return_value += 60
            self.assertIsNot(cache.get(self.provider, "1", self.load), first)

    def test_size_limit_and_oversize(self):
        cache = SeasonPackCache(max_bytes=3)
        first = cache.get(self.provider, "1", self.load)
        cache.get(self.provider, "2", self.load)
        self.assertIsNot(cache.get(self.provider, "1", self.load), first)
        oversized = Mock(side_effect=lambda: SubtitleDownload([SubtitleFile("1.srt", b"1234")] * 2))
        cache.get(self.provider, "large", oversized)
        cache.get(self.provider, "large", oversized)
        self.assertEqual(oversized.call_count, 2)

    def test_failed_direct_link_does_not_fail_other_episodes(self):
        cache = SeasonPackCache()
        waiting, started = Event(), Event()

        def failed():
            started.set()
            self.assertTrue(waiting.wait(5))
            raise ProviderError("单集链接失效")

        with track_waiter(waiting), ThreadPoolExecutor(2) as pool:
            first = pool.submit(cache.get, self.provider, "1", failed)
            self.assertTrue(started.wait(5))
            other = pool.submit(cache.get, self.provider, "1", self.load)
            with self.assertRaisesRegex(ProviderError, "单集链接失效"):
                first.result(5)
            self.assertIs(other.result(5), cache.get(self.provider, "1", self.load))
        self.load.assert_called_once()

    def test_clear_during_download_keeps_new_generation_and_wakes_waiters(self):
        cache = SeasonPackCache()
        started, waiting, release = Event(), Event(), Event()

        def slow_load():
            started.set()
            self.assertTrue(release.wait(5))
            return self.load()

        with track_waiter(waiting), ThreadPoolExecutor(2) as pool:
            first = pool.submit(cache.get, self.provider, "1", slow_load)
            self.assertTrue(started.wait(5))
            other = pool.submit(cache.get, self.provider, "1", self.load)
            self.assertTrue(waiting.wait(5))
            cache.clear()
            fresh = cache.get(self.provider, "1", self.load)
            release.set()
            self.assertIs(first.result(5), other.result(5))
            self.assertIsNot(first.result(5), fresh)
            self.assertIs(cache.get(self.provider, "1", self.load), fresh)
        self.assertEqual(self.load.call_count, 2)
