"""任务取消回归测试：取消排队中 / 搜索中的任务后不会继续写入字幕。"""
from __future__ import annotations

import json
import os
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import test_subhunter as th

from subhunter import engine as engine_mod
from subhunter.providers.base import DownloadResult

SUBTITLE_SUFFIXES = (".srt", ".ass", ".ssa", ".sub")


class CancelTaskMixin:
    def inject_media_dirs(self, workers=None):
        """测试环境（如 Windows）下 POSIX 路径校验会丢弃临时目录，这里把真实目录注入引擎设置。

        Linux 上 sanitize_settings 会保留 media_dirs，注入逻辑不会生效，测试保持原样。
        """
        original = engine_mod.load_settings

        def load_with_dirs(db):
            cfg = original(db)
            if not cfg.get("media_dirs"):
                cfg["media_dirs"] = [self.lib]
            if workers:
                cfg["workers"] = workers
            return cfg

        patcher = mock.patch.object(engine_mod, "load_settings", side_effect=load_with_dirs)
        patcher.start()
        self.addCleanup(patcher.stop)


class CancelTaskTests(CancelTaskMixin, th.EngineTestBase):
    movie = "Arrival.2016.1080p.WEB-DL.mkv"

    def make_engine(self, **settings):
        eng = super().make_engine(**settings)
        self.inject_media_dirs()
        return eng

    def add_movie(self, name=None):
        name = name or self.movie
        th.touch(os.path.join(self.lib, "movies", name), 30 * 1024 * 1024)
        return name

    def subtitle_files(self):
        return sorted(
            str(p) for p in Path(self.lib).rglob("*")
            if p.is_file() and p.suffix.lower() in SUBTITLE_SUFFIXES
        )

    def test_cancel_while_downloading_does_not_write_subtitle(self):
        """字幕数据已下载、尚未落盘时取消：不得写入文件、不得新增字幕记录。"""
        name = self.add_movie()
        started = threading.Event()
        release = threading.Event()

        def download(cand):
            started.set()
            release.wait(15)
            return DownloadResult(filename="ok.srt", data=th.SRT_ZH, language="zh-Hans")

        self.handlers["download"] = download
        eng = self.make_engine(workers=1, languages=["zh-Hans"])
        eng.start()
        eng.scan()
        self.assertTrue(started.wait(10), "任务未进入下载阶段")
        row = self.status_of(eng, name)
        self.assertEqual(row["status"], "searching")

        res = eng.cancel_task(row["id"])
        self.assertTrue(res["cancelled"])
        self.assertEqual(res["status"], "cancelled")
        self.assertEqual(self.status_of(eng, name)["status"], "cancelled")

        release.set()
        self.wait_idle(eng)

        row = self.status_of(eng, name)
        self.assertEqual(row["status"], "cancelled")
        self.assertEqual(row["subtitle_path"], "")
        self.assertEqual(row["error"], "已手动取消")
        self.assertEqual(self.subtitle_files(), [])
        self.assertEqual(eng.db.list_subtitles(media_id=row["id"]), [])
        self.assertEqual(eng.db.query("SELECT * FROM subtitles"), [])
        self.assertEqual(eng.db.usage_totals().get("subf2m", {}).get("downloaded", 0), 0)
        self.assertEqual(len(self.handlers["download_calls"]), 1)

    def test_cancel_then_retry_while_old_worker_still_running(self):
        """取消后立刻重试：旧 worker 仍在下载，其结果不得落盘，需由新一轮任务重新搜索下载。"""
        name = self.add_movie()
        started = threading.Event()
        release = threading.Event()
        calls = {"n": 0}

        def download(cand):
            calls["n"] += 1
            if calls["n"] == 1:
                started.set()
                release.wait(15)
            return DownloadResult(filename="ok.srt", data=th.SRT_ZH, language="zh-Hans")

        self.handlers["download"] = download
        eng = self.make_engine(workers=1, languages=["zh-Hans"])
        eng.start()
        eng.scan()
        self.assertTrue(started.wait(10), "任务未进入下载阶段")
        row = self.status_of(eng, name)
        self.assertTrue(eng.cancel_task(row["id"])["cancelled"])

        retry = eng.retry_task(row["id"])
        self.assertEqual(retry["status"], "pending")
        self.assertEqual(self.status_of(eng, name)["status"], "pending")
        # 旧 worker 尚未退出，此刻不应有任何字幕文件
        self.assertEqual(self.subtitle_files(), [])

        release.set()
        self.wait_idle(eng)
        row = self.status_of(eng, name)
        self.assertEqual(row["status"], "downloaded")
        self.assertEqual(calls["n"], 2)
        self.assertEqual(len(self.subtitle_files()), 1)
        self.assertEqual(len(eng.db.list_subtitles(media_id=row["id"])), 1)

    def test_cancel_while_searching_stops_download_and_write(self):
        """字幕库请求返回前取消：返回后不得再下载候选，更不得写入字幕。"""
        name = self.add_movie()
        started = threading.Event()
        release = threading.Event()

        def search(media, ctx):
            started.set()
            release.wait(15)
            return th.default_search(media, ctx)

        self.handlers["search"] = search
        eng = self.make_engine(workers=1, languages=["zh-Hans"])
        eng.start()
        eng.scan()
        self.assertTrue(started.wait(10), "任务未进入搜索阶段")
        row = self.status_of(eng, name)
        self.assertEqual(row["status"], "searching")

        self.assertTrue(eng.cancel_task(row["id"])["cancelled"])
        release.set()
        self.wait_idle(eng)

        row = self.status_of(eng, name)
        self.assertEqual((row["status"], row["subtitle_path"]), ("cancelled", ""))
        self.assertEqual(self.handlers["download_calls"], [])
        self.assertEqual(self.subtitle_files(), [])
        self.assertEqual(eng.db.list_subtitles(media_id=row["id"]), [])
        self.assertEqual(len(self.handlers["search_calls"]), 1)
        self.assertEqual(eng.db.status_counts().get("downloaded", 0), 0)

    def test_cancel_pending_task_is_never_processed(self):
        """排队中的任务取消后，worker 取到它也不会搜索或下载。"""
        first, second = "Arrival.2016.1080p.WEB-DL.mkv", "Zodiac.2007.1080p.WEB-DL.mkv"
        for name in (first, second):
            self.add_movie(name)
        started = threading.Event()
        release = threading.Event()

        def search(media, ctx):
            if not started.is_set():
                started.set()
                release.wait(15)
            return th.default_search(media, ctx)

        self.handlers["search"] = search
        eng = self.make_engine(workers=1, languages=["zh-Hans"])
        eng.start()
        eng.scan()
        self.assertTrue(started.wait(10))
        th.wait_until(lambda: eng.db.status_counts().get("pending", 0) == 1, timeout=10)
        rows = eng.db.query("SELECT id, filename, status FROM media ORDER BY id")
        pending = next(r for r in rows if r["status"] == "pending")
        searching = next(r for r in rows if r["status"] == "searching")

        res = eng.cancel_task(pending["id"])
        self.assertTrue(res["cancelled"])
        release.set()
        self.wait_idle(eng)

        cancelled = eng.db.get_media(pending["id"])
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(cancelled["subtitle_path"], "")
        searched_titles = [c["title"] for c in self.handlers["search_calls"]]
        self.assertNotIn(cancelled["title"], searched_titles)
        self.assertEqual(eng.db.list_subtitles(media_id=pending["id"]), [])
        # 另一个未取消的任务正常完成
        done = eng.db.get_media(searching["id"])
        self.assertEqual(done["status"], "downloaded")
        subs = self.subtitle_files()
        self.assertEqual(len(subs), 1)
        self.assertIn(Path(searching["filename"]).stem, subs[0])
        self.assertNotIn(Path(cancelled["filename"]).stem, subs[0])

    def test_cancel_downloaded_task_is_rejected(self):
        name = self.add_movie()
        eng = self.make_engine(workers=1, languages=["zh-Hans"])
        eng.start()
        eng.scan()
        self.wait_idle(eng)
        row = self.status_of(eng, name)
        self.assertEqual(row["status"], "downloaded")
        self.assertEqual(len(self.subtitle_files()), 1)

        res = eng.cancel_task(row["id"])
        self.assertFalse(res["cancelled"])
        self.assertEqual(res["status"], "downloaded")
        self.assertIn("无法取消", res["message"])
        self.assertEqual(self.status_of(eng, name)["status"], "downloaded")
        self.assertEqual(len(self.subtitle_files()), 1)
        self.assertEqual(len(eng.db.list_subtitles(media_id=row["id"])), 1)

    def test_batch_cancel_mixed_tasks(self):
        names = ["Arrival.2016.1080p.WEB-DL.mkv", "Zodiac.2007.1080p.WEB-DL.mkv",
                 "Whiplash.2014.1080p.WEB-DL.mkv"]
        for name in names:
            self.add_movie(name)
        started = threading.Event()
        release = threading.Event()

        def search(media, ctx):
            started.set()
            release.wait(15)
            return th.default_search(media, ctx)

        self.handlers["search"] = search
        eng = self.make_engine(workers=2, languages=["zh-Hans"])
        eng.start()
        eng.scan()
        self.assertTrue(started.wait(10))
        th.wait_until(lambda: eng.db.status_counts().get("searching", 0) == 2
                      and eng.db.status_counts().get("pending", 0) == 1, timeout=10)
        rows = eng.db.query("SELECT id, status FROM media ORDER BY id")
        self.assertEqual(sorted(r["status"] for r in rows), ["pending", "searching", "searching"])
        ids = [r["id"] for r in rows]

        res = eng.cancel_tasks(ids + [999999])
        self.assertEqual((res["cancelled"], res["skipped"], res["total"]), (3, 1, 4))
        self.assertEqual(set(res["ids"]), set(ids))
        with self.assertRaises(ValueError):
            eng.cancel_tasks([])

        release.set()
        self.wait_idle(eng)
        counts = eng.db.status_counts()
        self.assertEqual(counts.get("cancelled", 0), 3)
        self.assertEqual(counts.get("downloaded", 0), 0)
        self.assertEqual(counts.get("pending", 0), 0)
        self.assertEqual(counts.get("searching", 0), 0)
        self.assertEqual(self.subtitle_files(), [])
        self.assertEqual(eng.db.query("SELECT * FROM subtitles"), [])
        self.assertEqual(self.handlers["download_calls"], [])
        for row in eng.db.query("SELECT status, subtitle_path FROM media"):
            self.assertEqual((row["status"], row["subtitle_path"]), ("cancelled", ""))

    def test_cancel_unknown_or_repeated_task(self):
        eng = self.make_engine(workers=1, languages=["zh-Hans"])
        eng.start()
        with self.assertRaises(ValueError):
            eng.cancel_task(123456)

        name = self.add_movie()
        started = threading.Event()
        release = threading.Event()

        def search(media, ctx):
            started.set()
            release.wait(15)
            return th.default_search(media, ctx)

        self.handlers["search"] = search
        eng.scan()
        self.assertTrue(started.wait(10))
        row = self.status_of(eng, name)
        self.assertTrue(eng.cancel_task(row["id"])["cancelled"])
        again = eng.cancel_task(row["id"])
        self.assertFalse(again["cancelled"])
        self.assertEqual(again["status"], "cancelled")
        release.set()
        self.wait_idle(eng)
        self.assertEqual(self.subtitle_files(), [])

    def test_cancelled_task_survives_scan_and_can_retry(self):
        name = self.add_movie()
        started = threading.Event()
        release = threading.Event()
        calls = {"n": 0}

        def search(media, ctx):
            calls["n"] += 1
            if calls["n"] == 1:
                started.set()
                release.wait(15)
            return th.default_search(media, ctx)

        self.handlers["search"] = search
        eng = self.make_engine(workers=1, languages=["zh-Hans"])
        eng.start()
        eng.scan()
        self.assertTrue(started.wait(10))
        row = self.status_of(eng, name)
        self.assertTrue(eng.cancel_task(row["id"])["cancelled"])
        release.set()
        self.wait_idle(eng)
        self.assertEqual(self.status_of(eng, name)["status"], "cancelled")
        self.assertEqual(self.subtitle_files(), [])

        # 增量扫描与全量扫描都不应让已取消任务自动复活
        eng.scan()
        self.wait_idle(eng)
        eng.scan(full=True)
        self.wait_idle(eng)
        self.assertEqual(self.status_of(eng, name)["status"], "cancelled")
        self.assertEqual(calls["n"], 1)
        self.assertEqual(self.subtitle_files(), [])

        # 手动重试可以恢复搜索并正常写入字幕
        res = eng.retry_task(row["id"])
        self.assertEqual(res["status"], "pending")
        self.wait_idle(eng)
        row = self.status_of(eng, name)
        self.assertEqual(row["status"], "downloaded")
        self.assertEqual(len(self.subtitle_files()), 1)
        self.assertEqual(len(eng.db.list_subtitles(media_id=row["id"])), 1)
        self.assertEqual(calls["n"], 2)


