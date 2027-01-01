"""更新检查与下载附件选择。网络模拟在 GitHub 边界，不访问外部服务。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app"))
from subhunter import __version__, updates
from subhunter.config import load_settings, save_settings
from subhunter.db import Database
from subhunter.server import create_server


def release(version="1.2.10"):
    tag = "v" + version
    files = [f"SubHunter-{version}-fnos-{arch}.fpk" for arch in ("arm64", "x86_64")]
    return {
        "tag_name": tag, "draft": False, "prerelease": False,
        "published_at": "2026-12-31T12:00:00Z",
        "body": "# 字幕猎手\r\n## 更新内容\r\n- 更新说明\r\n## 校验\r\n哈希表",
        "assets": [{"name": name, "size": 12345, "state": "uploaded",
                    "browser_download_url": f"{updates.RELEASES}/download/{tag}/{name}"} for name in files],
    }


def wait_for(predicate, timeout=4):
    end = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= end:
            raise AssertionError("等待后台检查超时")
        time.sleep(0.01)


class ReleaseTests(unittest.TestCase):
    def test_comparison_uses_numeric_components(self):
        with mock.patch.object(updates, "__version__", "1.2.2"):
            for version, expected in [("1.2.10", True), ("1.2.2", False), ("1.1.99", False), ("2.0.0", True)]:
                with self.subTest(version=version):
                    result = updates.parse_release(release(version), "x86_64")
                    self.assertEqual(result["available"], expected)
                    self.assertEqual(bool(result["package"]), expected)
                    self.assertEqual(result["notes"], "- 更新说明")

    def test_reject_drafts_preview_and_malformed_data(self):
        for change in ({"draft": True}, {"prerelease": True}, {"tag_name": "v2.0.0-rc.1"},
                       {"tag_name": "v2.0.0/other"}, {"tag_name": None}, {"assets": {}}, {"draft": "false"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                updates.parse_release({**release(), **change}, "x86_64")

    def test_nas_arch_selects_exact_filename(self):
        for machine, label in (("amd64", "x86_64"), ("x86_64", "x86_64"),
                               ("arm64", "arm64"), ("AARCH64", "arm64"), ("armv7l", ""), ("unknown", "")):
            with self.subTest(machine=machine), mock.patch.object(updates.platform, "machine", return_value=machine):
                self.assertEqual(updates.host_arch(), label)
                result = updates.parse_release(release("90.1.1"), updates.host_arch())
                if label:
                    name = f"SubHunter-90.1.1-fnos-{label}.fpk"
                    self.assertEqual(result["package"]["name"], name)
                    self.assertEqual(result["package"]["url"], updates.RELEASES + "/download/v90.1.1/" + name)
                else:
                    self.assertIsNone(result["package"])

    def test_wrong_arch_unfinished_or_untrusted_url_never_becomes_a_download(self):
        for change in ({"name": "SubHunter-90.1.1-fnos-x86_64.fpk.bak"}, {"size": 0}, {"state": "new"},
                       {"browser_download_url": "https://example.com/download.fpk"},
                       {"browser_download_url": "https://github.com/marsjimmy/Other/releases/download/v90.1.1/file.fpk"}):
            data = release("90.1.1")
            data["assets"][1].update(change)
            with self.subTest(change=change):
                result = updates.parse_release(data, "x86_64")
                self.assertIsNone(result["package"])
                self.assertEqual(result["release_url"], updates.RELEASES + "/tag/v90.1.1")

    def test_metadata_request_is_bounded(self):
        with mock.patch.object(urllib.request, "build_opener") as builder:
            opener = builder.return_value
            response = opener.open.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = json.dumps(release()).encode()
            self.assertEqual(updates.fetch_release(), release())
            req = opener.open.call_args.args[0]
            self.assertEqual(req.full_url, updates.LATEST_API)
            self.assertEqual(req.get_method(), "GET")
            self.assertIsNone(req.data)
            self.assertNotIn("Authorization", req.headers)
            self.assertNotIn("Cookie", req.headers)
            response.read.assert_called_once_with(updates.MAX_RESPONSE + 1)
            response.read.return_value = b" " * (updates.MAX_RESPONSE + 1)
            with self.assertRaises(ValueError):
                updates.fetch_release()


class CheckerTests(unittest.TestCase):
    def test_one_inflight_check_and_nonblocking_snapshot(self):
        entered, finish = threading.Event(), threading.Event()

        def fetch():
            entered.set()
            finish.wait(5)
            return release("90.0.1")

        checker = updates.UpdateChecker()
        with mock.patch.object(updates, "fetch_release", side_effect=fetch) as request:
            checker.start_if_due()
            try:
                self.assertTrue(entered.wait(2))
                for _ in range(10):
                    checker.start_if_due(manual=True)
                    self.assertTrue(checker.status()["checking"])
                self.assertEqual(request.call_count, 1)
            finally:
                finish.set()
            wait_for(lambda: not checker.status()["checking"])
            self.assertTrue(checker.status()["available"])
            self.assertNotIn("notes", checker.status())
            self.assertIn("notes", checker.status(details=True))

    def test_period_retry_and_cached_result_after_error(self):
        checker = updates.UpdateChecker()
        initial = release("90.0.1")
        with mock.patch.object(updates, "fetch_release", side_effect=[initial, OSError("private details"),
                                                                     release(__version__), initial]) as request:
            checker._check()
            checker.start_if_due()
            self.assertEqual(request.call_count, 1)
            self.assertAlmostEqual(checker._next_auto - time.monotonic(), 21600, delta=2)
            checker.start_if_due(manual=True)
            wait_for(lambda: not checker.status()["checking"])
            self.assertIn("GitHub", checker.status()["error"])
            self.assertNotIn("private", checker.status()["error"])
            self.assertTrue(checker.status()["available"])
            self.assertAlmostEqual(checker._next_auto - time.monotonic(), 3600, delta=2)
            checker.start_if_due(manual=True)
            checker.start_if_due()
            self.assertEqual(request.call_count, 2)
            checker._next_auto = 0
            checker.start_if_due()
            wait_for(lambda: not checker.status()["checking"])
            self.assertFalse(checker.status()["available"])
            self.assertFalse(checker.status()["error"])
            self.assertEqual(request.call_count, 3)

    def test_service_with_no_media_directory_and_disabled_scan(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
                updates, "fetch_release", return_value=release("90.0.1")) as request:
            db = Database(os.path.join(tmp, "subhunter.db"))
            save_settings(db, {"watch_enabled": False, "scan_enabled": False})
            self.assertTrue(load_settings(db)["auto_check_updates"])
            httpd, engine = create_server("127.0.0.1", 0, tmp)
            worker = threading.Thread(target=httpd.serve_forever, args=(0.05,), daemon=True)
            worker.start()

            def api(path, data=None):
                url = f"http://127.0.0.1:{httpd.server_port}/api/{path}"
                body = None if data is None else json.dumps(data).encode()
                with urllib.request.urlopen(url, data=body, timeout=3) as response:
                    return json.load(response)

            try:
                wait_for(lambda: engine.updates.status()["available"], timeout=6)
                self.assertTrue(api("stats")["stats"]["update"]["enabled"])
                self.assertEqual(api("updates")["update"]["latest_version"], "90.0.1")
                self.assertEqual(request.call_count, 1)
                api("settings", {"auto_check_updates": False})
                self.assertFalse(load_settings(db)["auto_check_updates"])
                self.assertFalse(api("stats")["stats"]["update"]["enabled"])
                request.return_value = release(__version__)
                api("updates/check", {})
                wait_for(lambda: not engine.updates.status()["checking"])
                self.assertFalse(api("updates")["update"]["available"])
                self.assertEqual(request.call_count, 2)
                # 强制调度时间到期，关闭开关后仍不应主动联网。
                engine.updates._next_auto = 0
                time.sleep(2.2)
                self.assertEqual(request.call_count, 2)
            finally:
                httpd.shutdown()
                httpd.server_close()
                engine.stop()
                worker.join(2)


if __name__ == "__main__":
    unittest.main()
