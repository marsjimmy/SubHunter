"""SQLite 数据层：媒体任务、已下载字幕记录、事件日志、设置与字幕库配置。"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS media (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL UNIQUE,
    directory TEXT NOT NULL DEFAULT '',
    filename TEXT NOT NULL DEFAULT '',
    ext TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'video',
    size INTEGER NOT NULL DEFAULT 0,
    mtime INTEGER NOT NULL DEFAULT 0,
    fingerprint TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    alt_title TEXT NOT NULL DEFAULT '',
    year INTEGER,
    season INTEGER,
    episode INTEGER,
    is_tv INTEGER NOT NULL DEFAULT 0,
    resolution TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    group_name TEXT NOT NULL DEFAULT '',
    parsed_json TEXT NOT NULL DEFAULT '{}',
    strm_url TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    score REAL,
    provider TEXT NOT NULL DEFAULT '',
    subtitle_path TEXT NOT NULL DEFAULT '',
    subtitle_lang TEXT NOT NULL DEFAULT '',
    subtitle_release TEXT NOT NULL DEFAULT '',
    existing_subs_json TEXT NOT NULL DEFAULT '[]',
    best_candidate_json TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    force INTEGER NOT NULL DEFAULT 0,
    discovered_at REAL NOT NULL DEFAULT 0,
    last_scan_at REAL,
    last_search_at REAL,
    updated_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_media_status ON media(status);
CREATE INDEX IF NOT EXISTS idx_media_updated ON media(updated_at);

CREATE TABLE IF NOT EXISTS subtitles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    media_id INTEGER,
    media_path TEXT NOT NULL,
    file_path TEXT NOT NULL,
    language TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL DEFAULT '',
    provider_name TEXT NOT NULL DEFAULT '',
    release_name TEXT NOT NULL DEFAULT '',
    score REAL DEFAULT 0,
    format TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0,
    downloaded_at REAL NOT NULL DEFAULT 0,
    manual INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_subtitles_media ON subtitles(media_id);
CREATE INDEX IF NOT EXISTS idx_subtitles_path ON subtitles(file_path);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    level TEXT NOT NULL DEFAULT 'info',
    category TEXT NOT NULL DEFAULT 'system',
    message TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);

CREATE TABLE IF NOT EXISTS provider_usage (
    provider TEXT NOT NULL,
    date TEXT NOT NULL,
    searched INTEGER NOT NULL DEFAULT 0,
    downloaded INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (provider, date)
);
"""

MEDIA_COLUMNS = {
    "path", "directory", "filename", "ext", "kind", "size", "mtime", "fingerprint",
    "title", "alt_title", "year", "season", "episode", "is_tv", "resolution", "source",
    "group_name", "parsed_json", "strm_url", "status", "score", "provider", "subtitle_path",
    "subtitle_lang", "subtitle_release", "existing_subs_json", "best_candidate_json",
    "error", "attempts", "force", "discovered_at", "last_scan_at", "last_search_at", "updated_at",
}


