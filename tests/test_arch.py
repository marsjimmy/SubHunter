"""ARM64 适配测试：解压工具必须与当前主机 CPU 架构匹配。"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

APP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from subhunter import subtitles as subtitles_mod  # noqa: E402


class ArchitectureCompatibilityTests(unittest.TestCase):
    @staticmethod
    def _fake_elf(machine: int) -> bytes:
        head = bytearray(64)
        head[:4] = b"\x7fELF"
        head[4] = 2          # 64-bit
        head[5] = 1          # little-endian
        head[6] = 1
        head[18:20] = machine.to_bytes(2, "little")
        return bytes(head)

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="subhunter_arch_")
        self.x86 = os.path.join(self.tmp, "7zz-x86")
        self.arm = os.path.join(self.tmp, "7zz-arm")
        with open(self.x86, "wb") as fh:
            fh.write(self._fake_elf(62))
        with open(self.arm, "wb") as fh:
            fh.write(self._fake_elf(183))
        os.chmod(self.x86, 0o755)
        os.chmod(self.arm, 0o755)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_elf_machine_detection(self):
        self.assertEqual(subtitles_mod._elf_machine(self.x86), 62)
        self.assertEqual(subtitles_mod._elf_machine(self.arm), 183)
        script = os.path.join(self.tmp, "wrapper.sh")
        with open(script, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho 7zz\n")
        self.assertIsNone(subtitles_mod._elf_machine(script))

    def test_binary_host_architecture_filter(self):
        with mock.patch.object(subtitles_mod.platform, "machine", return_value="x86_64"):
            self.assertTrue(subtitles_mod._binary_runs_on_host(self.x86))
            self.assertFalse(subtitles_mod._binary_runs_on_host(self.arm))
        with mock.patch.object(subtitles_mod.platform, "machine", return_value="aarch64"):
            self.assertTrue(subtitles_mod._binary_runs_on_host(self.arm))
            self.assertFalse(subtitles_mod._binary_runs_on_host(self.x86))

    def test_find_extract_tool_skips_wrong_arch_bundled_and_env_tools(self):
        app_dir = os.path.join(self.tmp, "pkg")
        tools_dir = os.path.join(app_dir, "tools")
        os.makedirs(tools_dir)
        fake_module = os.path.join(app_dir, "subtitles.py")
        with open(fake_module, "w", encoding="utf-8") as fh:
            fh.write("")
        bundled = os.path.join(tools_dir, "7zz")
        shutil.copy2(self.x86, bundled)
        with mock.patch.object(subtitles_mod, "__file__", fake_module), \
             mock.patch.object(subtitles_mod.platform, "machine", return_value="aarch64"), \
             mock.patch.object(subtitles_mod.shutil, "which", return_value=None), \
             mock.patch.dict(os.environ, {"SUBHUNTER_7Z": self.x86}):
            # 宿主为 ARM64 时，x86_64 的内置 7zz 和环境变量指定工具都应被跳过
            self.assertIsNone(subtitles_mod._find_extract_tool())
            # 换成 aarch64 的 7zz 后可正常找到
            shutil.copy2(self.arm, bundled)
            self.assertEqual(subtitles_mod._find_extract_tool(), ("7zz", bundled))
        with mock.patch.object(subtitles_mod, "__file__", fake_module), \
             mock.patch.object(subtitles_mod.platform, "machine", return_value="x86_64"), \
             mock.patch.object(subtitles_mod.shutil, "which", return_value=None), \
             mock.patch.dict(os.environ, {"SUBHUNTER_7Z": self.arm}):
            # ARM 环境变量指定的二进制在 x86_64 上也要跳过
            self.assertIsNone(subtitles_mod._find_extract_tool())


if __name__ == "__main__":
    unittest.main(verbosity=2)
