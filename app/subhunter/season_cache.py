"""整季包仅复用解压后的原始文件。各任务独立选集、转码和保存。"""
from __future__ import annotations

import threading
from collections import OrderedDict
from concurrent.futures import Future
from dataclasses import dataclass
from time import monotonic
from typing import Callable

from .providers.base import Provider
from .subtitles import SubtitleFile


@dataclass
class SubtitleDownload:
    files: list[SubtitleFile]
    counted: bool = False  # 引擎在首次成功写入时计数，受写入锁保护


@dataclass
class _Entry:
    download: SubtitleDownload
    size: int
    expires: float


class SeasonPackCache:
    def __init__(self, *, ttl: float = 900, max_packs: int = 8, max_bytes: int = 64 * 1024 * 1024):
        self._ttl = ttl
        self._max_packs = max_packs
        self._max_bytes = max_bytes
        self._lock = threading.Lock()
        # 字幕库实例随配置重建。同一实例的 uid 标识下载资源，不按片名猜测。
        self._packs: OrderedDict[tuple[Provider, str], _Entry] = OrderedDict()
        self._pending: dict[tuple[Provider, str], Future[SubtitleDownload | None]] = {}

    def clear(self) -> None:
        with self._lock:
            self._packs.clear()
            # 原有等待者仍能拿到结果，但旧请求完成后不能重新填充缓存。
            self._pending.clear()

    def prune(self) -> None:
        with self._lock:
            now = monotonic()
            for key in [key for key, pack in self._packs.items() if pack.expires <= now]:
                del self._packs[key]

    def get(self, provider: Provider, uid: str, load: Callable[[], SubtitleDownload]) -> SubtitleDownload:
        """相同资源只发起一次请求。不同包可以并行下载，锁内不执行网络请求或解压。"""
        key = (provider, uid)
        while True:
            with self._lock:
                pack = self._packs.pop(key, None)
                if pack and pack.expires > monotonic():
                    self._packs[key] = pack
                    return pack.download
                pending = self._pending.get(key)
                if pending is None:
                    pending = self._pending[key] = Future()
                    break

            shared = pending.result()
            if shared is not None:
                return shared
            # 上一次只拿到单集直链或下载失败，剩余任务重新选出一个下载者。
            # 同一 ASSRT ID 可按集返回不同直链，某一集失败不能影响其他集。

        shared = None
        try:
            download = load()
            if len(download.files) > 1:
                shared = download
                size = sum(len(f.data) for f in download.files)
                with self._lock:
                    if self._pending.get(key) is pending and size <= self._max_bytes:
                        self._packs[key] = _Entry(download, size, monotonic() + self._ttl)
                        total = sum(p.size for p in self._packs.values())
                        while len(self._packs) > self._max_packs or total > self._max_bytes:
                            total -= self._packs.popitem(last=False)[1].size
            return download
        finally:
            with self._lock:
                if self._pending.get(key) is pending:
                    del self._pending[key]
            # 超大包仅传给已经在等的任务，异常和单文件都不缓存。
            pending.set_result(shared)