class Database:
    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        self._lock = threading.RLock()
        with self.connect() as conn:
            conn.executescript(SCHEMA)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        with self._lock:
            conn = self.connect()
            try:
                cur = conn.execute(sql, tuple(params))
                return [dict(r) for r in cur.fetchall()]
            finally:
                conn.close()

    def query_one(self, sql: str, params: Iterable[Any] = ()) -> dict[str, Any] | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def execute(self, sql: str, params: Iterable[Any] = ()) -> int:
        with self._lock:
            conn = self.connect()
            try:
                cur = conn.execute(sql, tuple(params))
                conn.commit()
                return cur.lastrowid or cur.rowcount
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # 设置
    # ------------------------------------------------------------------
    def get_setting(self, key: str, default: Any = None) -> Any:
        row = self.query_one("SELECT value FROM settings WHERE key = ?", (key,))
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except (ValueError, TypeError):
            return default

    def set_setting(self, key: str, value: Any) -> None:
        self.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value, ensure_ascii=False)),
        )

    # ------------------------------------------------------------------
    # 媒体
    # ------------------------------------------------------------------
    @staticmethod
    def _media_row_to_dict(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        d = dict(row)
        for key in ("parsed", "existing_subs", "best_candidate"):
            d.pop(key, None)
        try:
            d["parsed"] = json.loads(d.get("parsed_json") or "{}")
        except ValueError:
            d["parsed"] = {}
        try:
            d["existing_subs"] = json.loads(d.get("existing_subs_json") or "[]")
        except ValueError:
            d["existing_subs"] = []
        try:
            d["best_candidate"] = json.loads(d.get("best_candidate_json") or "null")
        except ValueError:
            d["best_candidate"] = None
        d["is_tv"] = bool(d.get("is_tv"))
        return d

    def get_media(self, media_id: int) -> dict[str, Any] | None:
        row = self.query_one("SELECT * FROM media WHERE id = ?", (media_id,))
        return self._media_row_to_dict(row) if row else None

    def get_media_by_path(self, path: str) -> dict[str, Any] | None:
        row = self.query_one("SELECT * FROM media WHERE path = ?", (path,))
        return self._media_row_to_dict(row) if row else None

    def insert_media(self, data: dict[str, Any]) -> int:
        cols = [c for c in data if c in MEDIA_COLUMNS]
        placeholders = ",".join("?" for _ in cols)
        sql = f"INSERT INTO media({','.join(cols)}) VALUES({placeholders})"
        return self.execute(sql, [data[c] for c in cols])

    def update_media(self, media_id: int, *, expected_status: str | None = None, **fields: Any) -> bool:
        clean = {k: v for k, v in fields.items() if k in MEDIA_COLUMNS}
        if not clean:
            return False
        if set(clean) != {"last_scan_at"}:
            clean.setdefault("updated_at", time.time())
        sets = ",".join(f"{k} = ?" for k in clean)
        sql = f"UPDATE media SET {sets} WHERE id = ?"
        params = [*clean.values(), media_id]
        if expected_status is not None:
            sql += " AND status = ?"
            params.append(expected_status)
        return self.execute(sql, params) > 0

    def update_media_by_path(self, path: str, **fields: Any) -> None:
        clean = {k: v for k, v in fields.items() if k in MEDIA_COLUMNS}
        if not clean:
            return
        clean.setdefault("updated_at", time.time())
        sets = ",".join(f"{k} = ?" for k in clean)
        self.execute(f"UPDATE media SET {sets} WHERE path = ?", list(clean.values()) + [path])

    @staticmethod
    def _media_filter_sql(status: str = "", query: str = "", kind: str = "") -> tuple[str, list[Any]]:
        """构造媒体任务筛选条件的 WHERE 子句与参数，供列表、计数与按条件取消共用。"""
        where: list[str] = []
        params: list[Any] = []
        if status and status != "all":
            if status in ("active", "pending"):
                where.append("status IN ('pending','searching')")
            elif status == "attention":
                where.append("status IN ('not_found','failed')")
            else:
                where.append("status = ?")
                params.append(status)
        if kind in ("video", "strm"):
            where.append("kind = ?")
            params.append(kind)
        if query and query.strip():
            like = f"%{query.strip()}%"
            where.append("(filename LIKE ? OR title LIKE ? OR alt_title LIKE ? OR subtitle_release LIKE ? OR error LIKE ?)")
            params.extend([like, like, like, like, like])
        where_sql = (" WHERE " + " AND ".join(where)) if where else ""
        return where_sql, params

    def list_media(
        self,
        *,
        status: str = "",
        query: str = "",
        kind: str = "",
        page: int = 1,
        page_size: int = 50,
        sort: str = "updated_desc",
    ) -> tuple[list[dict[str, Any]], int]:
        where_sql, params = self._media_filter_sql(status=status, query=query, kind=kind)
        order_map = {
            "updated_desc": "updated_at DESC, id DESC",
            "updated_asc": "updated_at ASC, id ASC",
            "name_asc": "title COLLATE NOCASE ASC, filename ASC",
            "name_desc": "title COLLATE NOCASE DESC, filename DESC",
            "score_desc": "score DESC NULLS LAST, updated_at DESC",
        }
        order_sql = order_map.get(sort, order_map["updated_desc"])
        total_row = self.query_one(f"SELECT COUNT(*) AS c FROM media{where_sql}", params)
        total = int(total_row["c"]) if total_row else 0
        offset = max(0, (page - 1) * page_size)
        rows = self.query(
            f"SELECT * FROM media{where_sql} ORDER BY {order_sql} LIMIT ? OFFSET ?",
            params + [page_size, offset],
        )
        return [self._media_row_to_dict(r) for r in rows], total

    def media_filter_counts(self, *, status: str = "", query: str = "", kind: str = "") -> dict[str, int]:
        """当前筛选条件下的任务总数与其中处于排队中/搜索中的数量（供「全选所有」展示与确认）。"""
        where_sql, params = self._media_filter_sql(status=status, query=query, kind=kind)
        row = self.query_one(
            "SELECT COUNT(*) AS total, "
            "COALESCE(SUM(CASE WHEN status IN ('pending','searching') THEN 1 ELSE 0 END), 0) AS active "
            f"FROM media{where_sql}",
            params,
        )
        return {
            "total": int(row["total"] or 0) if row else 0,
            "active": int(row["active"] or 0) if row else 0,
        }

    def cancellable_media_ids(self, *, status: str = "", query: str = "", kind: str = "") -> list[int]:
        """当前筛选条件下所有排队中/搜索中的任务 ID（按更新时间升序），供按条件批量取消使用。"""
        where_sql, params = self._media_filter_sql(status=status, query=query, kind=kind)
        cond = "status IN ('pending','searching')"
        full_where = f"{where_sql} AND {cond}" if where_sql else f" WHERE {cond}"
        rows = self.query(
            f"SELECT id FROM media{full_where} ORDER BY updated_at ASC, id ASC", params
        )
        return [int(r["id"]) for r in rows]

    def media_ids_by_filter(self, *, status: str = "", query: str = "", kind: str = "") -> list[int]:
        """当前筛选条件下的全部任务 ID（按更新时间升序），供按条件批量删除使用。"""
        where_sql, params = self._media_filter_sql(status=status, query=query, kind=kind)
        rows = self.query(
            f"SELECT id FROM media{where_sql} ORDER BY updated_at ASC, id ASC", params
        )
        return [int(r["id"]) for r in rows]

    def status_counts(self) -> dict[str, int]:
        rows = self.query("SELECT status, COUNT(*) AS c FROM media GROUP BY status")
        counts = {r["status"]: int(r["c"]) for r in rows}
        counts["all"] = sum(counts.values())
        return counts

    def iter_media_for_scan(self, directory: str) -> list[dict[str, Any]]:
        rows = self.query(
            "SELECT id, path, status, fingerprint, subtitle_path, force, error, attempts FROM media "
            "WHERE instr(path, ?) = 1",
            (directory.rstrip("/") + "/",),
        )
        return rows

    def all_media_basic(self) -> list[dict[str, Any]]:
        return self.query(
            "SELECT id, path, directory, filename, status, fingerprint, subtitle_path, force, attempts, title, is_tv, "
            "season, episode, provider, subtitle_lang, score, error, last_search_at, updated_at FROM media"
        )

    def pending_ids(self, limit: int = 500) -> list[int]:
        rows = self.query(
            "SELECT id FROM media WHERE status = 'pending' ORDER BY updated_at ASC, id ASC LIMIT ?", (limit,)
        )
        return [int(r["id"]) for r in rows]

    def delete_media(self, media_id: int) -> None:
        with self._lock:
            conn = self.connect()
            try:
                with conn:
                    conn.execute("DELETE FROM subtitles WHERE media_id = ?", (media_id,))
                    conn.execute("DELETE FROM media WHERE id = ?", (media_id,))
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # 字幕记录
    # ------------------------------------------------------------------
    def add_subtitle(self, record: dict[str, Any]) -> int:
        cols = [
            "media_id", "media_path", "file_path", "language", "provider", "provider_name",
            "release_name", "score", "format", "size", "downloaded_at", "manual",
        ]
        vals = [record.get(c) for c in cols]
        return self.execute(
            f"INSERT INTO subtitles({','.join(cols)}) VALUES({','.join('?' for _ in cols)})", vals
        )

    def list_subtitles(self, media_id: int | None = None, limit: int = 100) -> list[dict[str, Any]]:
        if media_id is not None:
            return self.query(
                "SELECT * FROM subtitles WHERE media_id = ? ORDER BY downloaded_at DESC, id DESC LIMIT ?", (media_id, limit)
            )
        return self.query("SELECT * FROM subtitles ORDER BY downloaded_at DESC LIMIT ?", (limit,))

    # ------------------------------------------------------------------
    # 事件日志
    # ------------------------------------------------------------------
    def add_event(self, level: str, category: str, message: str, detail: str = "") -> None:
        try:
            self.execute(
                "INSERT INTO events(ts, level, category, message, detail) VALUES(?,?,?,?,?)",
                (time.time(), level, category, message[:1000], (detail or "")[:4000]),
            )
        except sqlite3.Error:
            pass

    def list_events(self, limit: int = 100, level: str = "", category: str = "", since_id: int = 0) -> list[dict[str, Any]]:
        where = []
        params: list[Any] = []
        if level and level != "all":
            where.append("level = ?")
            params.append(level)
        if category and category != "all":
            where.append("category = ?")
            params.append(category)
        if since_id:
            where.append("id > ?")
            params.append(since_id)
        where_sql = (" WHERE " + " AND ".join(where)) if where else ""
        rows = self.query(
            f"SELECT * FROM events{where_sql} ORDER BY id DESC LIMIT ?", params + [limit]
        )
        return rows

    def clear_events(self) -> None:
        self.execute("DELETE FROM events")

    def prune_events(self, keep: int = 2000) -> None:
        row = self.query_one("SELECT COUNT(*) AS c FROM events")
        if row and int(row["c"]) > keep * 2:
            threshold = self.query_one("SELECT id FROM events ORDER BY id DESC LIMIT 1 OFFSET ?", (keep,))
            if threshold:
                self.execute("DELETE FROM events WHERE id <= ?", (threshold["id"],))

    # ------------------------------------------------------------------
    # 字幕库使用统计
    # ------------------------------------------------------------------
    def bump_usage(self, provider: str, field: str, amount: int = 1) -> None:
        if field not in ("searched", "downloaded", "failed"):
            return
        date = time.strftime("%Y-%m-%d")
        self.execute(
            "INSERT INTO provider_usage(provider, date, searched, downloaded, failed) VALUES(?,?,0,0,0) "
            "ON CONFLICT(provider, date) DO NOTHING",
            (provider, date),
        )
        self.execute(
            f"UPDATE provider_usage SET {field} = {field} + ? WHERE provider = ? AND date = ?",
            (amount, provider, date),
        )

    def usage_totals(self) -> dict[str, dict[str, int]]:
        rows = self.query(
            "SELECT provider, SUM(searched) AS searched, SUM(downloaded) AS downloaded, SUM(failed) AS failed "
            "FROM provider_usage GROUP BY provider"
        )
        return {r["provider"]: {k: int(r[k] or 0) for k in ("searched", "downloaded", "failed")} for r in rows}

    def downloaded_today(self) -> int:
        day_start = time.mktime(time.strptime(time.strftime("%Y-%m-%d"), "%Y-%m-%d"))
        row = self.query_one(
            "SELECT COUNT(*) AS c FROM subtitles WHERE downloaded_at >= ? AND manual = 0", (day_start,)
        )
        return int(row["c"]) if row else 0
