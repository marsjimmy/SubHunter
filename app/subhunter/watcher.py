"""文件系统实时监控：Linux inotify（ctypes）+ 防抖稳定检测 + 轮询兜底。"""
from __future__ import annotations

import ctypes
import os
import select
import struct
import threading
import time
from typing import Any

from . import gateway
from .parser import is_junk_dir, media_kind

IN_CLOSE_WRITE = 0x00000008
IN_MOVED_FROM = 0x00000040
IN_MOVED_TO = 0x00000080
IN_CREATE = 0x00000100
IN_DELETE = 0x00000200
IN_DELETE_SELF = 0x00000400
IN_MOVE_SELF = 0x00000800
IN_Q_OVERFLOW = 0x00004000
IN_ISDIR = 0x40000000
WATCH_MASK = (
    IN_CLOSE_WRITE | IN_MOVED_FROM | IN_MOVED_TO | IN_CREATE | IN_DELETE | IN_DELETE_SELF | IN_MOVE_SELF
)


def _load_libc() -> Any:
    for name in ("libc.so.6", None):
        try:
            lib = ctypes.CDLL(name, use_errno=True)
            lib.inotify_init1.argtypes = [ctypes.c_int]
            lib.inotify_init1.restype = ctypes.c_int
            lib.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
            lib.inotify_add_watch.restype = ctypes.c_int
            return lib
        except Exception:
            continue
    return None


