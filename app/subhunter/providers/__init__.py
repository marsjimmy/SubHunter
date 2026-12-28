"""字幕库注册表：按配置创建 Provider 实例。"""
from __future__ import annotations

from typing import Any

from ..config import PROVIDER_IDS, load_provider_configs
from .assrt import AssrtProvider
from .base import DownloadResult, Provider, ProviderContext, ProviderError
from .opensubtitles import OpenSubtitlesProvider
from .subdl import SubDLProvider
from .subf2m import Subf2mProvider as SubF2MProvider
from .subhd import SubHDProvider
from .subtitlecat import SubtitleCatProvider
from .zimuku import ZimukuProvider

PROVIDER_CLASSES: dict[str, type[Provider]] = {
    "subf2m": SubF2MProvider,
    "subtitlecat": SubtitleCatProvider,
    "subhd": SubHDProvider,
    "opensubtitles": OpenSubtitlesProvider,
    "subdl": SubDLProvider,
    "assrt": AssrtProvider,
    "zimuku": ZimukuProvider,
}

PROVIDER_NAMES: dict[str, str] = {pid: cls.name for pid, cls in PROVIDER_CLASSES.items()}


def build_providers(
    configs: dict[str, dict[str, Any]], data_dir: str, timeout: float = 20.0,
) -> dict[str, Provider]:
    """根据配置字典创建所有 Provider 实例（含未启用的）。"""
    result: dict[str, Provider] = {}
    for pid in PROVIDER_IDS:
        cls = PROVIDER_CLASSES.get(pid)
        if not cls:
            continue
        cfg = configs.get(pid) or {}
        result[pid] = cls(cfg, data_dir=data_dir, timeout=timeout)
    return result


__all__ = [
    "PROVIDER_CLASSES", "PROVIDER_NAMES", "build_providers",
    "Provider", "ProviderError", "ProviderContext", "DownloadResult",
    "AssrtProvider", "OpenSubtitlesProvider", "SubDLProvider", "SubF2MProvider",
    "SubHDProvider", "SubtitleCatProvider", "ZimukuProvider",
]