class CancelAllByFilterTests(CancelTaskMixin, th.EngineTestBase):
    """「全选所有」相关：筛选计数与按筛选条件批量取消。"""

    def make_engine(self, **settings):
        eng = super().make_engine(**settings)
        self.inject_media_dirs()
        return eng

    def add_task(self, eng, name, status, kind="video", title="", error="", seq=1):
        path = os.path.join(self.lib, "seed", name).replace("\\", "/")
        return eng.db.insert_media({
            "path": path,
            "directory": os.path.dirname(path).replace("\\", "/"),
            "filename": name,
            "kind": kind,
            "title": title or name.split(".")[0],
            "status": status,
            "error": error,
            "discovered_at": float(seq),
            "updated_at": float(seq),
        })

    def test_filter_counts_and_cancel_all_by_filter(self):
        eng = self.make_engine()
        p1 = self.add_task(eng, "Dune.2021.1080p.WEB-DL.mkv", "pending", title="Dune", seq=1)
        p2 = self.add_task(eng, "Dune.Part.Two.2024.1080p.mkv", "searching", title="Dune Part Two", seq=2)
        p3 = self.add_task(eng, "Arrival.2016.1080p.WEB-DL.mkv", "pending", title="Arrival", seq=3)
        p4 = self.add_task(eng, "Zodiac.2007.1080p.WEB-DL.mkv", "searching", kind="strm", title="Zodiac", seq=4)
        done = self.add_task(eng, "Dune.1984.1080p.mkv", "downloaded", title="Dune", seq=5)
        failed = self.add_task(eng, "Dune.Failed.1984.mkv", "failed", title="Dune", error="未找到", seq=6)
        self.add_task(eng, "Other.Cancelled.mkv", "cancelled", seq=7)

        # 筛选计数与 /api/tasks 列表口径一致（status=pending 含排队中与搜索中）
        self.assertEqual(eng.db.media_filter_counts(), {"total": 7, "active": 4})
        self.assertEqual(eng.db.media_filter_counts(status="pending"), {"total": 4, "active": 4})
        self.assertEqual(eng.db.media_filter_counts(query="Dune"), {"total": 4, "active": 2})
        self.assertEqual(eng.db.media_filter_counts(query="  Dune  "), {"total": 4, "active": 2})
        self.assertEqual(eng.db.media_filter_counts(kind="strm"), {"total": 1, "active": 1})
        self.assertEqual(eng.db.media_filter_counts(status="downloaded"), {"total": 1, "active": 0})
        self.assertEqual(eng.db.cancellable_media_ids(query="Dune"), [p1, p2])

        # 按筛选条件取消：只取消匹配且处于排队中/搜索中的任务，其他状态保持不变
        res = eng.cancel_tasks_by_filter(query="Dune")
        self.assertEqual((res["cancelled"], res["skipped"], res["total"]), (2, 0, 2))
        self.assertEqual(set(res["ids"]), {p1, p2})
        self.assertEqual(eng.db.get_media(p1)["status"], "cancelled")
        self.assertEqual(eng.db.get_media(p2)["status"], "cancelled")
        self.assertEqual(eng.db.get_media(done)["status"], "downloaded")
        self.assertEqual(eng.db.get_media(failed)["status"], "failed")

        # 全选所有并排除部分任务：非法排除项被忽略
        res = eng.cancel_tasks_by_filter(status="all", exclude=[p3, "bad", None, 0, -5])
        self.assertEqual((res["cancelled"], res["skipped"], res["total"]), (1, 0, 1))
        self.assertEqual(res["ids"], [p4])
        self.assertEqual(eng.db.get_media(p3)["status"], "pending")

        # 筛选结果没有可取消任务时返回空结果，不报错
        res = eng.cancel_tasks_by_filter(status="downloaded")
        self.assertEqual((res["cancelled"], res["skipped"], res["total"], res["ids"]), (0, 0, 0, []))

        res = eng.cancel_tasks_by_filter(status="pending")
        self.assertEqual((res["cancelled"], res["skipped"], res["total"]), (1, 0, 1))
        self.assertEqual(res["ids"], [p3])
        self.assertEqual(eng.db.get_media(p3)["status"], "cancelled")

    def test_delete_tasks_by_ids_and_filter(self):
        """批量删除：按 ID 与按筛选条件删除记录；排队中/搜索中的任务跳过，字幕记录级联删除。"""
        eng = self.make_engine()
        c1 = self.add_task(eng, "Dune.2021.1080p.WEB-DL.mkv", "cancelled", title="Dune", seq=1)
        c2 = self.add_task(eng, "Dune.Part.Two.2024.1080p.mkv", "cancelled", title="Dune Part Two", seq=2)
        p3 = self.add_task(eng, "Arrival.2016.1080p.WEB-DL.mkv", "pending", title="Arrival", seq=3)
        s4 = self.add_task(eng, "Zodiac.2007.1080p.mkv", "searching", title="Zodiac", seq=4)
        done = self.add_task(eng, "Whiplash.2014.1080p.mkv", "downloaded", title="Whiplash", seq=5)
        eng.db.add_subtitle({
            "media_id": done, "media_path": eng.db.get_media(done)["path"],
            "file_path": os.path.join(self.lib, "Whiplash.zh.srt"), "language": "zh-Hans",
            "provider": "subf2m", "provider_name": "subf2m", "release_name": "Whiplash",
            "score": 88.0, "format": "srt", "size": 1024, "downloaded_at": 1.0, "manual": 0,
        })

        # 按筛选条件删除：已取消页签下全选所有，只删除已取消记录
        res = eng.delete_tasks_by_filter(status="cancelled")
        self.assertEqual((res["deleted"], res["skipped"], res["total"]), (2, 0, 2))
        self.assertEqual(set(res["ids"]), {c1, c2})
        self.assertIsNone(eng.db.get_media(c1))
        self.assertIsNone(eng.db.get_media(c2))
        for mid in (p3, s4, done):
            self.assertIsNotNone(eng.db.get_media(mid))

        # 按 ID 删除：排队中/搜索中、已删除与不存在的任务计入跳过
        res = eng.delete_tasks([p3, s4, c1, 999999, "bad", 0, -1])
        self.assertEqual((res["deleted"], res["skipped"], res["total"]), (0, 4, 4))
        self.assertEqual(res["ids"], [])

        # 空列表与超过上限
        with self.assertRaises(ValueError):
            eng.delete_tasks([])
        with self.assertRaises(ValueError):
            eng.delete_tasks(list(range(1, 502)))

        # 按筛选条件删除全部（排除已下载）：pending/searching 跳过
        res = eng.delete_tasks_by_filter(status="all", exclude=[done, "bad", 0, -5])
        self.assertEqual((res["deleted"], res["skipped"], res["total"]), (0, 2, 2))
        self.assertIsNotNone(eng.db.get_media(p3))
        self.assertIsNotNone(eng.db.get_media(s4))

        # 删除已下载记录：字幕记录一并级联删除，状态不限
        res = eng.delete_tasks([done])
        self.assertEqual((res["deleted"], res["skipped"], res["total"]), (1, 0, 1))
        self.assertEqual(res["ids"], [done])
        self.assertIsNone(eng.db.get_media(done))
        self.assertEqual(eng.db.query("SELECT * FROM subtitles"), [])
        self.assertEqual(eng.db.media_filter_counts(), {"total": 2, "active": 2})

        # 按筛选条件删除时没有匹配记录：返回空结果，不报错
        res = eng.delete_tasks_by_filter(status="cancelled")
        self.assertEqual((res["deleted"], res["skipped"], res["total"], res["ids"]), (0, 0, 0, []))