class FsWatcher:
    def __init__(self, engine: Any):
        self.engine = engine
        self._stop = threading.Event()
        self._reload = threading.Event()
        self._reload_lock = threading.Lock()
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._fd = -1
        self._libc = _load_libc() if os.name == "posix" else None
        self._wd_to_path: dict[int, str] = {}
        self._path_to_wd: dict[str, int] = {}
        self._pending: dict[str, list[float]] = {}
        self._pending_lock = threading.Lock()
        self._available = False
        self._watched_dirs = 0
        self._events_total = 0
        self._last_safety_scan = time.time()
        self._warned_limit = False

    # ------------------------------------------------------------------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="subhunter-watcher", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._reload.set()
        self._ready.set()
        self._close_fd()
        t = self._thread
        if t and t.is_alive():
            t.join(timeout=2.0)

    def reload(self) -> None:
        # 先接管新目录，再由设置接口发起扫描，避免漏掉扫描结束后立即写入的文件。
        with self._reload_lock:
            if self._stop.is_set() or not self._thread or not self._thread.is_alive():
                return
            self._ready.clear()
            self._reload.set()
        if not self._ready.wait(timeout=2.0):
            # 大目录初始化较慢时，先返回设置结果，监听就绪后补扫。
            self._last_safety_scan = 0.0

    def _mark_ready(self) -> None:
        with self._reload_lock:
            if not self._reload.is_set():
                self._ready.set()

    def status(self) -> dict[str, Any]:
        with self._pending_lock:
            pending = len(self._pending)
        return {
            "available": self._available,
            "watched_dirs": self._watched_dirs,
            "events": self._events_total,
            "pending": pending,
            "thread_alive": bool(self._thread and self._thread.is_alive()),
        }

    # ------------------------------------------------------------------
    def _close_fd(self) -> None:
        fd = self._fd
        self._fd = -1
        self._wd_to_path.clear()
        self._path_to_wd.clear()
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    def _add_watch(self, directory: str) -> bool:
        if self._fd < 0 or self._libc is None:
            return False
        try:
            wd = self._libc.inotify_add_watch(
                self._fd, directory.encode("utf-8", "surrogateescape"), WATCH_MASK,
            )
        except Exception:
            return False
        if wd < 0:
            err = ctypes.get_errno()
            if err == 28 and not self._warned_limit:  # ENOSPC：inotify watch 数量达到上限
                self._warned_limit = True
                self.engine._log("warn", "watch", "监控目录数已达系统上限，其余目录将定时扫描")
            return False
        old = self._wd_to_path.get(wd)
        if old and old != directory:
            self._path_to_wd.pop(old, None)
        self._wd_to_path[wd] = directory
        self._path_to_wd[directory] = wd
        return True

    def _add_tree(self, root: str) -> None:
        if not gateway.can_access(root):
            return
        visited: set[tuple[int, int]] = set()
        for dirpath, dirnames, _files in os.walk(root, topdown=True, followlinks=False):
            try:
                st = os.stat(dirpath)
                key = (st.st_dev, st.st_ino)
            except OSError:
                dirnames[:] = []
                continue
            if key in visited:
                dirnames[:] = []
                continue
            visited.add(key)
            dirnames[:] = [d for d in dirnames if not is_junk_dir(d)]
            self._add_watch(dirpath)

    def _setup(self, dirs: list[str]) -> None:
        self._close_fd()
        self._available = False
        if self._libc is None or not hasattr(os, "O_NONBLOCK"):
            return
        try:
            fd = self._libc.inotify_init1(os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
        except Exception:
            fd = -1
        if fd < 0:
            return
        self._fd = fd
        for d in dirs:
            if os.path.isdir(d):
                self._add_tree(d)
        self._available = bool(self._path_to_wd)
        self._watched_dirs = len(self._path_to_wd)

    # ------------------------------------------------------------------
    def _note_pending(self, path: str) -> None:
        try:
            st = os.stat(path)
        except OSError:
            return
        with self._pending_lock:
            self._pending[path] = [time.time(), float(st.st_size), float(st.st_mtime)]
            if len(self._pending) > 20000:
                # 极端情况下防止内存膨胀：丢弃最早的一批，由兜底扫描处理
                for k in sorted(self._pending, key=lambda k: self._pending[k][0])[:5000]:
                    self._pending.pop(k, None)

    def _process_pending(self, stabilize: float) -> None:
        if not self._pending:
            return
        now = time.time()
        due: list[str] = []
        with self._pending_lock:
            items = list(self._pending.items())
        for path, (first, size, mtime) in items:
            if now - first < stabilize:
                continue
            try:
                st = os.stat(path)
            except OSError:
                with self._pending_lock:
                    self._pending.pop(path, None)
                self.engine.handle_fs_removed(path)
                continue
            if float(st.st_size) != size or float(st.st_mtime) != mtime:
                with self._pending_lock:
                    self._pending[path] = [now, float(st.st_size), float(st.st_mtime)]
            else:
                with self._pending_lock:
                    self._pending.pop(path, None)
                due.append(path)
        for path in due:
            try:
                self.engine.handle_fs_change(path)
            except Exception:
                pass

    def _read_events(self) -> None:
        if self._fd < 0:
            return
        overflow = False
        while True:
            try:
                buf = os.read(self._fd, 65536)
            except (BlockingIOError, InterruptedError):
                break
            except OSError:
                break
            if not buf:
                break
            offset = 0
            total = len(buf)
            while offset + 16 <= total:
                wd, mask, _cookie, length = struct.unpack_from("iIII", buf, offset)
                offset += 16
                raw_name = buf[offset:offset + length]
                offset += length
                if mask & IN_Q_OVERFLOW:
                    overflow = True
                    continue
                name = raw_name.split(b"\x00", 1)[0].decode("utf-8", "surrogateescape")
                base = self._wd_to_path.get(wd, "")
                if not base:
                    continue
                if mask & IN_ISDIR:
                    if not name or is_junk_dir(name):
                        continue
                    full_dir = os.path.join(base, name)
                    if mask & (IN_CREATE | IN_MOVED_TO):
                        self._add_tree(full_dir)
                        self._watched_dirs = len(self._path_to_wd)
                        self._events_total += 1
                        try:
                            self.engine.scan_directory(full_dir)
                        except Exception:
                            pass
                    continue
                if not name or name.startswith("."):
                    continue
                full = os.path.join(base, name)
                if mask & (IN_CLOSE_WRITE | IN_MOVED_TO | IN_CREATE):
                    if media_kind(name):
                        self._events_total += 1
                        self._note_pending(full)
                elif mask & (IN_DELETE | IN_MOVED_FROM):
                    self.engine.handle_fs_removed(full)
        if overflow:
            try:
                self.engine.trigger_scan(False, source="watch-overflow")
            except Exception:
                pass

    # ------------------------------------------------------------------
    def _run(self) -> None:
        while not self._stop.is_set():
            # 读取配置前清除通知，读取过程中收到的新配置要留到下一轮。
            self._reload.clear()
            try:
                cfg = self.engine.settings_snapshot()
            except Exception:
                cfg = {}
            dirs = [d for d in (cfg.get("media_dirs") or []) if isinstance(d, str) and gateway.can_access(d) and os.path.isdir(d)]
            if not cfg.get("watch_enabled", True) or not dirs:
                self._close_fd()
                self._available = False
                self._watched_dirs = 0
                self._mark_ready()
                self._reload.wait(1.0)
                continue
            self._setup(dirs)
            self._mark_ready()
            if not self._available:
                try:
                    self.engine._log("warn", "watch", "实时监控不可用，已改用轮询")
                except Exception:
                    pass
            last_cfg_check = time.time()
            current_cfg = cfg
            current_dirs = tuple(dirs)
            while not self._stop.is_set() and not self._reload.is_set():
                try:
                    if self._fd >= 0:
                        try:
                            ready, _, _ = select.select([self._fd], [], [], 0.5)
                        except (OSError, ValueError):
                            self._fd = -1
                            ready = []
                        if ready:
                            self._read_events()
                    else:
                        self._reload.wait(0.5)
                    if self._reload.is_set():
                        break
                    self._process_pending(float(current_cfg.get("stabilize_seconds", 5)))
                    now = time.time()
                    if now - last_cfg_check >= 2.0:
                        last_cfg_check = now
                        current_cfg = self.engine.settings_snapshot()
                        new_dirs = tuple(
                            d for d in (current_cfg.get("media_dirs") or []) if isinstance(d, str) and gateway.can_access(d) and os.path.isdir(d)
                        )
                        if new_dirs != current_dirs or not current_cfg.get("watch_enabled", True):
                            break
                    interval = max(5, int(current_cfg.get("poll_interval_seconds", 30)))
                    safety = max(interval * 4, 600) if self._available else interval
                    if now - self._last_safety_scan >= safety:
                        try:
                            result = self.engine.trigger_scan(False, source="watch-fallback")
                            if result.get("started"):
                                self._last_safety_scan = now
                        except Exception:
                            pass
                except Exception:
                    time.sleep(0.5)
            # 内层退出：回到外层重新加载配置/监听
        self._close_fd()
