"""飞牛影视会话、配置、合并刷新。所有 HTTP 响应在本地模拟。"""
import io
import json
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, patch

import test_subhunter as helpers
from subhunter.config import DEFAULT_SETTINGS, MASK, fnos_url, load_settings, merge_settings, public_settings
from subhunter.fnos_media import FnMediaClient, FnMediaError, FnMediaLinker, RESPONSE_LIMIT, library_dirs


def response(data):
    return io.BytesIO(json.dumps(data).encode())


def settings():
    return {**DEFAULT_SETTINGS, "fnos_enabled": True, "fnos_username": "admin", "fnos_password": "saved-password",
            "fnos_refresh_debounce_seconds": 60}


class FnMediaConfigTests(unittest.TestCase):
    def test_endpoint_normalization_and_validation(self):
        self.assertEqual(fnos_url("NAS:8005/"), "http://nas:8005")
        self.assertEqual(fnos_url("https://[::1]:8005/media/"), "https://[::1]:8005/media")
        for url in ("file:///tmp", "nas:123456", "na s", "http://a:b@nas", "nas?a", "nas#hash", "http://"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                fnos_url(url)

    def test_endpoint_change_requires_new_secret_or_clear(self):
        cfg = {**settings(), "fnos_secret": "custom", "fnos_api_key": "custom"}
        for value in (None, "", MASK):
            with self.assertRaises(ValueError):
                merge_settings(cfg, {"fnos_base_url": "other", "fnos_password": value})
        new = merge_settings(cfg, {"fnos_base_url": "other", "fnos_password": "fresh"})
        self.assertEqual(new["fnos_password"], "fresh")
        self.assertEqual(new["fnos_secret"], DEFAULT_SETTINGS["fnos_secret"])
        self.assertEqual(new["fnos_api_key"], DEFAULT_SETTINGS["fnos_api_key"])
        empty = merge_settings(cfg, {"fnos_base_url": "other", "_clear": ["fnos_password"]})
        self.assertFalse(empty["fnos_enabled"])
        self.assertEqual(empty["fnos_password"], "")
        self.assertEqual(public_settings()["fnos_secret"], "")

    def test_signing_settings_are_local_paired_and_clearable(self):
        self.assertEqual((DEFAULT_SETTINGS["fnos_secret"], DEFAULT_SETTINGS["fnos_api_key"]), ("", ""))
        with self.assertRaises(ValueError):
            merge_settings(settings(), {"fnos_secret": "one"})
        cfg = merge_settings(settings(), {"fnos_secret": "local", "fnos_api_key": "local-api"})
        cfg = merge_settings(cfg, {"fnos_secret": "", "fnos_api_key": MASK})
        self.assertEqual((cfg["fnos_secret"], cfg["fnos_api_key"]), ("local", "local-api"))
        cfg = merge_settings(cfg, {"_clear": ["fnos_secret", "fnos_api_key"]})
        self.assertEqual((cfg["fnos_secret"], cfg["fnos_api_key"]), ("", ""))

    def test_settings_api_test_and_save_follow_same_rules(self):
        api = helpers.ServerApiTests()
        api.setUp()
        self.addCleanup(api.tearDown)
        self.addCleanup(api.doCleanups)
        api.start_server()
        eng = api.engines[0]
        with patch.object(eng.watcher, "reload") as reload_watch:
            code, data = api.call("PUT", "/api/settings", {"fnos_password": "saved-password", "fnos_username": "u",
                                                          "fnos_secret": "custom-sign", "fnos_api_key": "custom-api", "smart_search": False})
            self.assertEqual(code, 200)
            self.assertFalse(data["settings"]["smart_search"])
            reload_watch.assert_not_called()
        code, data = api.call("GET", "/api/settings")
        self.assertEqual(code, 200)
        self.assertEqual(data["settings"]["fnos_secret"], MASK)
        for secret in ("saved-password", "custom-sign", "custom-api"):
            self.assertNotIn(secret, json.dumps(data))
        with patch.object(eng.fnos_link, "test_connection", return_value={"ok": True}) as test:
            for method, path in [("POST", "/api/fnos/test"), ("PUT", "/api/settings")]:
                code, data = api.call(method, path, {"fnos_base_url": "other", "fnos_password": ""})
                self.assertEqual(code, 400)
            test.assert_not_called()
            code, data = api.call("POST", "/api/fnos/test", {"fnos_password": "", "fnos_username": "draft"})
            self.assertEqual(code, 200)
            self.assertEqual(test.call_args.args[0]["fnos_password"], "saved-password")
            self.assertEqual(load_settings(eng.db)["fnos_username"], "u")


class FnMediaClientTests(unittest.TestCase):
    def setUp(self):
        self.client = FnMediaClient(settings())
        self.client.token = "old"

    def test_authx_only_when_configured(self):
        for cfg in (settings(), {**settings(), "fnos_secret": "local", "fnos_api_key": "local-api"}):
            client = FnMediaClient(cfg)
            with patch.object(client._opener, "open", return_value=response({"code": 0, "data": "token"})) as send:
                client.login()
                self.assertEqual(bool(send.call_args.args[0].get_header("Authx")), bool(cfg["fnos_secret"]))

    def test_http_401_refresh_once(self):
        error = urllib.error.HTTPError("http://nas", 401, "", {}, io.BytesIO(b"secret"))
        replies = [error, response({"code": "0", "data": {"token": "renewed"}}),
                   response({"code": 0, "data": {"items": []}})]
        with patch.object(self.client._opener, "open", side_effect=replies) as send:
            self.assertEqual(self.client.list_libraries(), [])
            self.assertEqual([c.args[0].get_header("Authorization") for c in send.call_args_list],
                             ["old", None, "renewed"])

    def test_malformed_or_overlong_responses_fail(self):
        for reply in (response({"code": False, "data": []}), response({"code": 0, "data": {"bad": []}}),
                      response({}), response({"code": 0, "data": [12]}),
                      io.BytesIO(b"x" * (RESPONSE_LIMIT + 1)), io.BytesIO(b"<html>secret</html>")):
            with patch.object(self.client._opener, "open", return_value=reply), self.assertRaises(FnMediaError):
                self.client.list_libraries()

    def test_expiry_never_loops_or_echoes_sensitive_body(self):
        replies = [response({"code": "-2"}), response({"code": 0, "data": "new"}),
                   response({"code": "-2", "msg": "saved-password"})]
        with patch.object(self.client._opener, "open", side_effect=replies) as send, self.assertRaises(FnMediaError) as err:
            self.client.list_libraries()
        self.assertEqual(send.call_count, 3)
        self.assertNotIn("saved-password", str(err.exception))
        self.assertEqual(self.client.token, "")

    def test_only_exact_busy_code_counts(self):
        with patch.object(self.client._opener, "open", return_value=response({"code": "-14"})):
            self.assertTrue(self.client.scan_library("g", ["/tv"])["already_running"])
        with patch.object(self.client._opener, "open", return_value=response({"code": -140})), self.assertRaises(FnMediaError):
            self.client.scan_library("g", ["/tv"])

    def test_no_implicit_whole_scan(self):
        self.assertEqual(library_dirs({"dirs": ["../movie", "/video/../", "tv", "/tv/", {"dir": "/tv"}]}), ["/tv"])
        for guid, dirs in [("g", []), ("", ["/tv"]), ("..", ["/tv"]), ("g", ["../bad"])]:
            with self.assertRaises(FnMediaError):
                self.client.scan_library(guid, dirs)


class FnMediaBatchTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = str(Path(root.name) / "episode.srt")
        self.cfg = settings()
        self.client = Mock()
        self.client.list_libraries.return_value = [{"guid": "tv", "name": "剧集", "dir_list": [root.name]}]
        self.client.scan_library.return_value = {"already_running": False}
        self.factory = Mock(return_value=self.client)
        self.link = FnMediaLinker(lambda: self.cfg, client_factory=self.factory)
        self.addCleanup(self.link.stop)

    def test_one_timer_per_window_reuse_client_refresh_library_map(self):
        self.link.notify(self.path)
        timer = self.link._timer
        for _ in range(60):
            self.link.notify(self.path)
        self.assertIs(self.link._timer, timer)
        self.link.flush_now()
        self.client.scan_library.assert_called_once_with("tv", [str(Path(self.path).parent)])
        self.client.list_libraries.return_value = []
        self.link.notify(self.path)
        self.link.flush_now()
        self.factory.assert_called_once()
        self.assertEqual(self.client.list_libraries.call_count, 2)
        self.assertEqual(self.client.scan_library.call_count, 1)

    def test_change_or_disable_discards_pending(self):
        self.link.notify(self.path)
        self.cfg["fnos_base_url"] = "http://other:8005"
        self.link.reload()
        self.link.flush_now()
        self.link.notify(self.path)
        self.cfg["fnos_enabled"] = False
        self.link.flush_now()
        self.factory.assert_not_called()

    def test_no_full_scan_on_permissions_network_or_unknown_errors(self):
        for code in (-3, -140, 403, None):
            self.client.scan_library.reset_mock()
            self.client.scan_library.side_effect = FnMediaError("无权限", code)
            self.link.notify(self.path)
            self.link.flush_now()
            self.assertEqual(self.client.scan_library.call_count, 1)
            self.assertIsNotNone(self.client.scan_library.call_args.args[1])

    def test_stop_while_listing_does_not_scan(self):
        started, release = threading.Event(), threading.Event()
        def listing():
            started.set()
            release.wait(5)
            return [{"guid": "tv", "dir_list": [str(Path(self.path).parent)]}]
        self.client.list_libraries.side_effect = listing
        self.link.notify(self.path)
        thread = threading.Thread(target=self.link.flush_now)
        thread.start()
        try:
            self.assertTrue(started.wait(5))
            self.link.stop()
        finally:
            release.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.client.scan_library.assert_not_called()
