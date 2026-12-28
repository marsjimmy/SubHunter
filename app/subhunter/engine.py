"""SubHunter 核心引擎：扫描、实时监控队列、定时调度、字幕搜索/评分/下载落盘。"""
from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import shutil
import tempfile
import threading
import time
import uuid
from typing import Any

from . import __version__
from .config import (
    PROVIDER_SPEC_BY_ID,
    PROVIDER_SPECS,
    load_provider_configs,
    load_settings,
    save_settings,
)
from .db import Database
from .matcher import Candidate, media_from_query, rank_candidates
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
    output_subtitle_path,
    read_strm_file,
    subtitle_format_of,
)
from .providers import build_providers
from .providers.base import DownloadResult, Provider, ProviderContext, ProviderError
from .subtitles import (
    SubtitleError,
    SubtitleFile,
    choose_best_file,
    detect_language_from_content,
    extract_subtitle_files,
    validate_and_normalize,
)
from .util import lang_label, lang_short, normalize_lang, now_ts

STATUS_LABELS = {
    "pending": "等待处理",
    "searching": "搜索中",
    "downloaded": "已下载",
    "skipped": "已跳过",
    "not_found": "未找到",
    "failed": "失败",
    "ignored": "已忽略",
}

_LANG_VARIANTS = {
    "zh-Hans": {"zh-Hans", "zh-Bi", "zh"},
    "zh-Hant": {"zh-Hant", "zh-Bi", "zh"},
    "zh-Bi": {"zh-Bi", "zh-Hans", "zh-Hant"},
    "en": {"en"},
    "ja": {"ja"},
    "ko": {"ko"},
    "other": {"other"},
}


