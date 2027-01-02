"""SubHunter 核心引擎：扫描、实时监控队列、定时调度、字幕搜索/评分/下载落盘。"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import queue
import re
import stat
import tempfile
import threading
import time
import uuid
from functools import lru_cache
from typing import Any, Iterator
from urllib.parse import urlsplit

from . import __version__, gateway
from .config import (
    PROVIDER_SPEC_BY_ID,
    PROVIDER_SPECS,
    load_provider_configs,
    load_settings,
    VALID_LANGS,
)
from .db import Database
from .fnos_media import FnMediaLinker
from .matcher import Candidate, media_from_query, rank_candidates, strong_match
from .metadata import DEFAULT_TMDB_API_BASE, MetadataError, tmdb_lookup_aliases
from .parser import (
    MediaInfo,
    add_title_aliases,
    build_media_info,
    has_cjk,
    find_existing_subtitles,
    is_excluded_name,
    is_junk_dir,
    media_kind,
    nfo_index,
    NfoIndex,
    output_subtitle_path,
    read_strm_file,
    subtitle_format_of,
)
from .providers import build_providers
from .providers.base import Provider, ProviderContext, ProviderError, language_wanted
from .season_cache import SeasonPackCache, SubtitleDownload
from .subtitles import (
    SubtitleError,
    choose_best_file,
    detect_language_from_content,
    extract_subtitle_files,
    validate_and_normalize,
)
from .updates import UpdateChecker
from .util import lang_label, lang_short, normalize_lang

STATUS_LABELS = {
    "pending": "等待处理",
    "searching": "搜索中",
    "downloaded": "已下载",
    "skipped": "已跳过",
    "not_found": "未找到",
    "failed": "失败",
    "cancelled": "已取消",
    "ignored": "已忽略",
}

# 只有排队中或搜索中的任务可以取消；取消后立即停止搜索，且不会再写入字幕。
CANCELLABLE_STATUSES = ("pending", "searching")

_LANG_VARIANTS = {
    "zh-Hans": {"zh-Hans", "zh-Bi", "zh"},
    "zh-Hant": {"zh-Hant", "zh-Bi", "zh"},
    "zh-Bi": {"zh-Bi", "zh-Hans", "zh-Hant"},
    "en": {"en"},
    "ja": {"ja"},
    "ko": {"ko"},
    "other": {"other"},
}


def _strm_source(url: str) -> str:
    """界面只需显示来源站点，直链可能含有口令或签名。"""
    if not url:
        return ""
    try:
        parts = urlsplit(url)
        if not parts.hostname or not parts.scheme:
            return ""
        host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
        port = f":{parts.port}" if parts.port is not None else ""
        return f"{parts.scheme}://{host}{port}"
    except ValueError:
        return ""


def _hide_strm_link(row: dict[str, Any]) -> None:
    # 兼容旧版记录中同一地址的不同存放位置。
    row["strm_url"] = _strm_source(row.get("strm_url", ""))
    parsed = row.get("parsed")
    if isinstance(parsed, dict):
        if "strm_url" in parsed:
            parsed["strm_url"] = row["strm_url"]
        row["parsed_json"] = json.dumps(parsed, ensure_ascii=False)
    else:
        row["parsed_json"] = "{}"


def _atomic_write(path: str, data: bytes, *, replace: bool = False) -> None:
    directory = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(prefix=".subhunter-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.chmod(tmp, 0o644)
        except OSError:
            pass
        if replace:
            os.replace(tmp, path)
        else:
            # 同目录硬链接能原子地发布文件，重名时保留原件。
            try:
                os.link(tmp, path)
            except OSError as exc:
                if exc.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS):
                    raise
                # 部分网络盘不支持硬链接，先独占创建目标。
                with open(path, "xb"):
                    pass
                try:
                    os.replace(tmp, path)
                except OSError:
                    os.unlink(path)
                    raise
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def _safe_title_for_filename(text: str) -> str:
    t = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", text or "").strip(" .")
    t = re.sub(r"\s+", " ", t)
    return t[:120] or "subtitle"


def existing_language_coverage(existing_paths: list[str], media_path: str) -> tuple[set[str], bool]:
    """返回 (已存在字幕的语言集合, 是否存在不带语言后缀的同名字幕)。"""
    stem = os.path.splitext(os.path.basename(media_path))[0]
    langs: set[str] = set()
    plain = False
    for path in existing_paths:
        bstem = os.path.splitext(os.path.basename(path))[0]
        if bstem == stem:
            plain = True
            continue
        if bstem.startswith(stem + "."):
            suffix = bstem[len(stem) + 1:]
            if suffix.lower() in ("forced", "default", "sdh", "cc"):
                langs.add("other")
                continue
            langs.add(normalize_lang(suffix))
        else:
            langs.add("other")
    return langs, plain


def covered_languages(existing_langs: set[str], plain: bool, desired: list[str], prefer_bilingual: bool = True) -> set[str]:
    """根据已有字幕判断哪些期望语言已满足（已有不带后缀同名字幕视为全部满足）。"""
    result: set[str] = set()
    if plain:
        return set(desired)
    for lang in desired:
        if lang in existing_langs:
            result.add(lang)
            continue
        if lang == "zh-Bi" and {"zh-Hans", "zh-Hant"} <= existing_langs:
            result.add(lang)
            continue
        if lang in ("zh-Hans", "zh-Hant") and prefer_bilingual and "zh-Bi" in existing_langs:
            result.add(lang)
            continue
    return result



def refine_language(cand_lang: str, data: bytes) -> str:
    """结合字幕正文校正语言：候选标为简/繁但正文明显是另一种字形时以正文为准。"""
    detected = detect_language_from_content(data)
    if cand_lang in ("", "other"):
        return detected or "other"
    if cand_lang in ("zh-Hans", "zh-Hant") and detected in ("zh-Hans", "zh-Hant"):
        return detected
    return cand_lang


class Engine:
    def __init__(self, data_dir: str, db_path: str | None = None):
        self.data_dir = os.path.abspath(data_dir)
        os.makedirs(self.data_dir, exist_ok=True)
        os.makedirs(os.path.join(self.data_dir, "cookies"), exist_ok=True)
        self.db = Database(db_path or os.path.join(self.data_dir, "subhunter.db"))
        self.started_at = 0.0
        self.updates = UpdateChecker()
        self._stop = threading.Event()
        self._queue: "queue.Queue[int]" = queue.Queue()
        self._queued: set[int] = set()
        self._active: set[int] = set()
        self._queue_lock = threading.RLock()
        self._register_lock = threading.RLock()

        self._providers: dict[str, Provider] | None = None
        self._providers_key: Any = None
        self._providers_lock = threading.RLock()
        self._season_cache = SeasonPackCache()

        self._workers: list[threading.Thread] = []
        self._workers_lock = threading.RLock()
        self._worker_target = 0

        self._scan_lock = threading.Lock()
        self._scan_meta_lock = threading.RLock()
        self._scan_thread: threading.Thread | None = None
        self._scan_state: dict[str, Any] = {
            "running": False, "mode": "", "source": "", "started_at": 0.0, "finished_at": 0.0,
            "added": 0, "updated": 0, "requeued": 0, "removed": 0, "scanned": 0, "directories": [], "message": "",
        }
        self._scheduler_thread: threading.Thread | None = None
        self.watcher: Any = None  # FsWatcher，启动时创建
        self._manual_cache: dict[str, dict[str, Any]] = {}
        self._manual_lock = threading.RLock()
        self._log_counter = 0
        self._log_lock = threading.Lock()
        self._last_startup_scan_ts = 0.0
        self._alias_cache: dict[str, dict[str, Any]] = {}
        self._alias_lock = threading.RLock()
        self._tmdb_last_warn = 0.0
        self.fnos_link = FnMediaLinker(
            self.settings_snapshot,
            lambda level, message, detail="": self._log(level, "fnos", message, detail),
        )

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def start(self) -> None:
        if self.started_at:
            return
        self.started_at = time.time()
        # 上次异常退出时停留在“搜索中”的任务恢复为待处理
        try:
            self.db.execute(
                "UPDATE media SET status = 'pending', updated_at = ? WHERE status = 'searching'",
                (time.time(),),
            )
        except Exception:
            pass
        self._log("info", "system", f"字幕猎手 v{__version__} 服务已启动", self.data_dir)
        cfg = self.settings_snapshot()
        self._resize_workers(cfg["workers"])
        try:
            from .watcher import FsWatcher
            self.watcher = FsWatcher(self)
            self.watcher.start()
        except Exception as exc:  # 监控不可用时仍然可以靠定时扫描工作
            self._log("warn", "watch", f"实时监控初始化失败：{exc}")
            self.watcher = None
        self._scheduler_thread = threading.Thread(target=self._scheduler_loop, name="subhunter-scheduler", daemon=True)
        self._scheduler_thread.start()
        if cfg.get("scan_on_start") and cfg.get("media_dirs"):
            self._last_startup_scan_ts = time.time()
            self.trigger_scan(False, source="startup")
        elif cfg.get("media_dirs"):
            # 关闭启动扫描时也要恢复上次已入队的任务，不重新遍历媒体目录。
            for row in self.db.query("SELECT id, path FROM media WHERE status = 'pending' ORDER BY updated_at, id"):
                if gateway.path_in_roots(row["path"], cfg["media_dirs"]):
                    self._enqueue(row["id"])

    def stop(self) -> None:
        if self._stop.is_set():
            return
        self._stop.set()
        self._season_cache.clear()
        if self.watcher is not None:
            try:
                self.watcher.stop()
            except Exception:
                pass
        try:
            self.fnos_link.stop()
        except Exception:
            pass
        try:
            self._queue.put(-1)
            for _ in range(8):
                try:
                    self._queue.put_nowait(-1)
                except Exception:
                    break
        except Exception:
            pass
        self.db.add_event("info", "system", "字幕猎手服务已停止")
        self.started_at = 0.0

    # ------------------------------------------------------------------
    # 日志与设置
    # ------------------------------------------------------------------
    def _notify_fnos(self, subtitle_path: str, cfg: dict[str, Any]) -> None:
        """字幕写入成功后，通知飞牛影视刷新所在媒体库目录；失败不影响下载。"""
        if not cfg.get("fnos_enabled"):
            return
        try:
            self.fnos_link.notify(subtitle_path)
        except Exception:
            self._log("warn", "fnos", "无法提交影视刷新请求")

    def _log(self, level: str, category: str, message: str, detail: str = "") -> None:
        self.db.add_event(level, category, message, detail)
        with self._log_lock:
            self._log_counter += 1
            if self._log_counter % 200 == 0:
                try:
                    keep = int(self.settings_snapshot().get("log_retention", 3000))
                except Exception:
                    keep = 3000
                self.db.prune_events(keep)

    def settings_snapshot(self) -> dict[str, Any]:
        return load_settings(self.db)

    def apply_settings(self, previous: dict[str, Any] | None = None) -> dict[str, Any]:
        cfg = self.settings_snapshot()
        self.fnos_link.reload()
        self._resize_workers(cfg["workers"])
        reload_watch = previous is None or any(cfg[k] != previous.get(k) for k in ("watch_enabled", "media_dirs"))
        if self.watcher is not None and reload_watch:
            try:
                self.watcher.reload()
            except Exception:
                pass
        return cfg

    def _get_providers(self, cfg: dict[str, Any] | None = None) -> dict[str, Provider]:
        cfg = cfg or self.settings_snapshot()
        configs = load_provider_configs(self.db, include_secrets=True)
        key = (json.dumps(configs, sort_keys=True, ensure_ascii=False), float(cfg.get("request_timeout", 20)))
        with self._providers_lock:
            if self._providers is None or self._providers_key != key:
                self._season_cache.clear()
                self._providers = build_providers(configs, self.data_dir, timeout=float(cfg.get("request_timeout", 20)))
                self._providers_key = key
            return self._providers

    def invalidate_providers(self) -> None:
        with self._providers_lock:
            self._providers = None
            self._providers_key = None
            self._season_cache.clear()
        with self._manual_lock:
            self._manual_cache.clear()

    # ------------------------------------------------------------------
    # 扫描
    # ------------------------------------------------------------------
    def trigger_scan(self, full: bool = False, source: str = "manual") -> dict[str, Any]:
        if not self.settings_snapshot().get("media_dirs"):
            return {"started": False, "message": "请先在设置中添加媒体目录"}
        with self._scan_meta_lock:
            if self._scan_thread is not None and self._scan_thread.is_alive():
                return {"started": False, "message": "正在扫描，请稍后再试"}
            t = threading.Thread(target=self._scan_entry, args=(full, source), name="subhunter-scan", daemon=True)
            self._scan_thread = t
            t.start()
            return {"started": True, "message": "已开始全量扫描" if full else "已开始增量扫描"}

    def _scan_entry(self, full: bool, source: str) -> None:
        try:
            self.scan(full=full, source=source)
            if source == "schedule":
                self.db.set_setting("state.last_auto_scan_ts", time.time())
        except Exception as exc:
            self._log("error", "scan", f"扫描异常：{exc}")
            try:
                self._scan_state["running"] = False
                self._scan_state["errors"] = [str(exc)]
                self._scan_state["message"] = "扫描失败，请查看运行日志"
                self._scan_state["finished_at"] = time.time()
            except Exception:
                pass

    def scan(self, full: bool = False, source: str = "manual") -> dict[str, Any]:
        if not self._scan_lock.acquire(blocking=False):
            return {"started": False, "message": "正在扫描，请稍后再试"}
        try:
            cfg = self.settings_snapshot()
            dirs = [d for d in cfg.get("media_dirs", []) if isinstance(d, str) and d]
            self._scan_state = {
                "running": True, "mode": "full" if full else "incremental", "source": source,
                "started_at": time.time(), "finished_at": 0.0,
                "added": 0, "updated": 0, "requeued": 0, "removed": 0, "scanned": 0,
                "directories": dirs, "message": "正在扫描…",
            }
            if not dirs:
                self._scan_state["running"] = False
                self._scan_state["message"] = "尚未配置媒体目录"
                return {"started": True, "summary": dict(self._scan_state)}
            reason = {"manual": "手动", "schedule": "定时", "startup": "启动", "settings": "目录变更"}.get(source, source)
            self._log("info", "scan", f"开始{'全量' if full else '增量'}扫描（{reason}）", "\n".join(dirs))
            if full:
                self._season_cache.clear()
            summary = self._scan_dirs(dirs, cfg, full)
            finished = time.time()
            self._scan_state.update(summary)
            self._scan_state["running"] = False
            self._scan_state["finished_at"] = finished
            errs = summary.get("errors") or []
            changes = [
                f"{label} {summary[key]}" for key, label in (
                    ("added", "新增"), ("updated", "更新"), ("requeued", "重新排队"), ("removed", "移除记录")
                ) if summary.get(key)
            ]
            if errs:
                changes.append(f"{len(errs)} 项出错")
            message = f"已扫描 {summary['scanned']} 个文件"
            self._scan_state["message"] = "，".join([message, *changes])
            self._scan_state["errors"] = errs[:10]
            self._scan_state["excluded"] = summary.get("excluded", 0)
            self._scan_state["too_small"] = summary.get("too_small", 0)
            if errs:
                self._log("warn", "scan", f"扫描时有 {len(errs)} 项出错", "\n".join(errs[:8]))
            saved = dict(self._scan_state)
            saved["ts"] = finished
            self.db.set_setting("state.last_scan", saved)
            if summary["scanned"] or summary["added"]:
                self._log("info", "scan", self._scan_state["message"])
            return {"started": True, "summary": dict(self._scan_state)}
        finally:
            self._scan_state["running"] = False
            self._scan_lock.release()

    def _scan_dirs(self, dirs: list[str], cfg: dict[str, Any], full: bool) -> dict[str, Any]:
        summary = {"scanned": 0, "added": 0, "updated": 0, "requeued": 0, "removed": 0, "errors": []}
        index = lru_cache(maxsize=8)(nfo_index)
        for root in dirs:
            if not gateway.can_access(root) or not os.path.isdir(root):
                summary["errors"].append(f"目录不存在或不可访问：{root}")
                self._log("warn", "scan", f"媒体目录不存在或无权限：{root}")
                continue
            seen: set[str] = set()
            errors_before = len(summary["errors"])
            for path, kind in self._walk_media(root, summary["errors"]):
                if self._stop.is_set():
                    return summary
                seen.add(path)
                summary["scanned"] += 1
                try:
                    self._consider_file(path, kind, cfg, full, summary, index=index)
                except Exception as exc:
                    summary["errors"].append(f"{os.path.basename(path)}: {exc}")
                if summary["scanned"] % 25 == 0:
                    self._scan_state.update({k: summary[k] for k in ("scanned", "added", "updated", "requeued")})
            if len(summary["errors"]) > errors_before or not os.path.isdir(root):
                continue  # 遇到读盘错误时保留旧记录
            # 清理已不存在的记录（文件被移动或删除）
            try:
                for rec in self.db.iter_media_for_scan(root):
                    if rec["path"] not in seen and not os.path.lexists(rec["path"]):
                        self.db.delete_media(rec["id"])
                        summary["removed"] += 1
            except Exception as exc:
                summary["errors"].append(f"清理记录失败：{exc}")
        return summary

    def scan_directory(self, directory: str) -> None:
        """监控发现新增目录时在后台扫描该目录。"""
        def run() -> None:
            self._scan_lock.acquire()
            try:
                cfg = self.settings_snapshot()
                summary = {"scanned": 0, "added": 0, "updated": 0, "requeued": 0, "removed": 0, "errors": []}
                if gateway.can_access(directory) and os.path.isdir(directory):
                    for path, kind in self._walk_media(directory, summary["errors"]):
                        summary["scanned"] += 1
                        try:
                            self._consider_file(path, kind, cfg, False, summary, source="watch")
                        except Exception as exc:
                            summary["errors"].append(str(exc))
                if summary["added"] or summary["updated"]:
                    self._log("info", "watch", f"新目录扫描完成：{directory}（新增 {summary['added']}）")
            finally:
                self._scan_lock.release()
        threading.Thread(target=run, name="subhunter-dirscan", daemon=True).start()

    def _walk_media(self, root: str, errors: list[str] | None = None):
        visited: set[tuple[int, int]] = set()
        def onerror(exc: OSError) -> None:
            if errors is not None:
                msg = f"{getattr(exc, 'filename', '')}: {exc.strerror or exc}"
                if msg not in errors:
                    errors.append(msg)
        for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False, onerror=onerror):
            try:
                st = os.stat(dirpath)
                key = (st.st_dev, st.st_ino)
            except OSError as exc:
                onerror(exc)
                dirnames[:] = []
                continue
            if key in visited:
                dirnames[:] = []
                continue
            visited.add(key)
            dirnames[:] = sorted(d for d in dirnames if not is_junk_dir(d))
            for fn in filenames:
                if fn.startswith("."):
                    continue
                kind = media_kind(fn)
                if not kind:
                    continue
                path = os.path.join(dirpath, fn)
                if os.path.islink(path) and not gateway.can_access(path):
                    continue
                yield path, kind

    @staticmethod
    def _fingerprint_for(path: str, kind: str, st: os.stat_result) -> str:
        if kind == "strm":
            url = read_strm_file(path)
            if url:
                return "strm:" + hashlib.sha1(url.encode("utf-8")).hexdigest()[:20]
        return f"{st.st_size}:{int(st.st_mtime)}"

    def _apply_tmdb_aliases(self, info: MediaInfo, aliases: list[str]) -> None:
        added = add_title_aliases(info, aliases)
        if added:
            self._log(
                "info", "search",
                f"TMDB 补全标题别名：{info.title} → {' / '.join(added[:4])}",
                f"备选标题：{info.alt_title or '—'}",
            )

    def _enrich_media_aliases(self, info: MediaInfo, cfg: dict[str, Any]) -> None:
        """可选：配置 TMDB 后，为单一语言片名补全中英文标题别名（查询失败不影响搜索）。"""
        api_key = (os.environ.get("SUBHUNTER_TMDB_API_KEY") or "").strip() or str(cfg.get("tmdb_api_key") or "").strip()
        if not api_key:
            return
        titles = info.search_titles()
        has_cjk_title = any(has_cjk(t) for t in titles)
        has_latin_title = any((not has_cjk(t)) and re.search(r"[A-Za-z]", t) for t in titles)
        if has_cjk_title and has_latin_title:
            return
        base_url = (
            (os.environ.get("SUBHUNTER_TMDB_API_BASE") or "").strip()
            or str(cfg.get("tmdb_api_base") or "").strip()
            or DEFAULT_TMDB_API_BASE
        )
        cache_key = "|".join([
            "tv" if info.is_tv else "movie",
            str(info.year or ""), str(info.from_nfo.get("tmdb_id") or ""),
            str(info.from_nfo.get("imdb_id") or ""), base_url,
            "|".join(re.sub(r"[^0-9a-z\u3400-\u9fff]+", "", t.casefold()) for t in titles),
        ])
        now = time.time()
        with self._alias_lock:
            cached = self._alias_cache.get(cache_key)
            if cached and now - float(cached.get("ts") or 0) < float(cached.get("ttl") or 7 * 24 * 3600):
                aliases = cached.get("aliases") or []
                cached_hit = True
            else:
                aliases = []
                cached_hit = False
        if cached_hit:
            self._apply_tmdb_aliases(info, [str(a) for a in aliases])
            return
        timeout = max(3.0, min(10.0, float(cfg.get("request_timeout", 20) or 20)))
        try:
            result = tmdb_lookup_aliases(
                title=info.title,
                extra_titles=[info.alt_title, *info.aliases],
                year=info.year,
                is_tv=info.is_tv,
                imdb_id=str(info.from_nfo.get("imdb_id") or ""),
                tmdb_id=info.from_nfo.get("tmdb_id"),
                api_key=api_key,
                base_url=base_url,
                timeout=timeout,
            )
        except MetadataError as exc:
            warn = False
            with self._alias_lock:
                if len(self._alias_cache) >= 800:
                    self._alias_cache.clear()
                self._alias_cache[cache_key] = {"ts": now, "aliases": [], "ttl": 300}
                if now - self._tmdb_last_warn > 300:
                    self._tmdb_last_warn = now
                    warn = True
            if warn:
                self._log("warn", "search", f"TMDB 别名查询失败（不影响正常搜索）：{exc}", base_url)
            return
        result_aliases = [str(a) for a in (result.get("aliases") or []) if isinstance(a, str)]
        with self._alias_lock:
            if len(self._alias_cache) >= 800:
                self._alias_cache.clear()
            self._alias_cache[cache_key] = {"ts": now, "aliases": result_aliases, "ttl": 7 * 24 * 3600}
        self._apply_tmdb_aliases(info, result_aliases)

    def _media_fields(self, path: str, kind: str, info: MediaInfo, st: os.stat_result, fp: str) -> dict[str, Any]:
        directory = os.path.dirname(path)
        return {
            "path": path,
            "directory": directory,
            "filename": os.path.basename(path),
            "ext": os.path.splitext(path)[1].lower(),
            "kind": kind,
            "size": int(st.st_size),
            "mtime": int(st.st_mtime),
            "fingerprint": fp,
            "title": info.title,
            "alt_title": info.alt_title,
            "year": info.year,
            "season": info.season,
            "episode": info.episode,
            "is_tv": 1 if info.is_tv else 0,
            "resolution": info.resolution,
            "source": info.source,
            "group_name": info.group_name,
            "parsed_json": json.dumps(info.to_dict(), ensure_ascii=False),
            "strm_url": info.strm_url,
        }

    @staticmethod
    def _recognition_changed(rec: dict[str, Any], info: MediaInfo) -> bool:
        if any(rec.get(k) != getattr(info, k) for k in ("title", "year", "is_tv", "season", "episode")):
            return True
        try:
            previous = json.loads(rec.get("parsed_json") or "{}")
        except (ValueError, TypeError):
            return True
        if not isinstance(previous, dict) or previous.get("from_nfo", {}) != info.from_nfo:
            return True
        # 数据库里可能含有 TMDB 补全的别名，只比较本地新得到的片名。
        known = [rec.get("title"), rec.get("alt_title"), *(previous.get("aliases") or [])]
        return any(a and a not in known for a in [info.alt_title, *info.aliases])

    def _consider_file(
        self, path: str, kind: str, cfg: dict[str, Any], full: bool,
        summary: dict[str, Any], source: str = "scan", index: NfoIndex = nfo_index,
    ) -> bool:
        """处理单个媒体文件：新增 / 变更 / 全量重置 / 丢失字幕检测。返回是否被加入队列。"""
        name = os.path.basename(path)
        if is_excluded_name(name, cfg.get("exclude_keywords") or []):
            summary["excluded"] = summary.get("excluded", 0) + 1
            return False
        try:
            st = os.stat(path)
        except OSError:
            return False
        if not stat.S_ISREG(st.st_mode):
            return False
        min_bytes = int(cfg.get("min_file_size_mb", 20)) * 1024 * 1024
        if kind == "video" and min_bytes > 0 and st.st_size < min_bytes:
            summary["too_small"] = summary.get("too_small", 0) + 1
            return False
        fp = self._fingerprint_for(path, kind, st)
        now = time.time()
        with self._register_lock:
            rec = self.db.get_media_by_path(path)
            if rec is None:
                info = build_media_info(path, index)
                data = self._media_fields(path, kind, info, st, fp)
                data.update(
                    status="pending", force=1 if full else 0, attempts=0, error="",
                    discovered_at=now, last_scan_at=now, last_search_at=None, updated_at=now,
                )
                mid = self.db.insert_media(data)
                summary["added"] = summary.get("added", 0) + 1
                if source == "watch":
                    self._log("info", "watch", f"实时监控：发现新媒体文件 {name}", path)
                self._enqueue(mid)
                return True

            mid = int(rec["id"])
            updates: dict[str, Any] = {"last_scan_at": now}
            status = rec.get("status") or "pending"
            queued = False
            if status in ("ignored", "cancelled"):
                # 已忽略或已手动取消的任务不随扫描自动复活，需要手动重试。
                self.db.update_media(mid, **updates)
                return False

            changed = rec.get("fingerprint") != fp
            if not changed and not full:
                saved = rec.get("subtitle_path")
                if status == "searching" or (status == "downloaded" and saved and os.path.isfile(saved)):
                    self.db.update_media(mid, **updates)
                    return False
            existing = find_existing_subtitles(path)
            existing_json = json.dumps(existing, ensure_ascii=False)
            desired = cfg.get("languages") or ["zh-Hans", "en"]
            langs, plain = existing_language_coverage(existing, path)
            complete = set(desired) <= covered_languages(langs, plain, desired, cfg["prefer_bilingual"])

            info = None
            if not changed and not full and status in ("not_found", "failed") and not complete:
                info = build_media_info(path, index)
                changed = self._recognition_changed(rec, info)
            if changed or full:
                info = info or build_media_info(path, index)
                updates.update(self._media_fields(path, kind, info, st, fp))
                updates.update(
                    status="pending", force=1 if full else 0, attempts=0, error="", score=None,
                    provider="", subtitle_path="", subtitle_lang="", subtitle_release="",
                    best_candidate_json="", existing_subs_json=existing_json,
                )
                self.db.update_media(mid, **updates)
                key = "updated" if changed else "requeued"
                summary[key] = summary.get(key, 0) + 1
                queued = self._enqueue(mid)
            elif status == "pending":
                updates["existing_subs_json"] = existing_json
                self.db.update_media(mid, **updates)
                summary["requeued"] = summary.get("requeued", 0) + 1
                queued = self._enqueue(mid)
            elif status in ("downloaded", "skipped"):
                if complete:
                    updates.update(existing_subs_json=existing_json, subtitle_path=existing[0], status="skipped",
                                   error="已有所选语言的字幕", force=0)
                else:
                    updates.update(status="pending", attempts=0, error="", force=0, score=None, provider="",
                                   subtitle_path="", subtitle_lang="", subtitle_release="", existing_subs_json=existing_json)
                self.db.update_media(mid, **updates)
                if not complete:
                    summary["requeued"] += 1
                    queued = self._enqueue(mid)
            elif status in ("not_found", "failed") and complete:
                updates.update(status="skipped", error="已有所选语言的字幕", existing_subs_json=existing_json,
                               subtitle_path=existing[0], force=0)
                self.db.update_media(mid, **updates)
            elif (status == "failed" and int(rec.get("attempts") or 0) < int(cfg["max_attempts"])
                  and not rec.get("force")):
                updates.update(status="pending", error="", force=0)
                self.db.update_media(mid, **updates)
                summary["requeued"] = summary.get("requeued", 0) + 1
                queued = self._enqueue(mid)
            else:
                self.db.update_media(mid, **updates)
            return queued

    # ------------------------------------------------------------------
    # 实时监控回调
    # ------------------------------------------------------------------
    def handle_fs_change(self, path: str) -> None:
        if self._stop.is_set():
            return
        kind = media_kind(path)
        if not kind or not gateway.can_access(path) or not os.path.isfile(path) or os.path.basename(path).startswith("."):
            return
        try:
            cfg = self.settings_snapshot()
            summary: dict[str, Any] = {"added": 0, "updated": 0, "requeued": 0}
            self._consider_file(path, kind, cfg, False, summary, source="watch")
        except Exception as exc:
            self._log("warn", "watch", f"处理监控事件失败：{os.path.basename(path)}（{exc}）", path)

    def handle_fs_removed(self, path: str) -> None:
        try:
            if os.path.lexists(path):
                return
            rec = self.db.get_media_by_path(path)
            if rec:
                self.db.delete_media(int(rec["id"]))
                self._log("info", "watch", f"实时监控：媒体文件已移除 {os.path.basename(path)}", path)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 队列与 Worker
    # ------------------------------------------------------------------
    def _enqueue(self, media_id: int) -> bool:
        if media_id <= 0:
            return False
        with self._queue_lock:
            if media_id in self._queued or media_id in self._active:
                return False
            self._queued.add(media_id)
        self._queue.put(media_id)
        return True

    def _resize_workers(self, desired: int) -> None:
        # 启动、保存时同步并发数。空闲线程无需每半秒查询一次数据库。
        with self._workers_lock:
            self._worker_target = desired
            self._workers = [t for t in self._workers if t.is_alive()]
            while len(self._workers) < desired:
                t = threading.Thread(target=self._worker_loop, name="subhunter-worker", daemon=True)
                t.start()
                self._workers.append(t)

    def _worker_loop(self) -> None:
        while not self._stop.is_set():
            with self._workers_lock:
                if len(self._workers) > self._worker_target:
                    self._workers.remove(threading.current_thread())
                    return
            try:
                mid = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if mid == -1:
                try:
                    self._queue.task_done()
                except Exception:
                    pass
                break
            with self._queue_lock:
                self._queued.discard(mid)
                self._active.add(mid)
            try:
                if not self._stop.is_set():
                    self._process_media(mid)
            except Exception as exc:
                try:
                    self._log("error", "worker", f"处理任务异常：{exc}", f"media_id={mid}")
                    self.db.execute(
                        "UPDATE media SET status='failed', error=?, attempts=attempts+1, force=0, updated_at=? "
                        "WHERE id=? AND status='searching'", ("处理失败，请查看运行日志", time.time(), mid),
                    )
                except Exception:
                    pass
            finally:
                with self._queue_lock:
                    self._active.discard(mid)
                # 执行期间收到重试或文件变更时，旧任务退出后补回待处理项。
                if not self._stop.is_set() and self.db.query_one(
                    "SELECT 1 FROM media WHERE id=? AND status='pending'", (mid,)
                ):
                    self._enqueue(mid)
                try:
                    self._queue.task_done()
                except Exception:
                    pass

    def _scheduler_loop(self) -> None:
        while not self._stop.wait(2.0):
            try:
                self._season_cache.prune()
                cfg = self.settings_snapshot()
                # 首次调度即检查，之后由检查器限频。与扫描开关及媒体目录无关。
                if cfg["auto_check_updates"]:
                    self.updates.start_if_due()
                if not cfg.get("scan_enabled") or not cfg.get("media_dirs"):
                    continue
                interval = int(cfg.get("scan_interval_minutes", 360)) * 60
                if interval <= 0:
                    continue
                last = float(self.db.get_setting("state.last_auto_scan_ts", 0) or 0)
                if last <= 0:
                    # 首次运行：以启动扫描时间为基准
                    last = self._last_startup_scan_ts or time.time()
                    self.db.set_setting("state.last_auto_scan_ts", last)
                if time.time() - last >= interval:
                    res = self.trigger_scan(False, source="schedule")
                    if res.get("started"):
                        self.db.set_setting("state.last_auto_scan_ts", time.time())
            except Exception:
                continue

    # ------------------------------------------------------------------
    # 核心：处理单个媒体任务
    # ------------------------------------------------------------------
    def _provider_accepts_langs(self, pid: str, langs: list[str]) -> bool:
        spec = PROVIDER_SPEC_BY_ID.get(pid) or {}
        supports = set(spec.get("supports") or [])
        if not supports:
            return True
        for l in langs:
            if _LANG_VARIANTS.get(l, {l}) & supports:
                return True
        return False

    def _resolve_output_path(
        self, media_path: str, language: str, fmt: str, cfg: dict[str, Any], provider: str, title: str,
        owned_paths: set[str],
    ) -> str:
        naming = cfg.get("naming", "lang")
        tpl = cfg.get("naming_template", "{name}.{lang}.{ext}")
        out_path = output_subtitle_path(media_path, language, fmt, naming, tpl, provider, title)
        if not out_path.lower().endswith("." + fmt.lower()):
            raise SubtitleError("命名模板必须以 .{ext} 结尾")
        if os.path.lexists(out_path) and not cfg.get("overwrite_existing") and out_path not in owned_paths:
            directory = os.path.dirname(media_path)
            stem = os.path.splitext(os.path.basename(media_path))[0]
            candidates = [
                os.path.join(directory, f"{stem}.{language}.{fmt}"),
                os.path.join(directory, f"{stem}.{lang_short(language)}.{fmt}"),
            ]
            for alt in candidates:
                if alt != out_path and not os.path.lexists(alt):
                    return alt
            raise SubtitleError(f"字幕已存在：{os.path.basename(out_path)}")
        return out_path

    def _save_subtitle(
        self, media_path: str, language: str, fmt: str, cfg: dict[str, Any], provider: str,
        title: str, data: bytes, owned_paths: set[str],
    ) -> str:
        if not gateway.can_access(media_path):
            raise SubtitleError("目录未授权，请检查飞牛的文件夹授权")
        out_path = self._resolve_output_path(media_path, language, fmt, cfg, provider, title, owned_paths)
        try:
            _atomic_write(out_path, data, replace=bool(cfg["overwrite_existing"] or out_path in owned_paths))
        except FileExistsError as exc:
            raise SubtitleError(f"字幕已存在：{os.path.basename(out_path)}") from exc
        except PermissionError as exc:
            raise SubtitleError("无法保存字幕，请检查目录写入权限") from exc
        except OSError as exc:
            raise SubtitleError(f"保存字幕失败：{exc.strerror or exc}") from exc
        return out_path

    def _search_provider(
        self, provider: Provider, media: MediaInfo, ctx: ProviderContext,
        errors: list[dict[str, str]], filename: str = "",
    ) -> list[Candidate]:
        try:
            found = provider.search(media, ctx)
        except ProviderError as exc:
            message, kind = exc.message, exc.kind
        except Exception as exc:
            message, kind = f"内部错误：{exc}", "error"
        else:
            self.db.bump_usage(provider.id, "searched")
            return found
        errors.append({"provider": provider.id, "name": provider.name, "message": message, "kind": kind})
        self.db.bump_usage(provider.id, "failed")
        if filename:
            self._log("warn", "provider", f"{provider.name} 搜索失败：{message}", filename)
        return []

    def _prepare_subtitle(self, provider: Provider, cand: Candidate, info: MediaInfo, cfg: dict[str, Any]):
        def load() -> SubtitleDownload:
            dl = provider.download(cand)
            return SubtitleDownload(extract_subtitle_files(dl.filename, dl.data))

        season = info.season if info.season is not None else cand.season
        episode = info.episode if info.episode is not None else cand.episode
        is_pack = bool(cand.score_detail.get("pack"))
        if is_pack and info.is_tv and episode is not None and cand.uid:
            download = self._season_cache.get(provider, cand.uid, load)
        else:
            download = load()
        files = download.files
        if info.is_tv and episode is None and len(files) > 1:
            raise SubtitleError("压缩包内有多个字幕，请填写集数后重搜")
        chosen = choose_best_file(
            files, is_tv=info.is_tv, season=season, episode=episode,
            language=cand.language, fmt_hint=cand.fmt, require_episode=is_pack,
        )
        fmt = chosen.fmt or subtitle_format_of(chosen.name) or cand.fmt or "srt"
        data = validate_and_normalize(chosen.data, fmt, to_utf8=bool(cfg.get("convert_utf8", True)))
        return fmt, data, refine_language(cand.language, data), download

    def _record_download(self, provider_id: str, download: SubtitleDownload) -> bool:
        """在 _register_lock 内成功写入后调用。同一包只记一次，返回本次是否复用。"""
        if download.counted:
            return True
        self.db.bump_usage(provider_id, "downloaded")
        download.counted = True
        return False

    def _process_media(self, mid: int) -> None:
        rec = self.db.get_media(mid)
        if not rec:
            return
        if rec["status"] != "pending":
            return
        path = rec["path"]
        if not self.db.update_media(mid, expected_status="pending", status="searching", last_search_at=time.time(), error=""):
            return

        def update(**fields: Any) -> bool:
            # 不覆盖用户在网络请求期间执行的忽略、重试或删除操作。
            return self.db.update_media(mid, expected_status="searching", **fields)

        cfg = self.settings_snapshot()
        name = os.path.basename(path)
        if not gateway.can_access(path):
            update(status="failed", error="媒体目录未授权", attempts=int(rec["attempts"]) + 1, force=0)
            return
        if not os.path.isfile(path):
            update(status="failed", error="媒体文件不存在或已被移除", attempts=int(rec.get("attempts") or 0) + 1, force=0)
            self._log("warn", "worker", f"任务跳过：媒体文件不存在 {name}", path)
            return
        force = bool(rec.get("force"))
        kind = rec.get("kind") or media_kind(path) or "video"
        if is_excluded_name(name, cfg.get("exclude_keywords") or []):
            update(status="skipped", error="命中排除关键词", force=0)
            return
        try:
            st = os.stat(path)
        except OSError:
            update(status="failed", error="无法读取媒体文件信息", attempts=int(rec.get("attempts") or 0) + 1, force=0)
            return
        min_bytes = int(cfg.get("min_file_size_mb", 20)) * 1024 * 1024
        if kind == "video" and min_bytes > 0 and st.st_size < min_bytes:
            update(status="skipped", error=f"文件小于 {cfg.get('min_file_size_mb')} MB", force=0)
            return

        try:
            info = build_media_info(path)
        except Exception as exc:
            update(status="failed", error=f"解析媒体信息失败：{exc}", attempts=int(rec.get("attempts") or 0) + 1, force=0)
            return
        existing = find_existing_subtitles(path)
        existing_json = json.dumps(existing, ensure_ascii=False)
        desired: list[str] = cfg.get("languages") or ["zh-Hans", "en"]
        prefer_bi = bool(cfg.get("prefer_bilingual", True))
        existing_langs, plain = existing_language_coverage(existing, path)
        covered = covered_languages(existing_langs, plain, desired, prefer_bi)
        missing = [l for l in desired if l not in covered]
        owned_records = self.db.list_subtitles(media_id=mid, limit=500)
        # 同一路径可能先自动下载、再由用户手选替换。以最后一次写入为准。
        latest = {r["file_path"]: r for r in reversed(owned_records)}
        owned_paths: set[str] = set()
        if force:
            for filename, record in latest.items():
                if record["manual"] or os.path.dirname(filename) != os.path.dirname(path) or os.path.islink(filename):
                    continue
                try:
                    saved_stat = os.stat(filename)
                except OSError:
                    continue
                if saved_stat.st_size == record["size"] and saved_stat.st_mtime <= record["downloaded_at"]:
                    owned_paths.add(filename)
        if existing and not missing and not force:
            saved = next((r["file_path"] for r in owned_records if r["file_path"] in existing), "")
            update(status="downloaded" if saved else "skipped", subtitle_path=saved or existing[0],
                   existing_subs_json=existing_json, error="" if saved else "已有所选语言的字幕", force=0)
            return
        if force and existing:
            # 全量扫描或单项全量重搜时，搜索所有所选语言。
            # （已有字幕是否允许覆盖由 _resolve_output_path 根据是否本软件下载判断）
            missing = list(desired)

        if info.title or info.from_nfo.get("tmdb_id") or info.from_nfo.get("imdb_id"):
            try:
                self._enrich_media_aliases(info, cfg)
            except Exception:
                pass
        if self._recognition_changed(rec, info):
            update(title=info.title, alt_title=info.alt_title, year=info.year, is_tv=int(info.is_tv),
                   season=info.season, episode=info.episode, parsed_json=json.dumps(info.to_dict(), ensure_ascii=False))
        titles = info.search_titles()
        if not titles or (info.is_tv and info.episode is None):
            reason = "未识别片名" if not titles else "未识别集数"
            update(status="not_found", error=f"{reason}，请手动搜索或补充 NFO", attempts=0,
                   force=0, existing_subs_json=existing_json)
            return

        provider_instances = self._get_providers(cfg)
        order: list[str] = [pid for pid in (cfg.get("provider_order") or []) if pid in provider_instances]
        enabled = [
            provider_instances[pid] for pid in order
            if provider_instances[pid].enabled and self._provider_accepts_langs(pid, missing)
        ]
        if not enabled:
            any_enabled = any(p.enabled for p in provider_instances.values())
            msg = (
                "已启用的字幕库不支持%s" % "、".join(lang_label(l) for l in missing)
                if any_enabled else "请先启用并配置字幕库"
            )
            update(status="failed", error=msg, attempts=int(rec["attempts"]) + 1, force=0, existing_subs_json=existing_json)
            self._log("warn", "provider", f"{msg}：{name}")
            return

        threshold = int(cfg.get("auto_threshold", 50))
        ctx = ProviderContext(languages=missing, timeout=float(cfg.get("request_timeout", 20)),
                              data_dir=self.data_dir, min_score=threshold, prefer_bilingual=prefer_bi)
        errors: list[dict[str, str]] = []
        searched: list[str] = []
        accepted: list[Candidate] = []
        rejected: list[Candidate] = []
        blocked_providers: set[str] = set()
        attempt_errors: list[str] = []
        tried: set[tuple[str, str]] = set()
        limit = max(5, len(enabled))

        def searching() -> bool:
            return not self._stop.is_set() and bool(self.db.query_one(
                "SELECT 1 FROM media WHERE id=? AND status='searching'", (mid,)
            ))

        def candidates() -> Iterator[Candidate]:
            # 写入成功才停止搜索。失败则继续查下一库，保留其余候选供最后比选。
            for provider in enabled:
                if not searching():
                    return
                searched.append(provider.name)
                found = self._search_provider(provider, info, ctx, errors, name)
                good, bad = rank_candidates(info, found, missing, prefer_bilingual=prefer_bi)
                accepted.extend(good)
                rejected.extend(bad)
                if cfg.get("smart_search", True) and good and strong_match(info, good[0], threshold):
                    yield good[0]
            accepted.sort(key=lambda c: (c.score, c.downloads or 0), reverse=True)
            seen = {pid for pid, _ in tried}
            extra: list[Candidate] = []
            for cand in accepted:
                if cand.score < threshold:
                    break
                if cand.provider in seen:
                    extra.append(cand)
                else:
                    seen.add(cand.provider)
                    yield cand
            yield from extra

        for cand in candidates():
            if len(tried) >= limit or not searching():
                break
            if (cand.provider, cand.uid) in tried:
                continue
            provider = provider_instances.get(cand.provider)
            if provider is None or not provider.enabled or cand.provider in blocked_providers:
                continue
            tried.add((cand.provider, cand.uid))
            try:
                fmt, data, language, download = self._prepare_subtitle(provider, cand, info, cfg)
                if not language_wanted(language, missing):
                    raise SubtitleError(f"校正后的字幕语言（{lang_label(language)}）不在待补语言中")
                with self._register_lock:
                    current = self.db.get_media(mid)
                    if not current or current["status"] != "searching" or self._stop.is_set():
                        return
                    if not os.path.isfile(path):
                        update(status="failed", error="媒体文件已移除", force=0)
                        return
                    out_path = self._save_subtitle(path, language, fmt, cfg, cand.provider, info.title, data, owned_paths)
                    best = self._enrich_candidate(cand)
                    new_existing = find_existing_subtitles(path)
                    update(
                        status="downloaded", score=cand.score, provider=cand.provider, subtitle_path=out_path,
                        subtitle_lang=language, subtitle_release=cand.release_name or cand.title,
                        best_candidate_json=json.dumps(best, ensure_ascii=False), error="", attempts=0, force=0,
                        existing_subs_json=json.dumps(new_existing, ensure_ascii=False),
                    )
                    self.db.add_subtitle({
                        "media_id": mid, "media_path": path, "file_path": out_path, "language": language,
                        "provider": cand.provider, "provider_name": provider.name,
                        "release_name": cand.release_name or cand.title, "score": cand.score,
                        "format": fmt, "size": len(data), "downloaded_at": time.time(), "manual": 0,
                    })
                    reused = self._record_download(cand.provider, download)
                self._log(
                    "info", "download",
                    f"{'复用整季包' if reused else '已下载字幕'}：{name} → {os.path.basename(out_path)}（{lang_label(language)} · {provider.name} · 评分 {cand.score}）",
                    f"已查字幕库：{' → '.join(searched)}\n发布名：{cand.release_name or cand.title}\n来源页面：{cand.page_url}\n媒体路径：{path}",
                )
                self._notify_fnos(out_path, cfg)
                return
            except ProviderError as exc:
                self.db.bump_usage(cand.provider, "failed")
                attempt_errors.append(f"{provider.name}：{exc.message}")
                if exc.kind in ("blocked", "auth", "config"):
                    blocked_providers.add(cand.provider)
                self._log("warn", "download", f"{provider.name} 下载失败：{exc.message}", f"{name} · 候选 {cand.release_name or cand.title}")
            except SubtitleError as exc:
                attempt_errors.append(f"{provider.name}：{exc}")
                self._log("warn", "download", f"字幕文件不可用：{exc}", f"{name} · 候选 {cand.release_name or cand.title}（{provider.name}）")
            except Exception as exc:
                attempt_errors.append(f"{provider.name}：{exc}")
                self._log("warn", "download", f"下载处理异常：{exc}", f"{name} · 候选 {cand.release_name or cand.title}（{provider.name}）")

        if not searching():
            if self._stop.is_set():
                update(status="pending", force=rec.get("force") or 0)
            return
        if len(errors) == len(enabled):
            reason = "；".join(f"{e['name']}：{e['message']}" for e in errors[:3])
            update(status="failed", error=f"字幕库搜索全部失败：{reason}",
                attempts=int(rec.get("attempts") or 0) + 1, force=0, existing_subs_json=existing_json,
            )
            self._log("error", "search", f"搜索失败：{name}（{len(errors)} 个字幕库均出错）", reason)
            return

        err_note = f"（另有 {len(errors)} 个字幕库请求失败）" if errors else ""

        if not accepted:
            best_json = ""
            if rejected:
                top_rej = rejected[0]
                best = self._enrich_candidate(top_rej)
                best_json = json.dumps(best, ensure_ascii=False)
                msg = f"{len(rejected)} 条字幕未匹配，{top_rej.reject_reason or '评分过低'}{err_note}"
            else:
                msg = f"已查 {len(searched)} 个字幕库，未找到字幕{err_note}"
            transient = any(e["kind"] in ("network", "timeout") for e in errors)
            update(status="failed" if transient else "not_found", score=None, provider="", error=msg,
                best_candidate_json=best_json, attempts=int(rec["attempts"]) + 1 if transient else 0,
                force=0, existing_subs_json=existing_json,
            )
            self._log("info", "search", f"未找到匹配字幕：{name}", msg)
            return

        top = accepted[0]
        if top.score < threshold:
            best = self._enrich_candidate(top)
            msg = f"最佳匹配「{top.title or top.release_name}」评分 {top.score} 低于自动下载阈值 {threshold}{err_note}"
            update(status="not_found", score=top.score, provider=top.provider, error=msg,
                best_candidate_json=json.dumps(best, ensure_ascii=False), attempts=0, force=0,
                existing_subs_json=existing_json,
            )
            self._log("info", "search", f"未自动下载：{name}（最高分 {top.score} < 阈值 {threshold}）", msg)
            return

        best = self._enrich_candidate(top)
        reason = attempt_errors[-1] if attempt_errors else "没有可用的下载来源"
        update(status="failed", score=top.score, provider=top.provider,
            error=f"字幕下载失败：{reason}", best_candidate_json=json.dumps(best, ensure_ascii=False),
            attempts=int(rec.get("attempts") or 0) + 1, force=0, existing_subs_json=existing_json,
        )
        self._log("warn", "download", f"自动下载失败：{name}", "；".join(attempt_errors[:4]))

    # ------------------------------------------------------------------
    # 手动搜索 / 下载
    # ------------------------------------------------------------------
    def _server_provider_names(self) -> dict[str, str]:
        return {p["id"]: p["name"] for p in PROVIDER_SPECS}

    def _enrich_candidate(self, c: Candidate) -> dict[str, Any]:
        d = c.public_dict()
        d["provider_name"] = PROVIDER_SPEC_BY_ID.get(c.provider, {}).get("name", c.provider)
        d["language_label"] = d.get("language_label") or lang_label(c.language)
        d["lang_label"] = lang_label(c.language)
        return d

    def manual_search(self, params: dict[str, Any]) -> dict[str, Any]:
        cfg = self.settings_snapshot()
        media_id = params.get("media_id")
        row = None
        media_path = ""
        if media_id:
            try:
                row = self.db.get_media(int(media_id))
            except Exception:
                row = None
            if not row:
                raise ValueError("媒体任务不存在")
            if not gateway.can_access(row["path"]):
                raise ValueError("媒体目录未授权")
            if not os.path.isfile(row["path"]):
                raise ValueError("媒体文件不存在或已被移除")
            media_path = row["path"]
        if media_path and "title" not in params:
            info = build_media_info(media_path)
            if not info.title:
                raise ValueError("未识别片名，请手动填写")
        else:
            # 临时纠正片名/季集，目标路径始终从关联任务读取。
            title = str(params.get("title") or "").strip()
            if not title:
                raise ValueError("请输入片名")
            year = params.get("year")
            try:
                year_i = int(year) if year not in (None, "", 0, "0") else None
            except (TypeError, ValueError):
                year_i = None
            is_tv = bool(params.get("is_tv"))
            season = params.get("season")
            episode = params.get("episode")
            try:
                season_i = int(season) if is_tv and season not in (None, "") else None
                episode_i = int(episode) if is_tv and episode not in (None, "") else None
            except (TypeError, ValueError):
                raise ValueError("季数和集数请填写整数") from None
            if (season_i is not None and not 0 <= season_i <= 99) or (episode_i is not None and not 0 <= episode_i <= 9999):
                raise ValueError("季数或集数超出范围")
            info = media_from_query(title, year=year_i, is_tv=is_tv, season=season_i, episode=episode_i,
                                    alt_title=str(params.get("alt_title") or "").strip())
        try:
            self._enrich_media_aliases(info, cfg)
        except Exception:
            pass
        languages = params.get("languages", cfg["languages"])
        if not isinstance(languages, list) or not languages or any(lang not in VALID_LANGS for lang in languages):
            raise ValueError("请选择字幕语言")
        prefer_bi = bool(cfg.get("prefer_bilingual", True))
        provider_instances = self._get_providers(cfg)
        order = [pid for pid in (cfg.get("provider_order") or []) if pid in provider_instances]
        if not any(provider_instances[pid].enabled for pid in order):
            raise ValueError("请先启用并配置字幕库")
        ctx = ProviderContext(languages=languages, timeout=float(cfg.get("request_timeout", 20)),
                              data_dir=self.data_dir, prefer_bilingual=prefer_bi)
        all_candidates: list[Candidate] = []
        errors: list[dict[str, str]] = []
        for pid in order:
            provider = provider_instances[pid]
            if provider.enabled:
                all_candidates.extend(self._search_provider(provider, info, ctx, errors))
        accepted, rejected = rank_candidates(info, all_candidates, languages, prefer_bilingual=prefer_bi)
        search_id = uuid.uuid4().hex[:16]
        with self._manual_lock:
            now = time.time()
            for k in [k for k, v in self._manual_cache.items() if now - v["ts"] > 1800]:
                self._manual_cache.pop(k, None)
            while len(self._manual_cache) >= 30:
                oldest = min(self._manual_cache.items(), key=lambda kv: kv[1]["ts"])[0]
                self._manual_cache.pop(oldest, None)
            self._manual_cache[search_id] = {
                "ts": now,
                "candidates": {c.uid: c for c in accepted + rejected[:20]},
                "fingerprint": row["fingerprint"] if row else None,
                "media_id": int(media_id) if media_id else None,
                "media_path": media_path,
                "info": info,
            }
        return {
            "search_id": search_id,
            "media": {
                "id": row["id"] if row else None,
                "path": media_path,
                "title": info.title,
                "alt_title": info.alt_title,
                "year": info.year,
                "is_tv": info.is_tv,
                "season": info.season,
                "episode": info.episode,
                "strm_url": _strm_source(info.strm_url),
            },
            "languages": languages,
            "threshold": int(cfg.get("auto_threshold", 50)),
            "total": len(all_candidates),
            "candidates": [self._enrich_candidate(c) for c in accepted[:60]],
            "rejected": [self._enrich_candidate(c) for c in rejected[:20]],
            "errors": errors,
        }

    def manual_download(self, search_id: str, uid: str) -> dict[str, Any]:
        with self._manual_lock:
            entry = self._manual_cache.get(search_id or "")
            if entry and time.time() - entry["ts"] >= 1800:
                self._manual_cache.pop(search_id, None)
                entry = None
        if not entry:
            raise ValueError("搜索结果已过期，请重新搜索")
        cand: Candidate | None = entry["candidates"].get(uid)
        if not cand:
            raise ValueError("候选字幕不存在或已过期，请重新搜索")
        cfg = self.settings_snapshot()
        provider = self._get_providers(cfg).get(cand.provider)
        if provider is None or not provider.enabled:
            raise ValueError("请先启用该字幕库")
        info: MediaInfo = entry["info"]
        season = info.season if info.season is not None else cand.season
        episode = info.episode if info.episode is not None else cand.episode
        if info.is_tv and episode is None and cand.score_detail.get("pack"):
            raise ValueError("这是剧集合集，请填写集数后重新搜索")
        media_id = entry.get("media_id")
        media_path = entry.get("media_path") or ""
        if media_id:
            row = self.db.get_media(int(media_id))
            if not row:
                raise ValueError("媒体任务不存在")
            media_path = row["path"]
            if not gateway.can_access(media_path):
                raise ValueError("媒体目录未授权")
            if not os.path.isfile(media_path):
                raise ValueError("媒体文件不存在或已被移除")
            target_dir = os.path.dirname(media_path)
        else:
            manual_dir = cfg.get("manual_dir") or ""
            if not manual_dir:
                raise ValueError("请先在设置中选择手动下载目录")
            if not gateway.can_access(manual_dir):
                raise ValueError("手动下载目录未授权")
            if not os.path.isdir(manual_dir):
                raise ValueError("手动下载目录不存在或无权访问")
            target_dir = manual_dir
        try:
            fmt, data, language, download = self._prepare_subtitle(provider, cand, info, cfg)
        except ProviderError as exc:
            self.db.bump_usage(cand.provider, "failed")
            raise ValueError(f"{provider.name} 下载失败：{exc.message}") from exc
        except SubtitleError as exc:
            raise ValueError(str(exc)) from exc
        target = media_path
        if not media_id:
            stem = _safe_title_for_filename(info.title)
            if info.is_tv and episode is not None:
                stem += f".S{season:02d}E{episode:02d}" if season is not None else f".E{episode:02d}"
            target = os.path.join(target_dir, stem + ".mkv")
            cfg = {**cfg, "naming": "lang"}
        with self._register_lock:
            if media_id:
                current = self.db.get_media(int(media_id))
                if not current or current["fingerprint"] != entry["fingerprint"] or not os.path.isfile(media_path):
                    raise ValueError("媒体文件已变更，请重新搜索")
            try:
                out_path = self._save_subtitle(target, language, fmt, cfg, cand.provider, info.title, data, set())
            except SubtitleError as exc:
                raise ValueError(str(exc)) from exc
            self.db.add_subtitle({
                "media_id": media_id, "media_path": media_path, "file_path": out_path,
                "language": language, "provider": cand.provider, "provider_name": provider.name,
                "release_name": cand.release_name or cand.title, "score": cand.score, "format": fmt,
                "size": len(data), "downloaded_at": time.time(), "manual": 1,
            })
            if media_id:
                self.db.update_media(
                    int(media_id), status="downloaded", score=cand.score, provider=cand.provider, subtitle_path=out_path,
                    subtitle_lang=language, subtitle_release=cand.release_name or cand.title, error="", force=0,
                    best_candidate_json=json.dumps(self._enrich_candidate(cand), ensure_ascii=False),
                    attempts=0, existing_subs_json=json.dumps(find_existing_subtitles(media_path), ensure_ascii=False),
                )
            reused = self._record_download(cand.provider, download)
        self._log(
            "info", "download",
            f"{'手动复用整季包' if reused else '手动下载字幕'}：{info.title} → {os.path.basename(out_path)}（{lang_label(language)} · {provider.name} · 评分 {cand.score}）",
            f"发布名：{cand.release_name or cand.title}\n来源页面：{cand.page_url}",
        )
        self._notify_fnos(out_path, cfg)
        return {
            "ok": True, "file_path": out_path, "language": language, "language_label": lang_label(language),
            "fmt": fmt, "provider": cand.provider, "provider_name": provider.name, "score": cand.score,
        }

    # ------------------------------------------------------------------
    # 任务操作
    # ------------------------------------------------------------------
    def retry_task(self, media_id: int, full: bool = False) -> dict[str, Any]:
        rec = self.db.get_media(int(media_id))
        if not rec:
            raise ValueError("媒体任务不存在")
        if not gateway.can_access(rec["path"]):
            raise ValueError("媒体目录未授权")
        if not os.path.isfile(rec["path"]):
            raise ValueError("媒体文件不存在或已被移除")
        if full:
            self._season_cache.clear()
        with self._register_lock:
            self.db.update_media(int(media_id), status="pending", force=int(full), attempts=0, error="")
        self._enqueue(int(media_id))
        self._log("info", "task", f"手动重试任务：{rec['filename']}" + ("（全量）" if full else ""))
        return {"ok": True, "id": int(media_id), "status": "pending"}

    def _retry_tasks_by_status(self, status: str, label: str) -> dict[str, Any]:
        rows = self.db.query(
            "SELECT id, path, filename FROM media WHERE status = ? ORDER BY updated_at ASC, id ASC",
            (status,),
        )
        retried = 0
        skipped = 0
        for rec in rows:
            if not gateway.can_access(rec["path"]) or not os.path.isfile(rec["path"]):
                skipped += 1
                continue
            if not self.db.update_media(rec["id"], expected_status=status, status="pending", force=0, attempts=0, error=""):
                skipped += 1
                continue
            self._enqueue(rec["id"])
            retried += 1
        if retried:
            self._log("info", "task", f"重试{label}任务 {retried} 个" + (f"，跳过 {skipped} 个" if skipped else ""))
        return {"ok": True, "retried": retried, "skipped": skipped, "total": len(rows)}

    def retry_failed_tasks(self) -> dict[str, Any]:
        """把当前所有「失败」任务重新加入队列（用于 SubHD 验证后或批量重试搜索/下载失败的任务）。"""
        return self._retry_tasks_by_status("failed", "失败")

    def retry_not_found_tasks(self) -> dict[str, Any]:
        """把当前所有「未找到」任务重新加入队列（用于升级搜索规则/补全别名后重新搜索，不影响已下载任务）。"""
        return self._retry_tasks_by_status("not_found", "未找到")

    def _cancel_locked(self, mid: int) -> dict[str, Any]:
        """在 _register_lock 内把任务标记为已取消。调用方需持有 self._register_lock。"""
        # worker 把 pending 改为 searching 时没有持有 _register_lock，
        # 因此用 expected_status 条件更新，并在状态变化时重读重试。
        for _ in range(5):
            rec = self.db.get_media(mid)
            if not rec:
                raise ValueError("媒体任务不存在")
            status = rec["status"]
            if status not in CANCELLABLE_STATUSES:
                if status == "downloaded":
                    msg = "任务已下载完成，无法取消"
                elif status == "cancelled":
                    msg = "任务已经是取消状态"
                else:
                    msg = "任务当前不在搜索队列中，无法取消"
                return {"ok": True, "id": mid, "cancelled": False, "status": status, "message": msg}
            if self.db.update_media(
                mid, expected_status=status, status="cancelled", force=0, error="已手动取消",
            ):
                # 状态已变为 cancelled 并提交。worker 后续的 update() 均带
                # expected_status="searching"，且写入字幕前会在 _register_lock 内
                # 再次校验状态，因此取消成功后不会再写入字幕。
                return {"ok": True, "id": mid, "cancelled": True, "status": "cancelled",
                        "filename": rec["filename"]}
        rec = self.db.get_media(mid)
        status = rec["status"] if rec else ""
        return {"ok": True, "id": mid, "cancelled": False, "status": status,
                "message": "任务状态刚刚发生变化，请稍后重试"}

    def cancel_task(self, media_id: int) -> dict[str, Any]:
        """取消单个排队中或搜索中的任务；正在进行的搜索会被中止且不会写入字幕。"""
        mid = int(media_id)
        with self._register_lock:
            res = self._cancel_locked(mid)
        name = res.pop("filename", "")
        if res.get("cancelled"):
            self._log("info", "task", f"已取消任务：{name}")
        return res

    def _normalize_cancel_ids(self, media_ids: list[Any]) -> list[int]:
        ids: list[int] = []
        seen: set[int] = set()
        for raw in media_ids or []:
            try:
                mid = int(raw)
            except (TypeError, ValueError):
                continue
            if mid > 0 and mid not in seen:
                seen.add(mid)
                ids.append(mid)
        return ids

    def _cancel_task_ids(self, ids: list[int]) -> dict[str, Any]:
        """在 _register_lock 内逐个取消给定任务；分批持锁，避免大批量取消长时间阻塞 worker。"""
        cancelled_ids: list[int] = []
        skipped = 0
        names: list[str] = []
        batch = 500
        for start in range(0, len(ids), batch):
            chunk = ids[start:start + batch]
            with self._register_lock:
                for mid in chunk:
                    try:
                        res = self._cancel_locked(mid)
                    except ValueError:
                        skipped += 1
                        continue
                    if res.get("cancelled"):
                        cancelled_ids.append(mid)
                        names.append(res.get("filename", ""))
                    else:
                        skipped += 1
        if cancelled_ids:
            self._log(
                "info", "task",
                f"批量取消任务 {len(cancelled_ids)} 个" + (f"，跳过 {skipped} 个" if skipped else ""),
                "、".join(names[:10]) + ("…" if len(names) > 10 else ""),
            )
        return {"ok": True, "cancelled": len(cancelled_ids), "skipped": skipped,
                "total": len(ids), "ids": cancelled_ids}

    def cancel_tasks(self, media_ids: list[Any]) -> dict[str, Any]:
        """批量取消任务，返回实际取消数量、跳过数量与成功的任务 ID。"""
        ids = self._normalize_cancel_ids(media_ids)
        if not ids:
            raise ValueError("请选择要取消的任务")
        if len(ids) > 500:
            raise ValueError("一次最多取消 500 个任务")
        return self._cancel_task_ids(ids)

    def cancel_tasks_by_filter(
        self, *, status: str = "all", kind: str = "", query: str = "", exclude: list[Any] | None = None,
    ) -> dict[str, Any]:
        """取消当前筛选条件下全部排队中/搜索中的任务（「全选所有」跨页批量取消）。"""
        excluded: set[int] = set()
        for raw in exclude or []:
            try:
                mid = int(raw)
            except (TypeError, ValueError):
                continue
            if mid > 0:
                excluded.add(mid)
        ids = [
            mid for mid in self.db.cancellable_media_ids(status=status, query=query, kind=kind)
            if mid not in excluded
        ]
        return self._cancel_task_ids(ids)

    def ignore_task(self, media_id: int) -> dict[str, Any]:
        rec = self.db.get_media(int(media_id))
        if not rec:
            raise ValueError("媒体任务不存在")
        with self._register_lock:
            self.db.update_media(int(media_id), status="ignored", force=0, error="已手动忽略")
        self._log("info", "task", f"已忽略任务：{rec['filename']}")
        return {"ok": True, "id": int(media_id), "status": "ignored"}

    def unignore_task(self, media_id: int) -> dict[str, Any]:
        rec = self.db.get_media(int(media_id))
        if not rec:
            raise ValueError("媒体任务不存在")
        with self._register_lock:
            self.db.update_media(int(media_id), status="pending", force=0, attempts=0, error="")
        self._enqueue(int(media_id))
        return {"ok": True, "id": int(media_id), "status": "pending"}

    def delete_task(self, media_id: int) -> dict[str, Any]:
        rec = self.db.get_media(int(media_id))
        if not rec:
            raise ValueError("媒体任务不存在")
        with self._register_lock:
            self.db.delete_media(int(media_id))
        return {"ok": True}

    def delete_tasks(self, media_ids: list[Any]) -> dict[str, Any]:
        """批量删除任务记录（不影响媒体与已下载的字幕文件），返回删除数量与跳过数量。"""
        ids = self._normalize_cancel_ids(media_ids)
        if not ids:
            raise ValueError("请选择要删除的任务")
        if len(ids) > 500:
            raise ValueError("一次最多删除 500 个任务")
        return self._delete_task_ids(ids)

    def delete_tasks_by_filter(
        self, *, status: str = "all", kind: str = "", query: str = "", exclude: list[Any] | None = None,
    ) -> dict[str, Any]:
        """删除当前筛选条件下的全部任务记录（「全选所有」跨页批量删除）。"""
        excluded: set[int] = set()
        for raw in exclude or []:
            try:
                mid = int(raw)
            except (TypeError, ValueError):
                continue
            if mid > 0:
                excluded.add(mid)
        ids = [
            mid for mid in self.db.media_ids_by_filter(status=status, query=query, kind=kind)
            if mid not in excluded
        ]
        return self._delete_task_ids(ids)

    def _delete_task_ids(self, ids: list[int]) -> dict[str, Any]:
        """在 _register_lock 内逐个删除任务记录；排队中/搜索中的任务会跳过，需先取消再删除。"""
        deleted_ids: list[int] = []
        skipped = 0
        names: list[str] = []
        with self._register_lock:
            for mid in ids:
                rec = self.db.get_media(mid)
                if not rec or rec["status"] in CANCELLABLE_STATUSES:
                    skipped += 1
                    continue
                self.db.delete_media(mid)
                deleted_ids.append(mid)
                names.append(rec["filename"])
        if deleted_ids:
            self._log(
                "info", "task",
                f"批量删除任务记录 {len(deleted_ids)} 个" + (f"，跳过 {skipped} 个" if skipped else ""),
                "、".join(names[:10]) + ("…" if len(names) > 10 else ""),
            )
        return {"ok": True, "deleted": len(deleted_ids), "skipped": skipped,
                "total": len(ids), "ids": deleted_ids}

    def test_provider(self, provider_id: str) -> dict[str, Any]:
        if provider_id not in PROVIDER_SPEC_BY_ID:
            return {"ok": False, "message": "未知字幕库"}
        cfg = self.settings_snapshot()
        configs = load_provider_configs(self.db, include_secrets=True)
        try:
            providers = build_providers(configs, self.data_dir, timeout=float(cfg.get("request_timeout", 20)))
            result = providers[provider_id].test()
            if isinstance(result, dict):
                result.setdefault("ok", False)
                result.setdefault("message", "")
                return result
            return {"ok": False, "message": "测试返回异常"}
        except ProviderError as exc:
            return {"ok": False, "message": exc.message}
        except Exception as exc:
            return {"ok": False, "message": f"测试失败：{exc}"}

    # ------------------------------------------------------------------
    # SubHD 微信公众号验证（使用 Engine 内同一 Provider 实例，保持同一会话 Cookie / 验证数字）
    # ------------------------------------------------------------------
    def _subhd_provider(self):
        providers = self._get_providers()
        provider = providers.get("subhd")
        if provider is None or not hasattr(provider, "wechat_start"):
            raise ValueError("SubHD 字幕库不可用，请先在「字幕库」页启用 SubHD")
        return provider

    def subhd_wechat_start(self) -> dict[str, Any]:
        return self._subhd_provider().wechat_start()

    def subhd_wechat_status(self) -> dict[str, Any]:
        return self._subhd_provider().wechat_status()

    def subhd_wechat_qr(self) -> tuple[bytes, str]:
        return self._subhd_provider().wechat_qr()

    # ------------------------------------------------------------------
    # 查询 / 统计
    # ------------------------------------------------------------------
    def get_media_detail(self, media_id: int) -> dict[str, Any] | None:
        rec = self.db.get_media(int(media_id))
        if not rec:
            return None
        _hide_strm_link(rec)
        rec["status_label"] = STATUS_LABELS.get(rec["status"], rec["status"])
        rec["subtitles"] = self.db.list_subtitles(media_id=int(media_id), limit=50)
        return rec

    def list_tasks(self, **kwargs: Any) -> dict[str, Any]:
        rows, total = self.db.list_media(**kwargs)
        names = self._server_provider_names()
        for r in rows:
            _hide_strm_link(r)
            r["status_label"] = STATUS_LABELS.get(r["status"], r["status"])
            r["provider_name"] = names.get(r["provider"], r["provider"]) if r["provider"] else ""
            r["lang_label"] = lang_label(r["subtitle_lang"]) if r["subtitle_lang"] else ""
        return {"items": rows, "total": total, "page": kwargs.get("page", 1), "page_size": kwargs.get("page_size", 50)}

    def get_stats(self) -> dict[str, Any]:
        cfg = self.settings_snapshot()
        counts = self.db.status_counts()
        last_scan = self.db.get_setting("state.last_scan", None)
        usage = self.db.usage_totals()
        names = self._server_provider_names()
        provider_usage = [
            {"provider": pid, "provider_name": names.get(pid, pid), **usage.get(pid, {"searched": 0, "downloaded": 0, "failed": 0})}
            for pid in (cfg.get("provider_order") or list(names))
        ]
        with self._queue_lock:
            queue_size = len(self._queued)
        scan_state = dict(self._scan_state)
        if scan_state.get("running"):
            scan_state["elapsed"] = round(time.time() - float(scan_state.get("started_at") or time.time()), 1)
        last_auto = float(self.db.get_setting("state.last_auto_scan_ts", 0) or 0)
        next_scan_at = None
        if cfg.get("scan_enabled") and cfg.get("media_dirs") and int(cfg.get("scan_interval_minutes", 0)) > 0:
            base = last_auto or self._last_startup_scan_ts or time.time()
            next_scan_at = base + int(cfg.get("scan_interval_minutes", 360)) * 60
        watcher_info = {"available": False, "watched_dirs": 0, "enabled": bool(cfg.get("watch_enabled"))}
        if self.watcher is not None:
            try:
                watcher_info.update(self.watcher.status())
            except Exception:
                pass
        media_dirs = []
        for d in cfg.get("media_dirs") or []:
            exists = gateway.can_access(d) and os.path.isdir(d)
            media_dirs.append({"path": d, "exists": exists, "readable": exists and os.access(d, os.R_OK | os.X_OK)})
        return {
            "version": __version__,
            "update": {**self.updates.status(), "enabled": cfg["auto_check_updates"]},
            "data_dir": self.data_dir,
            "db_path": self.db.path,
            "started_at": self.started_at,
            "counts": {
                "all": counts.get("all", 0),
                "pending": counts.get("pending", 0) + counts.get("searching", 0),
                "searching": counts.get("searching", 0),
                "downloaded": counts.get("downloaded", 0),
                "skipped": counts.get("skipped", 0),
                "not_found": counts.get("not_found", 0),
                "failed": counts.get("failed", 0),
                "cancelled": counts.get("cancelled", 0),
                "ignored": counts.get("ignored", 0),
            },
            "downloaded_today": self.db.downloaded_today(),
            "queue_size": queue_size,
            "workers": len([t for t in self._workers if t.is_alive()]),
            "scan": scan_state,
            "last_scan": last_scan,
            "next_scan_at": next_scan_at,
            "watcher": watcher_info,
            "provider_usage": provider_usage,
            "media_dirs": media_dirs,
            "settings": {
                "watch_enabled": cfg.get("watch_enabled"), "scan_enabled": cfg.get("scan_enabled"),
                "scan_interval_minutes": cfg.get("scan_interval_minutes"), "languages": cfg.get("languages"),
                "auto_threshold": cfg.get("auto_threshold"),
                "poll_interval_seconds": cfg.get("poll_interval_seconds"),
                "overwrite_existing": cfg.get("overwrite_existing"),
            },
        }