class CancelTaskApiTests(CancelTaskMixin, th.EngineTestBase):
    def setUp(self):
        super().setUp()
        self.httpd = None
        self.port = 0
        self.inject_media_dirs(workers=1)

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
        from subhunter.config import save_provider_config, save_settings
        from subhunter.db import Database

        handlers = self.handlers
        active = ["subf2m"]

        def fake_build(configs, data_dir, timeout=20.0):
            return {
                pid: th.FakeProvider(handlers, pid=pid, enabled=pid in active, data_dir=data_dir, timeout=timeout)
                for pid in ("subf2m", "subtitlecat", "subhd", "opensubtitles", "subdl", "assrt", "zimuku")
            }

        patcher = mock.patch.object(engine_mod, "build_providers", side_effect=fake_build)
        patcher.start()
        self.addCleanup(patcher.stop)
        db = Database(os.path.join(self.data, "subhunter.db"))
        save_settings(db, {"watch_enabled": False, "scan_enabled": False, "scan_on_start": False, "auto_check_updates": False})
        for pid in ("subf2m", "subtitlecat", "subhd", "opensubtitles", "subdl", "assrt", "zimuku"):
            save_provider_config(db, pid, {"enabled": pid in active})
        httpd, eng = server_mod.create_server("127.0.0.1", 0, self.data)
        self.engines.append(eng)
        self.httpd = httpd
        self.port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()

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

    def subtitle_files(self):
        return sorted(
            str(p) for p in Path(self.lib).rglob("*")
            if p.is_file() and p.suffix.lower() in SUBTITLE_SUFFIXES
        )

    def test_cancel_api_endpoints_and_no_write(self):
        """经 HTTP 接口取消正在搜索的任务后，搜索返回也不会下载或写入字幕。"""
        for name in ("Arrival.2016.1080p.WEB-DL.mkv", "Zodiac.2007.1080p.WEB-DL.mkv"):
            th.touch(os.path.join(self.lib, "movies", name), 30 * 1024 * 1024)
        started = threading.Event()
        release = threading.Event()

        def search(media, ctx):
            if not started.is_set():
                started.set()
                release.wait(20)
            return th.default_search(media, ctx)

        self.handlers["search"] = search
        self.start_server()
        code, data = self.call("POST", "/api/scan", {"full": False})
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertTrue(started.wait(15), "任务未进入搜索")
        eng = self.engines[-1]
        th.wait_until(lambda: eng.db.status_counts().get("pending", 0) == 1
                      and eng.db.status_counts().get("searching", 0) == 1, timeout=10)
        rows = {r["status"]: r for r in eng.db.query("SELECT id, status, title FROM media")}
        searching_id = rows["searching"]["id"]
        pending_id = rows["pending"]["id"]

        code, data = self.call("GET", "/api/tasks?status=all&page=1&page_size=10")
        self.assertEqual(code, 200)
        self.assertEqual(data["counts"]["pending"], 2)
        self.assertEqual(data["counts"]["cancelled"], 0)
        self.assertEqual(data["status_labels"]["cancelled"], "已取消")

        # 单个取消排队中的任务
        code, data = self.call("POST", f"/api/tasks/{pending_id}/cancel")
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertTrue(data["cancelled"])
        self.assertEqual(data["status"], "cancelled")
        self.assertEqual(eng.db.get_media(pending_id)["status"], "cancelled")

        # 批量取消：正在搜索的任务被取消，重复传入的已取消任务与不存在的 ID 计入跳过
        code, data = self.call("POST", "/api/tasks/cancel", {"ids": [searching_id, pending_id, 999999]})
        self.assertEqual(code, 200)
        self.assertEqual((data["cancelled"], data["skipped"], data["total"]), (1, 2, 3))
        self.assertEqual(data["ids"], [searching_id])
        self.assertEqual(eng.db.get_media(searching_id)["status"], "cancelled")

        # 不存在任务与非法参数
        code, data = self.call("POST", "/api/tasks/999999/cancel")
        self.assertEqual(code, 400)
        self.assertFalse(data["ok"])
        code, data = self.call("POST", "/api/tasks/cancel", {"ids": "1,2"})
        self.assertEqual(code, 400)
        code, data = self.call("POST", "/api/tasks/cancel", {"ids": []})
        self.assertEqual(code, 400)

        # 放行正在阻塞的搜索：不得再下载候选、写入字幕或新增字幕记录
        release.set()
        self.wait_idle(eng)
        counts = eng.db.status_counts()
        self.assertEqual(counts.get("cancelled", 0), 2)
        self.assertEqual(counts.get("pending", 0), 0)
        self.assertEqual(counts.get("searching", 0), 0)
        self.assertEqual(counts.get("downloaded", 0), 0)
        self.assertEqual(self.handlers["download_calls"], [])
        self.assertEqual(self.subtitle_files(), [])
        self.assertEqual(eng.db.query("SELECT * FROM subtitles"), [])
        for row in eng.db.query("SELECT status, subtitle_path FROM media"):
            self.assertEqual((row["status"], row["subtitle_path"]), ("cancelled", ""))

        code, data = self.call("GET", "/api/tasks?status=cancelled")
        self.assertEqual(code, 200)
        self.assertEqual(data["total"], 2)
        code, data = self.call("GET", "/api/stats")
        self.assertEqual(data["stats"]["counts"]["cancelled"], 2)
        self.assertEqual(data["stats"]["counts"]["pending"], 0)
        code, data = self.call("GET", "/api/logs?limit=30")
        self.assertTrue(any("取消" in item["message"] for item in data["items"]))

        # 取消后可以正常重试并完成下载
        code, data = self.call("POST", f"/api/tasks/{searching_id}/retry", {})
        self.assertEqual(code, 200)
        th.wait_until(lambda: eng.db.get_media(searching_id)["status"] == "downloaded", timeout=20)
        self.assertEqual(len(self.subtitle_files()), 1)

    def test_tasks_filter_counts_and_cancel_all_api(self):
        """任务列表返回筛选计数；按筛选条件全选取消（可排除任务）经 HTTP 接口生效。"""
        self.start_server()
        eng = self.engines[-1]

        def add(name, status, kind="video", title="", error="", seq=1):
            path = os.path.join(self.lib, "api", name).replace("\\", "/")
            return eng.db.insert_media({
                "path": path, "directory": os.path.dirname(path).replace("\\", "/"),
                "filename": name, "kind": kind, "title": title or name.split(".")[0],
                "status": status, "error": error, "discovered_at": float(seq), "updated_at": float(seq),
            })

        pending_ids = [add(f"Show.S01E{i:02d}.1080p.mkv", "pending", title="Show", seq=i) for i in range(1, 6)]
        searching = add("Movie.2021.1080p.mkv", "searching", title="Movie", seq=6)
        done = add("Movie.Done.2021.mkv", "downloaded", title="Movie", seq=7)
        failed = add("Movie.Failed.mkv", "failed", title="Movie", error="未找到", seq=8)

        code, data = self.call("GET", "/api/tasks?status=all&page=1&page_size=2")
        self.assertEqual(code, 200)
        self.assertEqual(data["total"], 8)
        self.assertEqual(len(data["items"]), 2)
        self.assertEqual(data["filter_counts"], {"total": 8, "active": 6})

        code, data = self.call("GET", "/api/tasks?status=pending&page=2&page_size=2")
        self.assertEqual(code, 200)
        self.assertEqual(data["total"], 6)
        self.assertEqual(data["filter_counts"], {"total": 6, "active": 6})

        code, data = self.call("GET", "/api/tasks?status=all&query=Movie")
        self.assertEqual(data["filter_counts"], {"total": 3, "active": 1})

        # 全选所有：取消 Show 的 5 个排队任务，排除第一个
        code, data = self.call("POST", "/api/tasks/cancel", {
            "all": True, "status": "all", "kind": "", "query": "Show", "exclude": [pending_ids[0]],
        })
        self.assertEqual(code, 200)
        self.assertEqual((data["cancelled"], data["skipped"], data["total"]), (4, 0, 4))
        self.assertEqual(set(data["ids"]), set(pending_ids[1:]))
        self.assertEqual(eng.db.get_media(pending_ids[0])["status"], "pending")
        # 其他筛选条件下的任务不受影响
        self.assertEqual(eng.db.get_media(searching)["status"], "searching")
        self.assertEqual(eng.db.get_media(done)["status"], "downloaded")

        # 待处理页签下全选所有：取消剩余排队中/搜索中的任务
        code, data = self.call("POST", "/api/tasks/cancel", {"all": True, "status": "pending", "kind": "", "query": ""})
        self.assertEqual(code, 200)
        self.assertEqual((data["cancelled"], data["skipped"], data["total"]), (2, 0, 2))
        self.assertEqual(set(data["ids"]), {pending_ids[0], searching})
        self.assertEqual(eng.db.get_media(done)["status"], "downloaded")
        self.assertEqual(eng.db.get_media(failed)["status"], "failed")

        # 再按筛选取消时没有可取消任务
        code, data = self.call("POST", "/api/tasks/cancel", {"all": True, "status": "all", "query": "Show"})
        self.assertEqual((code, data["cancelled"], data["total"]), (200, 0, 0))

        # 参数校验：exclude 必须是数组；非法排除项被忽略
        code, data = self.call("POST", "/api/tasks/cancel", {"all": True, "exclude": "1,2"})
        self.assertEqual(code, 400)
        code, data = self.call("POST", "/api/tasks/cancel", {
            "all": True, "status": "all", "kind": "video", "query": "",
            "exclude": ["bad", 0, -1, pending_ids[0]],
        })
        self.assertEqual(code, 200)
        self.assertEqual(data["cancelled"], 0)

    def test_tasks_batch_delete_api(self):
        """批量删除接口：按 ID 与按筛选条件删除记录，非法参数返回 400。"""
        self.start_server()
        eng = self.engines[-1]

        def add(name, status, kind="video", title="", error="", seq=1):
            path = os.path.join(self.lib, "del", name).replace("\\", "/")
            return eng.db.insert_media({
                "path": path, "directory": os.path.dirname(path).replace("\\", "/"),
                "filename": name, "kind": kind, "title": title or name.split(".")[0],
                "status": status, "error": error, "discovered_at": float(seq), "updated_at": float(seq),
            })

        c1 = add("One.2020.1080p.mkv", "cancelled", seq=1)
        c2 = add("Two.2021.1080p.mkv", "cancelled", seq=2)
        p3 = add("Three.2022.1080p.mkv", "pending", seq=3)
        s4 = add("Four.2023.1080p.mkv", "searching", seq=4)
        done = add("Five.2024.1080p.mkv", "downloaded", seq=5)

        # 按 ID 删除：已取消的删除，排队中/搜索中与不存在的跳过
        code, data = self.call("POST", "/api/tasks/delete", {"ids": [c1, p3, s4, 999999]})
        self.assertEqual(code, 200)
        self.assertEqual((data["deleted"], data["skipped"], data["total"]), (1, 3, 4))
        self.assertEqual(data["ids"], [c1])
        self.assertIsNone(eng.db.get_media(c1))
        self.assertIsNotNone(eng.db.get_media(p3))

        # 按筛选条件删除：已取消页签下删除剩余记录
        code, data = self.call("POST", "/api/tasks/delete", {"all": True, "status": "cancelled"})
        self.assertEqual(code, 200)
        self.assertEqual((data["deleted"], data["skipped"], data["total"]), (1, 0, 1))
        self.assertEqual(data["ids"], [c2])
        self.assertIsNone(eng.db.get_media(c2))
        self.assertIsNotNone(eng.db.get_media(done))

        # 任务列表与统计计数同步更新
        code, data = self.call("GET", "/api/tasks?status=cancelled")
        self.assertEqual((code, data["total"]), (200, 0))
        code, data = self.call("GET", "/api/stats")
        self.assertEqual(data["stats"]["counts"]["all"], 3)
        self.assertEqual(data["stats"]["counts"]["cancelled"], 0)
        code, data = self.call("GET", "/api/logs?limit=30")
        self.assertTrue(any("删除任务记录" in item["message"] for item in data["items"]))

        # 参数校验
        code, data = self.call("POST", "/api/tasks/delete", {"ids": []})
        self.assertEqual(code, 400)
        code, data = self.call("POST", "/api/tasks/delete", {"ids": "1,2"})
        self.assertEqual(code, 400)
        code, data = self.call("POST", "/api/tasks/delete", {"all": True, "exclude": "1,2"})
        self.assertEqual(code, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
