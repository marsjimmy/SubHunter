"""SubHunter HTTP 服务：REST API + 内置中文 Web 界面。"""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from . import APP_ID, APP_NAME, __version__
from . import gateway
from .config import (
    FNOS_CONNECTION_KEYS,
    PROVIDER_SPEC_BY_ID,
    PROVIDER_SPECS,
    VALID_LANGS,
    language_options,
    load_settings,
    public_provider_specs,
    public_settings,
    merge_settings,
    save_provider_config,
    save_settings,
)
from .engine import STATUS_LABELS, Engine
from .providers.base import ProviderError
from .util import lang_label

WEB_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web")
_MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".json": "application/json; charset=utf-8",
}


class SubHunterHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, addr: tuple[str, int], handler: type, engine: Engine):
        super().__init__(addr, handler)
        self.engine = engine


class Handler(BaseHTTPRequestHandler):
    server_version = f"SubHunter/{__version__}"
    protocol_version = "HTTP/1.1"
    server: SubHunterHTTPServer  # type: ignore[assignment]

    # ------------------------------------------------------------------
    # 基础工具
    # ------------------------------------------------------------------
    def log_message(self, fmt: str, *args: Any) -> None:  # 精简访问日志
        if os.environ.get("SUBHUNTER_VERBOSE"):
            sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    @property
    def engine(self) -> Engine:
        return self.server.engine

    def _send_bytes(self, code: int, data: bytes, ctype: str, cache: str = "no-store") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _json(self, payload: Any, code: int = 200) -> None:
        data = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self._send_bytes(code, data, "application/json; charset=utf-8")

    def _ok(self, payload: Any = None, **extra: Any) -> None:
        body: dict[str, Any] = {"ok": True}
        if isinstance(payload, dict):
            body.update(payload)
        elif payload is not None:
            body["data"] = payload
        body.update(extra)
        self._json(body)

    def _err(self, message: str, code: int = 400, **extra: Any) -> None:
        self._json({"ok": False, "error": message, **extra}, code)

    def _body(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) > 1:
            self.close_connection = True
            raise ValueError("请求长度无效")
        if length == 0:
            return {}
        if length > 4 * 1024 * 1024:
            self.close_connection = True
            raise ValueError("请求超过 4 MB")
        raw = self.rfile.read(length)
        if not raw.strip():
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError("JSON 格式有误") from exc
        if not isinstance(data, dict):
            raise ValueError("请提交 JSON 对象")
        return data

    @staticmethod
    def _qs(qs: dict[str, list[str]], key: str, default: str = "") -> str:
        vals = qs.get(key)
        return vals[0] if vals else default

    def _int_qs(self, qs: dict[str, list[str]], key: str, default: int) -> int:
        try:
            return int(self._qs(qs, key, str(default)))
        except ValueError:
            return default

    # ------------------------------------------------------------------
    # 分发
    # ------------------------------------------------------------------
    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_HEAD(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        try:
            parts = urlsplit(self.path)
            path = unquote(parts.path)
            qs = parse_qs(parts.query, keep_blank_values=True)
            if path.startswith("/api/"):
                self._handle_api(method, path, qs)
            elif method == "GET":
                self._serve_static(path)
            else:
                self._err("接口不存在", 404)
        except ValueError as exc:
            self._err(str(exc), 400)
        except BrokenPipeError:
            pass
        except Exception:
            traceback.print_exc()
            try:
                self._err("操作失败，请查看运行日志", 500)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # 静态资源
    # ------------------------------------------------------------------
    def _serve_static(self, path: str) -> None:
        if path in ("/", ""):
            rel = "index.html"
        else:
            rel = path.lstrip("/")
        if rel == "favicon.ico":
            self._send_bytes(204, b"", "image/x-icon")
            return
        full = os.path.realpath(os.path.join(WEB_DIR, rel))
        if not full.startswith(os.path.realpath(WEB_DIR) + os.sep) or not os.path.isfile(full):
            self._send_bytes(404, "404 Not Found".encode("utf-8"), "text/plain; charset=utf-8")
            return
        ext = os.path.splitext(full)[1].lower()
        try:
            with open(full, "rb") as fh:
                data = fh.read()
        except OSError:
            self._send_bytes(404, b"Not Found", "text/plain; charset=utf-8")
            return
        cache = "no-cache" if ext in (".html", ".js", ".css") else "public, max-age=3600"
        self._send_bytes(200, data, _MIME.get(ext, "application/octet-stream"), cache)

    # ------------------------------------------------------------------
    # API 路由
    # ------------------------------------------------------------------
    def _handle_api(self, method: str, path: str, qs: dict[str, list[str]]) -> None:
        eng = self.engine
        # HTTP/1.1 复用连接。即使路由不用参数，也要消费本次请求体。
        body = self._body()
        if "full" in body and not isinstance(body["full"], bool):
            raise ValueError("扫描模式无效")
        # --- 基础 ---
        if path == "/api/health" and method == "GET":
            self._ok({"app": APP_ID, "name": APP_NAME, "version": __version__, "time": time.time(), "started_at": eng.started_at})
            return

        if path == "/api/stats" and method == "GET":
            self._ok({"stats": eng.get_stats()})
            return

        if path == "/api/updates" and method == "GET":
            self._ok({"update": eng.updates.status(details=True)})
            return

        if path == "/api/updates/check" and method == "POST":
            eng.updates.start_if_due(manual=True)
            self._ok({"update": eng.updates.status(details=True)})
            return

        # --- 任务 ---
        if path == "/api/tasks" and method == "GET":
            status = self._qs(qs, "status", "all")
            kind = self._qs(qs, "kind", "")
            query = self._qs(qs, "query", "")
            sort = self._qs(qs, "sort", "updated_desc")
            page = max(1, self._int_qs(qs, "page", 1))
            page_size = max(1, min(200, self._int_qs(qs, "page_size", 50)))
            result = eng.list_tasks(status=status, query=query, kind=kind, page=page, page_size=page_size, sort=sort)
            result["filter_counts"] = eng.db.media_filter_counts(status=status, query=query, kind=kind)
            counts = eng.db.status_counts()
            result["counts"] = {
                "all": counts.get("all", 0),
                "pending": counts.get("pending", 0) + counts.get("searching", 0),
                "downloaded": counts.get("downloaded", 0),
                "skipped": counts.get("skipped", 0),
                "not_found": counts.get("not_found", 0),
                "failed": counts.get("failed", 0),
                "cancelled": counts.get("cancelled", 0),
                "ignored": counts.get("ignored", 0),
            }
            result["status_labels"] = STATUS_LABELS
            self._ok(result)
            return

        if path == "/api/tasks/retry-failed" and method == "POST":
            self._ok(eng.retry_failed_tasks())
            return
        if path == "/api/tasks/retry-not-found" and method == "POST":
            self._ok(eng.retry_not_found_tasks())
            return
        if path == "/api/tasks/cancel" and method == "POST":
            if body.get("all") is True:
                exclude = body.get("exclude")
                if exclude is None:
                    exclude = []
                if not isinstance(exclude, list):
                    raise ValueError("排除的任务列表无效")
                status = body.get("status")
                kind = body.get("kind")
                query = body.get("query")
                self._ok(eng.cancel_tasks_by_filter(
                    status=status if isinstance(status, str) and status else "all",
                    kind=kind if isinstance(kind, str) else "",
                    query=query if isinstance(query, str) else "",
                    exclude=exclude,
                ))
                return
            ids = body.get("ids")
            if not isinstance(ids, list):
                raise ValueError("请选择要取消的任务")
            self._ok(eng.cancel_tasks(ids))
            return

        if path == "/api/tasks/delete" and method == "POST":
            if body.get("all") is True:
                exclude = body.get("exclude")
                if exclude is None:
                    exclude = []
                if not isinstance(exclude, list):
                    raise ValueError("排除的任务列表无效")
                status = body.get("status")
                kind = body.get("kind")
                query = body.get("query")
                self._ok(eng.delete_tasks_by_filter(
                    status=status if isinstance(status, str) and status else "all",
                    kind=kind if isinstance(kind, str) else "",
                    query=query if isinstance(query, str) else "",
                    exclude=exclude,
                ))
                return
            ids = body.get("ids")
            if not isinstance(ids, list):
                raise ValueError("请选择要删除的任务")
            self._ok(eng.delete_tasks(ids))
            return

        m = re.fullmatch(r"/api/tasks/(\d+)", path)
        if m and method == "GET":
            detail = eng.get_media_detail(int(m.group(1)))
            if not detail:
                self._err("任务不存在", 404)
                return
            names = {p["id"]: p["name"] for p in PROVIDER_SPECS}
            detail["provider_name"] = names.get(detail.get("provider", ""), detail.get("provider", ""))
            for sub in detail.get("subtitles") or []:
                sub["language_label"] = lang_label(sub.get("language", ""))
                sub["provider_name"] = sub.get("provider_name") or names.get(sub.get("provider", ""), sub.get("provider", ""))
            self._ok({"item": detail})
            return

        m = re.fullmatch(r"/api/tasks/(\d+)/(retry|ignore|unignore|search|cancel)", path)
        if m and method == "POST":
            mid = int(m.group(1))
            action = m.group(2)
            if action == "retry":
                self._ok(eng.retry_task(mid, full=bool(body.get("full"))))
            elif action == "ignore":
                self._ok(eng.ignore_task(mid))
            elif action == "unignore":
                self._ok(eng.unignore_task(mid))
            elif action == "cancel":
                self._ok(eng.cancel_task(mid))
            else:
                body["media_id"] = mid
                self._ok({"result": eng.manual_search(body)})
            return

        m = re.fullmatch(r"/api/tasks/(\d+)", path)
        if m and method == "DELETE":
            self._ok(eng.delete_task(int(m.group(1))))
            return

        # --- 扫描 ---
        if path == "/api/scan" and method == "POST":
            full = bool(body.get("full"))
            res = eng.trigger_scan(full, source="manual")
            code = 200 if res.get("started") else 409
            self._json({"ok": bool(res.get("started")), "message": res.get("message", ""), "scan": eng.get_stats().get("scan")}, code)
            return

        if path == "/api/scan/status" and method == "GET":
            st = eng.get_stats()
            self._ok({"scan": st.get("scan"), "last_scan": st.get("last_scan"), "next_scan_at": st.get("next_scan_at"), "counts": st.get("counts")})
            return

        # --- 手动搜索 ---
        if path == "/api/search" and method == "POST":
            self._ok({"result": eng.manual_search(body)})
            return

        if path == "/api/search/download" and method == "POST":
            search_id = str(body.get("search_id") or "")
            uid = str(body.get("uid") or "")
            if not search_id or not uid:
                raise ValueError("请选择字幕后再下载")
            self._ok(eng.manual_download(search_id, uid))
            return

        # --- 字幕库 ---
        if path == "/api/providers" and method == "GET":
            items = public_provider_specs(eng.db)
            usage = {u["provider"]: u for u in eng.get_stats().get("provider_usage", [])}
            for item in items:
                item["usage"] = usage.get(item["id"], {"searched": 0, "downloaded": 0, "failed": 0})
            self._ok({"items": items})
            return

        m = re.fullmatch(r"/api/providers/([a-z0-9_]+)", path)
        if m and method in ("PUT", "POST"):
            pid = m.group(1)
            if pid not in PROVIDER_SPEC_BY_ID:
                self._err("未知字幕库", 404)
                return
            save_provider_config(eng.db, pid, body)
            eng.invalidate_providers()
            items = {i["id"]: i for i in public_provider_specs(eng.db)}
            eng._log("info", "provider", f"已更新字幕库配置：{items[pid]['name']}（{'启用' if items[pid]['config'].get('enabled') else '停用'}）")
            self._ok({"item": items[pid]})
            return

        m = re.fullmatch(r"/api/providers/([a-z0-9_]+)/test", path)
        if m and method == "POST":
            pid = m.group(1)
            if pid not in PROVIDER_SPEC_BY_ID:
                self._err("未知字幕库", 404)
                return
            res = eng.test_provider(pid)
            self._ok({"result": res})
            return

        # SubHD 微信公众号验证：获取 6 位数字 / 轮询解锁状态 / 代理公众号二维码
        if path == "/api/providers/subhd/wechat/start" and method == "POST":
            try:
                self._ok(eng.subhd_wechat_start())
            except ProviderError as exc:
                self._err(exc.message, 400)
            return

        if path == "/api/providers/subhd/wechat/status" and method == "GET":
            try:
                self._ok(eng.subhd_wechat_status())
            except ProviderError as exc:
                self._err(exc.message, 400)
            return

        if path == "/api/providers/subhd/wechat/qr" and method == "GET":
            try:
                data, ctype = eng.subhd_wechat_qr()
                self._send_bytes(200, data, ctype, cache="private, max-age=3600")
            except ProviderError as exc:
                self._err(exc.message, 400)
            return

        # --- 设置 ---
        if path == "/api/settings" and method == "GET":
            cfg = public_settings(eng.db)
            roots, source, note = gateway.allowed_roots()
            self._ok({
                "settings": cfg,
                "defaults": public_settings(),
                "language_options": language_options(),
                "fs_roots": roots,
                "fs_source": source,
                "fs_note": note,
                "provider_order": [{"id": p["id"], "name": p["name"]} for p in PROVIDER_SPECS],
                "valid_languages": VALID_LANGS,
            })
            return

        if path == "/api/settings" and method in ("PUT", "POST"):
            if "languages" in body and (not isinstance(body["languages"], list)
                    or not any(lang in VALID_LANGS for lang in body["languages"])):
                raise ValueError("请至少选择一种字幕语言")
            # 飞牛环境：媒体目录 / 手动下载目录必须位于用户已授权的文件夹范围内
            if gateway.is_fnos_runtime():
                roots, _source, _note = gateway.allowed_roots()
                checked: list[str] = []
                if isinstance(body.get("media_dirs"), list):
                    checked.extend(str(p) for p in body["media_dirs"] if p)
                if isinstance(body.get("manual_dir"), str) and body["manual_dir"].strip():
                    checked.append(body["manual_dir"].strip())
                for raw_dir in checked:
                    if not raw_dir.startswith("/") or "\x00" in raw_dir:
                        raise ValueError(f"目录必须是绝对路径：{raw_dir}")
                    norm_dir = os.path.normpath(raw_dir)
                    if not gateway.path_in_roots(norm_dir, roots):
                        raise ValueError(f"未授权目录 {raw_dir}。请在飞牛「应用设置 → 文件夹授权」中添加。")
            old = load_settings(eng.db)
            new_cfg = save_settings(eng.db, body)
            eng.apply_settings(previous=old)
            eng._log("info", "system", "已更新应用设置")
            dirs_changed = set(new_cfg.get("media_dirs") or []) != set(old.get("media_dirs") or [])
            scan = None
            if dirs_changed and new_cfg.get("media_dirs"):
                scan = eng.trigger_scan(False, source="settings")
            self._ok({"settings": public_settings(eng.db), "scan": scan})
            return

        # --- 飞牛影视联动测试 ---
        if path == "/api/fnos/test" and method == "POST":
            draft = {k: body[k] for k in (*FNOS_CONNECTION_KEYS, "_clear") if k in body}
            cfg = merge_settings(load_settings(eng.db), draft)
            result = eng.fnos_link.test_connection(cfg)
            self._ok({"result": result})
            return

        # --- 文件系统（目录选择） ---
        if path == "/api/fs/list" and method == "GET":
            self._ok(gateway.fs_list(self._qs(qs, "path", "")))
            return

        if path == "/api/fs/check" and method == "POST":
            self._ok({"result": gateway.fs_check(str(body.get("path") or ""))})
            return

        if path == "/api/fs/shared" and method == "GET":
            roots, source, note = gateway.shared_folders(force=True)
            self._ok({"paths": roots, "source": source, "note": note})
            return

        if path == "/api/fs/mkdir" and method == "POST":
            self._ok(gateway.fs_mkdir(str(body.get("path") or "")))
            return

        # --- 日志 / 字幕记录 ---
        if path == "/api/logs" and method == "GET":
            limit = max(1, min(1000, self._int_qs(qs, "limit", 200)))
            level = self._qs(qs, "level", "all")
            category = self._qs(qs, "category", "all")
            since_id = self._int_qs(qs, "since_id", 0)
            items = eng.db.list_events(limit=limit, level=level, category=category, since_id=since_id)
            self._ok({"items": items})
            return

        if path == "/api/logs/clear" and method == "POST":
            eng.db.clear_events()
            self._ok({"cleared": True})
            return

        if path == "/api/subtitles" and method == "GET":
            limit = max(1, min(500, self._int_qs(qs, "limit", 100)))
            media_id = self._qs(qs, "media_id", "")
            mid = int(media_id) if media_id.isdigit() else None
            items = eng.db.list_subtitles(media_id=mid, limit=limit)
            names = {p["id"]: p["name"] for p in PROVIDER_SPECS}
            for it in items:
                it["language_label"] = lang_label(it.get("language", ""))
                it["provider_name"] = it.get("provider_name") or names.get(it.get("provider", ""), it.get("provider", ""))
            self._ok({"items": items})
            return

        self._err("接口不存在", 404)


def create_server(host: str, port: int, data_dir: str) -> tuple[SubHunterHTTPServer, Engine]:
    engine = Engine(data_dir)
    httpd = SubHunterHTTPServer((host, port), Handler, engine)
    try:
        engine.start()
    except Exception:
        httpd.server_close()
        engine.stop()
        raise
    return httpd, engine


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="subhunter", description="字幕猎手 SubHunter · 飞牛 NAS 原生字幕自动下载服务")
    parser.add_argument("--host", default=os.environ.get("SUBHUNTER_HOST", "0.0.0.0"))
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("SUBHUNTER_PORT") or os.environ.get("TRIM_SERVICE_PORT") or "18768"),
    )
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("SUBHUNTER_DATA_DIR")
        or os.environ.get("TRIM_PKGVAR")
        or os.path.join(os.path.expanduser("~"), ".local", "share", "subhunter"),
    )
    args = parser.parse_args(argv)
    os.makedirs(args.data_dir, exist_ok=True)
    try:
        httpd, engine = create_server(args.host, args.port, args.data_dir)
    except OSError as exc:
        sys.stderr.write(f"启动失败：无法监听 {args.host}:{args.port}（{exc}）\n")
        return 1
    sys.stdout.write(f"SubHunter {__version__} listening on http://{args.host}:{args.port} (data: {args.data_dir})\n")
    sys.stdout.flush()

    def _shutdown(signum: int, _frame: Any) -> None:
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _shutdown)
        except (ValueError, OSError):
            pass
    try:
        httpd.serve_forever(poll_interval=0.5)
    finally:
        try:
            engine.stop()
        except Exception:
            pass
        try:
            httpd.server_close()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