def _atomic_write(path: str, data: bytes) -> None:
    directory = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(prefix=".subhunter-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        try:
            os.chmod(tmp, 0o644)
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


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
        self._stop = threading.Event()
        self._queue: "queue.Queue[int]" = queue.Queue()
        self._queued: set[int] = set()
        self._active: set[int] = set()
        self._queue_lock = threading.RLock()
        self._register_lock = threading.RLock()

        self._providers: dict[str, Provider] | None = None
        self._providers_key: Any = None
        self._providers_lock = threading.RLock()

        self._workers: list[threading.Thread] = []
        self._workers_lock = threading.RLock()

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
        self._spawn_workers()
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

    def stop(self) -> None:
        if self._stop.is_set():
            return
        self._stop.set()
        if self.watcher is not None:
            try:
                self.watcher.stop()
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

    def apply_settings(self) -> dict[str, Any]:
        cfg = self.settings_snapshot()
        self._spawn_workers()
        if self.watcher is not None:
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
                self._providers = build_providers(configs, self.data_dir, timeout=float(cfg.get("request_timeout", 20)))
                self._providers_key = key
            return self._providers

    def invalidate_providers(self) -> None:
        with self._providers_lock:
            self._providers = None
            self._providers_key = None

    # ------------------------------------------------------------------
    # 扫描
    # ------------------------------------------------------------------
    def trigger_scan(self, full: bool = False, source: str = "manual") -> dict[str, Any]:
        with self._scan_meta_lock:
            if self._scan_thread is not None and self._scan_thread.is_alive():
                return {"started": False, "message": "已有扫描任务正在进行中，请稍候"}
            t = threading.Thread(target=self._scan_entry, args=(full, source), name="subhunter-scan", daemon=True)
            self._scan_thread = t
            t.start()
            return {"started": True, "message": "已开始全量扫描（重新搜索全部媒体）" if full else "已开始增量扫描"}

    def _scan_entry(self, full: bool, source: str) -> None:
        try:
            self.scan(full=full, source=source)
            if source == "schedule":
                self.db.set_setting("state.last_auto_scan_ts", time.time())
        except Exception as exc:
            self._log("error", "scan", f"扫描异常：{exc}")
            try:
                self._scan_state["running"] = False
                self._scan_state["message"] = f"扫描异常：{exc}"
            except Exception:
                pass

    def scan(self, full: bool = False, source: str = "manual") -> dict[str, Any]:
        if not self._scan_lock.acquire(blocking=False):
            return {"started": False, "message": "已有扫描任务正在进行中"}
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
            self._log("info", "scan", f"开始{'全量' if full else '增量'}扫描（{'手动' if source == 'manual' else source}）", f"目录：{', '.join(dirs)}")
            summary = self._scan_dirs(dirs, cfg, full)
            finished = time.time()
            self._scan_state.update(summary)
            self._scan_state["running"] = False
            self._scan_state["finished_at"] = finished
            errs = summary.get("errors") or []
            self._scan_state["message"] = (
                f"扫描完成：发现 {summary['scanned']} 个媒体文件，新增 {summary['added']}，更新 {summary['updated']}，"
                f"重新排队 {summary['requeued']}，清理失效记录 {summary['removed']}"
                + (f"，{len(errs)} 个目录/文件出错" if errs else "")
            )
            self._scan_state["errors"] = errs[:10]
            self._scan_state["excluded"] = summary.get("excluded", 0)
            self._scan_state["too_small"] = summary.get("too_small", 0)
            if errs:
                self._log("warn", "scan", f"扫描过程中有 {len(errs)} 个问题", "\n".join(errs[:8]))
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
        for root in dirs:
            if not os.path.isdir(root):
                summary["errors"].append(f"目录不存在或不可访问：{root}")
                self._log("warn", "scan", f"媒体目录不存在或无权限：{root}")
                continue
            seen: set[str] = set()
            for path, kind in self._walk_media(root, summary["errors"]):
                seen.add(path)
                summary["scanned"] += 1
                try:
                    self._consider_file(path, kind, cfg, full, summary, source="scan")
                except Exception as exc:
                    summary["errors"].append(f"{os.path.basename(path)}: {exc}")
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
                if os.path.isdir(directory):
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
        for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=True, onerror=onerror):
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
            dirnames[:] = sorted(d for d in dirnames if not is_junk_dir(d))
            for fn in filenames:
                if fn.startswith("."):
                    continue
                kind = media_kind(fn)
                if not kind:
                    continue
                yield os.path.join(dirpath, fn), kind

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
            str(info.year or ""),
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

    def _consider_file(
        self, path: str, kind: str, cfg: dict[str, Any], full: bool,
        summary: dict[str, Any], source: str = "scan",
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
        min_bytes = int(cfg.get("min_file_size_mb", 20)) * 1024 * 1024
        if kind == "video" and min_bytes > 0 and st.st_size < min_bytes:
            summary["too_small"] = summary.get("too_small", 0) + 1
            return False
        fp = self._fingerprint_for(path, kind, st)
        now = time.time()
        with self._register_lock:
            rec = self.db.get_media_by_path(path)
            if rec is None:
                info = build_media_info(path)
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
            existing = find_existing_subtitles(path)
            existing_json = json.dumps(existing, ensure_ascii=False)
            queued = False

            if status == "ignored":
                self.db.update_media(mid, **updates)
                return False

            if rec.get("fingerprint") != fp:
                info = build_media_info(path)
                updates.update(self._media_fields(path, kind, info, st, fp))
                updates.update(
                    status="pending", force=1 if full else 0, attempts=0, error="", score=None,
                    provider="", subtitle_path="", subtitle_lang="", subtitle_release="",
                    best_candidate_json="", existing_subs_json=existing_json,
                )
                self.db.update_media(mid, **updates)
                summary["updated"] = summary.get("updated", 0) + 1
                queued = self._enqueue(mid)
            elif full:
                info = build_media_info(path)
                updates.update(self._media_fields(path, kind, info, st, fp))
                updates.update(
                    status="pending", force=1, attempts=0, error="", score=None, provider="",
                    subtitle_path="", subtitle_lang="", subtitle_release="", best_candidate_json="",
                    existing_subs_json=existing_json,
                )
                self.db.update_media(mid, **updates)
                summary["requeued"] = summary.get("requeued", 0) + 1
                queued = self._enqueue(mid)
            elif status == "pending":
                updates["existing_subs_json"] = existing_json
                self.db.update_media(mid, **updates)
                summary["requeued"] = summary.get("requeued", 0) + 1
                queued = self._enqueue(mid)
            elif status == "searching":
                self.db.update_media(mid, **updates)
            elif status == "downloaded":
                subp = rec.get("subtitle_path") or ""
                if subp and os.path.isfile(subp):
                    self.db.update_media(mid, **updates)
                elif existing:
                    updates["subtitle_path"] = existing[0]
                    updates["existing_subs_json"] = existing_json
                    self.db.update_media(mid, **updates)
                else:
                    updates.update(status="pending", attempts=0, error="", force=0, score=None, provider="")
                    self.db.update_media(mid, **updates)
                    summary["requeued"] = summary.get("requeued", 0) + 1
                    queued = self._enqueue(mid)
                    self._log("warn", "scan", f"已下载字幕文件丢失，重新排队：{name}", path)
            elif status == "skipped":
                own = self.db.list_subtitles(media_id=mid, limit=1)
                if existing:
                    updates["existing_subs_json"] = existing_json
                    updates["subtitle_path"] = own[0]["file_path"] if own else rec.get("subtitle_path") or existing[0]
                    self.db.update_media(mid, **updates)
                elif kind == "strm" or min_bytes <= 0 or st.st_size >= min_bytes:
                    updates.update(status="pending", attempts=0, error="", force=0, score=None, provider="", existing_subs_json="[]")
                    self.db.update_media(mid, **updates)
                    summary["requeued"] = summary.get("requeued", 0) + 1
                    queued = self._enqueue(mid)
                else:
                    self.db.update_media(mid, **updates)
            elif status == "not_found":
                if existing:
                    updates.update(status="skipped", error="检测到已有字幕文件", existing_subs_json=existing_json,
                                   subtitle_path=existing[0], force=0)
                    self.db.update_media(mid, **updates)
                else:
                    self.db.update_media(mid, **updates)
            elif status == "failed":
                if existing:
                    updates.update(status="skipped", error="检测到已有字幕文件", existing_subs_json=existing_json,
                                   subtitle_path=existing[0], force=0)
                    self.db.update_media(mid, **updates)
                elif int(rec.get("attempts") or 0) < int(cfg.get("max_attempts", 3)) and not rec.get("force"):
                    updates.update(status="pending", error="", force=0)
                    self.db.update_media(mid, **updates)
                    summary["requeued"] = summary.get("requeued", 0) + 1
                    queued = self._enqueue(mid)
                else:
                    self.db.update_media(mid, **updates)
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
        if not kind or not os.path.isfile(path) or os.path.basename(path).startswith("."):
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

    def _desired_workers(self) -> int:
        try:
            return max(1, min(6, int(self.settings_snapshot().get("workers", 2))))
        except Exception:
            return 2

    def _spawn_workers(self) -> None:
        with self._workers_lock:
            self._workers = [t for t in self._workers if t.is_alive()]
            desired = self._desired_workers()
            while len(self._workers) < desired:
                idx = len(self._workers)
                t = threading.Thread(target=self._worker_loop, args=(idx,), name=f"subhunter-worker-{idx}", daemon=True)
                t.start()
                self._workers.append(t)

    def _worker_loop(self, idx: int) -> None:
        while not self._stop.is_set():
            try:
                mid = self._queue.get(timeout=0.5)
            except queue.Empty:
                if idx >= self._desired_workers():
                    break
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
                    self.db.update_media(mid, status="failed", error=f"内部错误：{exc}", attempts=1, force=0)
                except Exception:
                    pass
            finally:
                with self._queue_lock:
                    self._active.discard(mid)
                try:
                    self._queue.task_done()
                except Exception:
                    pass

    def _scheduler_loop(self) -> None:
        while not self._stop.wait(2.0):
            try:
                cfg = self.settings_snapshot()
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
        if os.path.exists(out_path) and not cfg.get("overwrite_existing") and out_path not in owned_paths:
            directory = os.path.dirname(media_path)
            stem = os.path.splitext(os.path.basename(media_path))[0]
            candidates = [
                os.path.join(directory, f"{stem}.{language}.{fmt}"),
                os.path.join(directory, f"{stem}.{lang_short(language)}.{fmt}"),
            ]
            for alt in candidates:
                if alt != out_path and not os.path.exists(alt):
                    return alt
            raise SubtitleError(f"目标字幕文件已存在且设置为不覆盖：{os.path.basename(out_path)}")
        return out_path

    def _process_media(self, mid: int) -> None:
        rec = self.db.get_media(mid)
        if not rec:
            return
        if rec["status"] not in ("pending", "searching"):
            return
        path = rec["path"]
        self.db.update_media(mid, status="searching", last_search_at=time.time(), error="")
        cfg = self.settings_snapshot()
        name = os.path.basename(path)
        if not os.path.isfile(path):
            self.db.update_media(mid, status="failed", error="媒体文件不存在或已被移除", attempts=int(rec.get("attempts") or 0) + 1, force=0)
            self._log("warn", "worker", f"任务跳过：媒体文件不存在 {name}", path)
            return
        force = bool(rec.get("force"))
        kind = rec.get("kind") or media_kind(path) or "video"
        if is_excluded_name(name, cfg.get("exclude_keywords") or []):
            self.db.update_media(mid, status="skipped", error="已按规则跳过：命中排除关键词", force=0)
            return
        try:
            st = os.stat(path)
        except OSError:
            self.db.update_media(mid, status="failed", error="无法读取媒体文件信息", attempts=int(rec.get("attempts") or 0) + 1, force=0)
            return
        min_bytes = int(cfg.get("min_file_size_mb", 20)) * 1024 * 1024
        if kind == "video" and min_bytes > 0 and st.st_size < min_bytes:
            self.db.update_media(mid, status="skipped", error=f"已按规则跳过：文件小于 {cfg.get('min_file_size_mb')} MB", force=0)
            return

        try:
            info = build_media_info(path)
        except Exception as exc:
            self.db.update_media(mid, status="failed", error=f"解析媒体信息失败：{exc}", attempts=int(rec.get("attempts") or 0) + 1, force=0)
            return
        before_alt = info.alt_title
        before_aliases = list(info.aliases)
        try:
            self._enrich_media_aliases(info, cfg)
        except Exception:
            pass
        if info.alt_title != before_alt or info.aliases != before_aliases:
            try:
                self.db.update_media(mid, alt_title=info.alt_title, parsed_json=json.dumps(info.to_dict(), ensure_ascii=False))
            except Exception:
                pass

        existing = find_existing_subtitles(path)
        existing_json = json.dumps(existing, ensure_ascii=False)
        desired: list[str] = cfg.get("languages") or ["zh-Hans", "en"]
        prefer_bi = bool(cfg.get("prefer_bilingual", True))
        existing_langs, plain = existing_language_coverage(existing, path)
        covered = covered_languages(existing_langs, plain, desired, prefer_bi)
        missing = [l for l in desired if l not in covered]
        overwrite = bool(cfg.get("overwrite_existing"))
        owned_records = self.db.list_subtitles(media_id=mid, limit=500)
        owned_paths = {s["file_path"] for s in owned_records}
        allow_force_research = force and not existing  # 没有已有字幕时的强制重搜
        allow_force_overwrite = force and bool(owned_records)  # 全量扫描/重试时允许覆盖本软件下载的字幕

        if existing and not missing and not force:
            self.db.update_media(
                mid, status="skipped", subtitle_path=(owned_records[0]["file_path"] if owned_records else existing[0]),
                existing_subs_json=existing_json, error="已存在所需语言的字幕，跳过", force=0,
            )
            return
        if force and existing:
            # 全量扫描 / 手动重试：对所有所需语言重新搜索一遍
            # （已有字幕是否允许覆盖由 _resolve_output_path 根据是否本软件下载判断）
            missing = list(desired)

        provider_instances = self._get_providers(cfg)
        order: list[str] = [pid for pid in (cfg.get("provider_order") or []) if pid in provider_instances]
        enabled = [
            provider_instances[pid] for pid in order
            if provider_instances[pid].enabled and self._provider_accepts_langs(pid, missing)
        ]
        if not enabled:
            any_enabled = any(p.enabled for p in provider_instances.values())
            msg = (
                "没有支持所选语言（%s）的已启用字幕库" % "、".join(lang_label(l) for l in missing)
                if any_enabled else "没有启用的字幕库，请先在「字幕库」页面启用至少一个字幕库"
            )
            self.db.update_media(mid, status="failed", error=msg, force=0, existing_subs_json=existing_json)
            self._log("warn", "provider", f"{msg}：{name}")
            return

        ctx = ProviderContext(languages=missing, timeout=float(cfg.get("request_timeout", 20)), data_dir=self.data_dir)
        all_candidates: list[Candidate] = []
        errors: list[dict[str, str]] = []
        ok_providers = 0
        for provider in enabled:
            if self._stop.is_set():
                self.db.update_media(mid, status="pending", force=rec.get("force") or 0)
                return
            try:
                found = provider.search(info, ctx)
                ok_providers += 1
                self.db.bump_usage(provider.id, "searched")
                all_candidates.extend(found)
            except ProviderError as exc:
                errors.append({"provider": provider.id, "name": provider.name, "message": exc.message, "kind": exc.kind})
                self.db.bump_usage(provider.id, "failed")
                self._log("warn", "provider", f"{provider.name} 搜索失败：{exc.message}", f"{name}（kind={exc.kind}）")
            except Exception as exc:
                errors.append({"provider": provider.id, "name": provider.name, "message": f"内部错误：{exc}", "kind": "error"})
                self.db.bump_usage(provider.id, "failed")
                self._log("warn", "provider", f"{provider.name} 搜索异常：{exc}", name)

        if ok_providers == 0 and errors:
            reason = "；".join(f"{e['name']}：{e['message']}" for e in errors[:3])
            self.db.update_media(
                mid, status="failed", error=f"字幕库搜索全部失败：{reason}",
                attempts=int(rec.get("attempts") or 0) + 1, force=0, existing_subs_json=existing_json,
            )
            self._log("error", "search", f"搜索失败：{name}（{len(errors)} 个字幕库均出错）", reason)
            return

        accepted, rejected = rank_candidates(info, all_candidates, missing, prefer_bilingual=prefer_bi)
        threshold = int(cfg.get("auto_threshold", 50))
        err_note = f"（另有 {len(errors)} 个字幕库请求失败）" if errors else ""

        if not accepted:
            rejected_sorted = sorted(rejected, key=lambda c: c.score, reverse=True)
            best_json = ""
            if rejected_sorted:
                top_rej = rejected_sorted[0]
                best = top_rej.public_dict()
                best["provider_name"] = PROVIDER_SPEC_BY_ID.get(top_rej.provider, {}).get("name", top_rej.provider)
                best_json = json.dumps(best, ensure_ascii=False)
                msg = f"共 {len(all_candidates)} 条候选均未通过匹配（示例：{top_rej.reject_reason or '评分过低'}）{err_note}"
            else:
                msg = f"各字幕库均未搜索到候选字幕{err_note}"
            self.db.update_media(
                mid, status="not_found", score=None, provider="", error=msg,
                best_candidate_json=best_json, attempts=0, force=0, existing_subs_json=existing_json,
            )
            self._log("info", "search", f"未找到匹配字幕：{name}", msg)
            return

        top = accepted[0]
        if top.score < threshold:
            best = top.public_dict()
            best["provider_name"] = PROVIDER_SPEC_BY_ID.get(top.provider, {}).get("name", top.provider)
            msg = f"最佳匹配「{top.title or top.release_name}」评分 {top.score} 低于自动下载阈值 {threshold}{err_note}"
            self.db.update_media(
                mid, status="not_found", score=top.score, provider=top.provider, error=msg,
                best_candidate_json=json.dumps(best, ensure_ascii=False), attempts=0, force=0,
                existing_subs_json=existing_json,
            )
            self._log("info", "search", f"未自动下载：{name}（最高分 {top.score} < 阈值 {threshold}）", msg)
            return

        pool = [c for c in accepted if c.score >= threshold]
        # 先覆盖每个字幕库的最佳候选，再补充整体高分候选，最多尝试 5 个，避免单一字幕库失败导致整体失败
        to_try: list[Candidate] = []
        seen_pids: set[str] = set()
        for c in pool:
            if c.provider not in seen_pids:
                to_try.append(c)
                seen_pids.add(c.provider)
        for c in pool:
            if len(to_try) >= 5:
                break
            if c not in to_try:
                to_try.append(c)
        to_try = sorted(to_try[:5], key=lambda c: (c.score, c.downloads or 0), reverse=True)
        attempt_errors: list[str] = []
        blocked_providers: set[str] = set()
        written = False
        for cand in to_try:
            provider = provider_instances.get(cand.provider)
            if provider is None or not provider.enabled or cand.provider in blocked_providers:
                continue
            try:
                dl: DownloadResult = provider.download(cand)
                files = extract_subtitle_files(dl.filename, dl.data)
                chosen = choose_best_file(
                    files, is_tv=info.is_tv, season=info.season, episode=info.episode,
                    language=cand.language, fmt_hint=cand.fmt,
                )
                fmt = chosen.fmt or subtitle_format_of(chosen.name) or cand.fmt or "srt"
                data = validate_and_normalize(chosen.data, fmt, to_utf8=bool(cfg.get("convert_utf8", True)))
                language = refine_language(cand.language, data)
                out_path = self._resolve_output_path(
                    path, language, fmt, cfg, cand.provider, info.title, owned_paths,
                )
                _atomic_write(out_path, data)
                now = time.time()
                best = top.public_dict()
                best["provider_name"] = PROVIDER_SPEC_BY_ID.get(top.provider, {}).get("name", top.provider)
                new_existing = find_existing_subtitles(path)
                self.db.update_media(
                    mid, status="downloaded", score=cand.score, provider=cand.provider, subtitle_path=out_path,
                    subtitle_lang=language, subtitle_release=cand.release_name or cand.title,
                    best_candidate_json=json.dumps(best, ensure_ascii=False), error="", attempts=0, force=0,
                    existing_subs_json=json.dumps(new_existing, ensure_ascii=False),
                )
                self.db.add_subtitle({
                    "media_id": mid, "media_path": path, "file_path": out_path, "language": language,
                    "provider": cand.provider, "provider_name": provider.name,
                    "release_name": cand.release_name or cand.title, "score": cand.score,
                    "format": fmt, "size": len(data), "downloaded_at": now, "manual": 0,
                })
                self.db.bump_usage(cand.provider, "downloaded")
                self._log(
                    "info", "download",
                    f"已下载字幕：{name} → {os.path.basename(out_path)}（{lang_label(language)} · {provider.name} · 评分 {cand.score}）",
                    f"发布名：{cand.release_name or cand.title}\n来源页面：{cand.page_url}\n媒体路径：{path}",
                )
                written = True
                break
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

        if written:
            return
        best = top.public_dict()
        best["provider_name"] = PROVIDER_SPEC_BY_ID.get(top.provider, {}).get("name", top.provider)
        reason = attempt_errors[-1] if attempt_errors else "没有可用的下载来源"
        self.db.update_media(
            mid, status="failed", score=top.score, provider=top.provider,
            error=f"下载/写入字幕失败：{reason}", best_candidate_json=json.dumps(best, ensure_ascii=False),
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
        d["provider_name"] = self._server_provider_names().get(c.provider, c.provider)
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
            if not os.path.isfile(row["path"]):
                raise ValueError("媒体文件不存在或已被移除")
            info = build_media_info(row["path"])
            media_path = row["path"]
            try:
                self._enrich_media_aliases(info, cfg)
            except Exception:
                pass
        else:
            title = str(params.get("title") or "").strip()
            if not title:
                raise ValueError("请输入要搜索的片名")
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
                season_i, episode_i = None, None
            info = media_from_query(title, year=year_i, is_tv=is_tv, season=season_i, episode=episode_i,
                                    alt_title=str(params.get("alt_title") or "").strip())
            try:
                self._enrich_media_aliases(info, cfg)
            except Exception:
                pass
        languages = [l for l in (params.get("languages") or cfg.get("languages") or ["zh-Hans", "en"]) if l]
        prefer_bi = bool(cfg.get("prefer_bilingual", True))
        provider_instances = self._get_providers(cfg)
        order = [pid for pid in (cfg.get("provider_order") or []) if pid in provider_instances]
        ctx = ProviderContext(languages=languages, timeout=float(cfg.get("request_timeout", 20)), data_dir=self.data_dir)
        all_candidates: list[Candidate] = []
        errors: list[dict[str, str]] = []
        for pid in order:
            provider = provider_instances[pid]
            if not provider.enabled:
                continue
            try:
                found = provider.search(info, ctx)
                self.db.bump_usage(pid, "searched")
                all_candidates.extend(found)
            except ProviderError as exc:
                self.db.bump_usage(pid, "failed")
                errors.append({"provider": pid, "name": provider.name, "message": exc.message, "kind": exc.kind})
            except Exception as exc:
                self.db.bump_usage(pid, "failed")
                errors.append({"provider": pid, "name": provider.name, "message": f"内部错误：{exc}", "kind": "error"})
        accepted, rejected = rank_candidates(info, all_candidates, languages, prefer_bilingual=prefer_bi)
        rejected_sorted = sorted(rejected, key=lambda c: c.score, reverse=True)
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
                "candidates": {c.uid: c for c in accepted + rejected_sorted[:30]},
                "providers": provider_instances,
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
                "strm_url": info.strm_url,
            },
            "languages": languages,
            "threshold": int(cfg.get("auto_threshold", 50)),
            "total": len(all_candidates),
            "candidates": [self._enrich_candidate(c) for c in accepted[:60]],
            "rejected": [self._enrich_candidate(c) for c in rejected_sorted[:20]],
            "errors": errors,
        }

    def manual_download(self, search_id: str, uid: str) -> dict[str, Any]:
        with self._manual_lock:
            entry = self._manual_cache.get(search_id or "")
        if not entry:
            raise ValueError("搜索结果已过期，请重新搜索")
        cand: Candidate | None = entry["candidates"].get(uid)
        if not cand:
            raise ValueError("候选字幕不存在或已过期，请重新搜索")
        cfg = self.settings_snapshot()
        provider = entry["providers"].get(cand.provider)
        if provider is None or not provider.enabled:
            raise ValueError("该字幕库未启用，请先在「字幕库」页面启用")
        info: MediaInfo = entry["info"]
        media_id = entry.get("media_id")
        media_path = entry.get("media_path") or ""
        if media_id:
            row = self.db.get_media(int(media_id))
            if not row:
                raise ValueError("媒体任务不存在")
            media_path = row["path"]
            if not os.path.isfile(media_path):
                raise ValueError("媒体文件不存在或已被移除")
            target_dir = os.path.dirname(media_path)
        else:
            manual_dir = cfg.get("manual_dir") or ""
            if not manual_dir:
                raise ValueError("请先在「设置」中配置「手动下载目录」，或从「媒体任务」列表中对具体媒体发起搜索")
            if not os.path.isdir(manual_dir):
                raise ValueError("手动下载目录不存在或无权访问")
            target_dir = manual_dir
        try:
            dl = provider.download(cand)
        except ProviderError as exc:
            self.db.bump_usage(cand.provider, "failed")
            raise ValueError(f"{provider.name} 下载失败：{exc.message}") from exc
        try:
            files = extract_subtitle_files(dl.filename, dl.data)
            chosen = choose_best_file(
                files, is_tv=info.is_tv, season=info.season, episode=info.episode,
                language=cand.language, fmt_hint=cand.fmt,
            )
            fmt = chosen.fmt or subtitle_format_of(chosen.name) or cand.fmt or "srt"
            data = validate_and_normalize(chosen.data, fmt, to_utf8=bool(cfg.get("convert_utf8", True)))
        except SubtitleError as exc:
            raise ValueError(f"字幕文件不可用：{exc}") from exc
        language = refine_language(cand.language, data)
        if media_id and media_path:
            out_path = output_subtitle_path(
                media_path, language, fmt, cfg.get("naming", "lang"), cfg.get("naming_template", "{name}.{lang}.{ext}"),
                cand.provider, info.title,
            )
        else:
            fake_media = os.path.join(target_dir, _safe_title_for_filename(info.title or "subtitle") + f".S{info.season:02d}E{info.episode:02d}.mkv") if (info.is_tv and info.episode is not None) else os.path.join(target_dir, _safe_title_for_filename(info.title or "subtitle") + ".mkv")
            out_path = output_subtitle_path(
                fake_media, language, fmt, "lang", cfg.get("naming_template", "{name}.{lang}.{ext}"),
                cand.provider, info.title,
            )
        _atomic_write(out_path, data)
        now = time.time()
        self.db.add_subtitle({
            "media_id": int(media_id) if media_id else None, "media_path": media_path, "file_path": out_path,
            "language": language, "provider": cand.provider, "provider_name": provider.name,
            "release_name": cand.release_name or cand.title, "score": cand.score, "format": fmt,
            "size": len(data), "downloaded_at": now, "manual": 1,
        })
        self.db.bump_usage(cand.provider, "downloaded")
        if media_id:
            new_existing = find_existing_subtitles(media_path)
            self.db.update_media(
                int(media_id), status="downloaded", score=cand.score, provider=cand.provider, subtitle_path=out_path,
                subtitle_lang=language, subtitle_release=cand.release_name or cand.title, error="", force=0,
                attempts=0, existing_subs_json=json.dumps(new_existing, ensure_ascii=False),
            )
        self._log(
            "info", "download",
            f"手动下载字幕：{info.title} → {os.path.basename(out_path)}（{lang_label(language)} · {provider.name} · 评分 {cand.score}）",
            f"发布名：{cand.release_name or cand.title}\n来源页面：{cand.page_url}",
        )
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
        if not os.path.isfile(rec["path"]):
            raise ValueError("媒体文件不存在或已被移除")
        self.db.update_media(int(media_id), status="pending", force=1, attempts=0, error="", updated_at=time.time())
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
            if not os.path.isfile(rec["path"]):
                skipped += 1
                continue
            self.db.update_media(int(rec["id"]), status="pending", force=1, attempts=0, error="", updated_at=time.time())
            self._enqueue(int(rec["id"]))
            retried += 1
        if retried:
            self._log("info", "task", f"全部重试{label}任务：{retried} 个已重新加入处理队列" + (f"，{skipped} 个文件已不存在已跳过" if skipped else ""))
        return {"ok": True, "retried": retried, "skipped": skipped, "total": len(rows)}

    def retry_failed_tasks(self) -> dict[str, Any]:
        """把当前所有「失败」任务重新加入队列（用于 SubHD 验证后或批量重试搜索/下载失败的任务）。"""
        return self._retry_tasks_by_status("failed", "失败")

    def retry_not_found_tasks(self) -> dict[str, Any]:
        """把当前所有「未找到」任务重新加入队列（用于升级搜索规则/补全别名后重新搜索，不影响已下载任务）。"""
        return self._retry_tasks_by_status("not_found", "未找到")

    def ignore_task(self, media_id: int) -> dict[str, Any]:
        rec = self.db.get_media(int(media_id))
        if not rec:
            raise ValueError("媒体任务不存在")
        self.db.update_media(int(media_id), status="ignored", force=0, error="已手动忽略")
        self._log("info", "task", f"已忽略任务：{rec['filename']}")
        return {"ok": True, "id": int(media_id), "status": "ignored"}

    def unignore_task(self, media_id: int) -> dict[str, Any]:
        rec = self.db.get_media(int(media_id))
        if not rec:
            raise ValueError("媒体任务不存在")
        self.db.update_media(int(media_id), status="pending", force=0, attempts=0, error="")
        self._enqueue(int(media_id))
        return {"ok": True, "id": int(media_id), "status": "pending"}

    def delete_task(self, media_id: int) -> dict[str, Any]:
        rec = self.db.get_media(int(media_id))
        if not rec:
            raise ValueError("媒体任务不存在")
        self.db.delete_media(int(media_id))
        return {"ok": True}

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
        rec["status_label"] = STATUS_LABELS.get(rec["status"], rec["status"])
        rec["subtitles"] = self.db.list_subtitles(media_id=int(media_id), limit=50)
        return rec

    def list_tasks(self, **kwargs: Any) -> dict[str, Any]:
        rows, total = self.db.list_media(**kwargs)
        names = self._server_provider_names()
        for r in rows:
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
            media_dirs.append({"path": d, "exists": os.path.isdir(d), "readable": os.access(d, os.R_OK | os.X_OK) if os.path.exists(d) else False})
        return {
            "version": __version__,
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
            },
        }