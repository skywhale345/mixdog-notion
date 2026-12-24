"""Cross-process shared state in ``<plugin_data_dir>/state.db`` (SQLite WAL)."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
import urllib.parse
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

SCHEMA_VERSION = "1"
GC_INTERVAL_SEC = 3600.0
GC_TIME_BUDGET_SEC = 0.05
SNAPSHOT_KEEP_PER_PAGE = 5
SNAPSHOT_KEEP_SEC = 7 * 86400
CHECKOUT_KEEP_SEC = 7 * 86400
RECEIPT_KEEP_SEC = 30 * 86400
DOWNLOAD_KEEP_SEC = 7 * 86400

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pages (
    page_id TEXT PRIMARY KEY,
    title TEXT,
    url TEXT,
    last_edited_time TEXT,
    server_date TEXT,
    rest_access TEXT,
    latest_rev TEXT,
    updated_at REAL
);
CREATE TABLE IF NOT EXISTS snapshots (
    page_id TEXT NOT NULL,
    rev TEXT NOT NULL,
    source TEXT NOT NULL,
    canonical_md TEXT NOT NULL,
    handles_json TEXT NOT NULL,
    outline_json TEXT NOT NULL,
    unknown_ids_json TEXT NOT NULL,
    truncated INTEGER NOT NULL,
    has_transcript INTEGER NOT NULL,
    char_len INTEGER NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (page_id, rev)
);
CREATE TABLE IF NOT EXISTS checkouts (
    checkout_id TEXT PRIMARY KEY,
    page_id TEXT NOT NULL,
    base_rev TEXT NOT NULL,
    file_path TEXT NOT NULL,
    created_at REAL NOT NULL,
    pushed_at REAL
);
CREATE TABLE IF NOT EXISTS receipts (
    receipt_id TEXT PRIMARY KEY,
    page_id TEXT NOT NULL,
    base_rev TEXT NOT NULL,
    after_rev TEXT NOT NULL,
    ops_summary_json TEXT NOT NULL,
    auto_merged_json TEXT NOT NULL,
    created_at REAL NOT NULL
);
"""

REST_ACCESS_VALUES = ("unknown", "read", "write", "denied")
SNAPSHOT_SOURCES = ("rest", "native")
_PAGE_FIELDS = ("title", "url", "last_edited_time", "server_date", "rest_access", "latest_rev")

_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_HEX32_RE = re.compile(r"(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])")


def normalize_page_id(raw: str) -> str:
    """32-hex / UUID / Notion URL -> lowercase 32-hex id (the last id in the path, or ``?p=`` peek id)."""
    text = (raw or "").strip().lower()
    candidates = [text]
    if "://" in text:
        parts = urllib.parse.urlsplit(text)
        peek = urllib.parse.parse_qs(parts.query).get("p")
        candidates = ([peek[-1]] if peek else []) + [parts.path]
    for candidate in candidates:
        matches = _UUID_RE.findall(candidate) or _HEX32_RE.findall(candidate)
        if matches:
            return matches[-1].replace("-", "")
    raise ValueError(f"INVALID_PAGE_ID: no 32-hex Notion page id in {raw!r}")


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _dumps(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class StateStore:
    def __init__(self, data_dir: os.PathLike | str):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "state.db"
        self.checkouts_dir = self.data_dir / "checkouts"
        self.downloads_dir = self.data_dir / "downloads"
        self.locks_dir = self.data_dir / "locks"
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript("BEGIN IMMEDIATE;" + _SCHEMA + "COMMIT;")
            self._conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)", (SCHEMA_VERSION,))

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "StateStore":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    # --- meta ---------------------------------------------------------------------

    def get_meta(self, key: str, default: Optional[str] = None) -> Optional[str]:
        rows = self._query("SELECT value FROM meta WHERE key = ?", (key,))
        return rows[0]["value"] if rows else default

    def set_meta(self, key: str, value: Any) -> None:
        with self._tx() as conn:
            conn.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                         (key, str(value)))

    def get_blocked_until(self) -> float:
        value = self.get_meta("blocked_until")
        return float(value) if value else 0.0

    def bump_blocked_until(self, until: float) -> float:
        """Atomically set ``blocked_until = max(existing, until)``; returns the stored value."""
        with self._tx() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = 'blocked_until'").fetchone()
            current = float(row["value"]) if row else 0.0
            new = max(current, float(until))
            if new != current or row is None:
                conn.execute("INSERT INTO meta(key, value) VALUES ('blocked_until', ?) "
                             "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (repr(new),))
            return new

    # --- pages ----------------------------------------------------------------------

    def upsert_page(self, page_id: str, **fields: Any) -> dict:
        """Insert or update a page row; only the given fields (from ``_PAGE_FIELDS``) change."""
        unknown = set(fields) - set(_PAGE_FIELDS)
        if unknown:
            raise ValueError(f"unknown page fields: {sorted(unknown)}")
        if "rest_access" in fields and fields["rest_access"] not in REST_ACCESS_VALUES:
            raise ValueError(f"rest_access must be one of {REST_ACCESS_VALUES}")
        pid = normalize_page_id(page_id)
        now = time.time()
        with self._tx() as conn:
            conn.execute("INSERT OR IGNORE INTO pages(page_id, rest_access, updated_at) VALUES (?, 'unknown', ?)",
                         (pid, now))
            assignments = ", ".join(f"{name} = ?" for name in fields)
            conn.execute(f"UPDATE pages SET {assignments + ', ' if assignments else ''}updated_at = ? WHERE page_id = ?",
                         (*fields.values(), now, pid))
        return self.get_page(pid)

    def get_page(self, page_id: str) -> Optional[dict]:
        rows = self._query("SELECT * FROM pages WHERE page_id = ?", (normalize_page_id(page_id),))
        return dict(rows[0]) if rows else None

    def find_pages_by_title(self, query: str, limit: int = 20) -> list[dict]:
        """Exact (case-insensitive) title matches if any, else substring matches; newest first."""
        needle = query.strip().casefold()
        if not needle:
            return []
        rows = [dict(r) for r in self._query(
            "SELECT * FROM pages WHERE title IS NOT NULL ORDER BY updated_at DESC")]
        exact = [r for r in rows if r["title"].strip().casefold() == needle]
        return (exact or [r for r in rows if needle in r["title"].casefold()])[:limit]

    # --- snapshots --------------------------------------------------------------------

    def put_snapshot(self, page_id: str, rev: str, source: str, canonical_md: str, *, handles: Any = None,
                     outline: Any = None, unknown_ids: Any = None, truncated: bool = False,
                     has_transcript: bool = False, char_len: Optional[int] = None,
                     created_at: Optional[float] = None) -> str:
        """Store a snapshot; returns the source of the row now stored.

        ``rest`` upgrades an existing ``native`` row; a later ``native`` never overwrites ``rest``
        (its ``handles_json`` carries fresh S3 URLs).
        """
        if source not in SNAPSHOT_SOURCES:
            raise ValueError(f"source must be one of {SNAPSHOT_SOURCES}")
        pid = normalize_page_id(page_id)
        values = (
            pid, rev, source, canonical_md,
            _dumps(handles if handles is not None else {}),
            _dumps(outline if outline is not None else []),
            _dumps(unknown_ids if unknown_ids is not None else []),
            int(bool(truncated)), int(bool(has_transcript)),
            utf16_len(canonical_md) if char_len is None else int(char_len),
            time.time() if created_at is None else float(created_at),
        )
        with self._tx() as conn:
            row = conn.execute("SELECT source FROM snapshots WHERE page_id = ? AND rev = ?", (pid, rev)).fetchone()
            if row is not None and row["source"] == "rest" and source == "native":
                return "rest"
            conn.execute(
                "INSERT OR REPLACE INTO snapshots(page_id, rev, source, canonical_md, handles_json, outline_json, "
                "unknown_ids_json, truncated, has_transcript, char_len, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                values)
        return source

    @staticmethod
    def _snapshot_dict(row: sqlite3.Row) -> dict:
        snap = dict(row)
        snap["handles"] = json.loads(snap["handles_json"])
        snap["outline"] = json.loads(snap["outline_json"])
        snap["unknown_ids"] = json.loads(snap["unknown_ids_json"])
        snap["truncated"] = bool(snap["truncated"])
        snap["has_transcript"] = bool(snap["has_transcript"])
        return snap

    def get_snapshot(self, page_id: str, rev: str) -> Optional[dict]:
        rows = self._query("SELECT * FROM snapshots WHERE page_id = ? AND rev = ?", (normalize_page_id(page_id), rev))
        return self._snapshot_dict(rows[0]) if rows else None

    def get_latest_snapshot(self, page_id: str) -> Optional[dict]:
        """Snapshot at ``pages.latest_rev`` if present, else the most recently stored one."""
        pid = normalize_page_id(page_id)
        page = self.get_page(pid)
        if page and page["latest_rev"]:
            snap = self.get_snapshot(pid, page["latest_rev"])
            if snap:
                return snap
        rows = self._query("SELECT * FROM snapshots WHERE page_id = ? ORDER BY created_at DESC LIMIT 1", (pid,))
        return self._snapshot_dict(rows[0]) if rows else None

    def list_snapshot_revs(self, page_id: str) -> list[str]:
        rows = self._query("SELECT rev FROM snapshots WHERE page_id = ? ORDER BY created_at DESC",
                           (normalize_page_id(page_id),))
        return [r["rev"] for r in rows]

    # --- checkouts ------------------------------------------------------------------------

    def add_checkout(self, checkout_id: str, page_id: str, base_rev: str, file_path: os.PathLike | str,
                     created_at: Optional[float] = None) -> None:
        with self._tx() as conn:
            conn.execute("INSERT INTO checkouts(checkout_id, page_id, base_rev, file_path, created_at, pushed_at) "
                         "VALUES (?, ?, ?, ?, ?, NULL)",
                         (checkout_id, normalize_page_id(page_id), base_rev, str(file_path),
                          time.time() if created_at is None else float(created_at)))

    def get_checkout(self, checkout_id: str) -> Optional[dict]:
        rows = self._query("SELECT * FROM checkouts WHERE checkout_id = ?", (checkout_id,))
        return dict(rows[0]) if rows else None

    def mark_checkout_pushed(self, checkout_id: str, pushed_at: Optional[float] = None) -> None:
        with self._tx() as conn:
            conn.execute("UPDATE checkouts SET pushed_at = ? WHERE checkout_id = ?",
                         (time.time() if pushed_at is None else float(pushed_at), checkout_id))

    def list_unpushed_checkouts(self, page_id: Optional[str] = None) -> list[dict]:
        if page_id is None:
            rows = self._query("SELECT * FROM checkouts WHERE pushed_at IS NULL ORDER BY created_at")
        else:
            rows = self._query("SELECT * FROM checkouts WHERE pushed_at IS NULL AND page_id = ? ORDER BY created_at",
                               (normalize_page_id(page_id),))
        return [dict(r) for r in rows]

    # --- receipts ---------------------------------------------------------------------------

    def add_receipt(self, receipt_id: str, page_id: str, base_rev: str, after_rev: str, ops_summary: Any,
                    auto_merged: Any, created_at: Optional[float] = None) -> None:
        with self._tx() as conn:
            conn.execute("INSERT INTO receipts(receipt_id, page_id, base_rev, after_rev, ops_summary_json, "
                         "auto_merged_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (receipt_id, normalize_page_id(page_id), base_rev, after_rev, _dumps(ops_summary),
                          _dumps(auto_merged), time.time() if created_at is None else float(created_at)))

    def get_receipt(self, receipt_id: str) -> Optional[dict]:
        rows = self._query("SELECT * FROM receipts WHERE receipt_id = ?", (receipt_id,))
        if not rows:
            return None
        receipt = dict(rows[0])
        receipt["ops_summary"] = json.loads(receipt["ops_summary_json"])
        receipt["auto_merged"] = json.loads(receipt["auto_merged_json"])
        return receipt

    # --- lazy GC ------------------------------------------------------------------------------

    def maybe_gc(self, now: Optional[float] = None, force: bool = False) -> bool:
        """Run GC if the last run is older than ``GC_INTERVAL_SEC`` (claimed atomically across processes)."""
        now = time.time() if now is None else now
        with self._tx() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = 'last_gc_at'").fetchone()
            if not force and row is not None and now - float(row["value"]) <= GC_INTERVAL_SEC:
                return False
            conn.execute("INSERT INTO meta(key, value) VALUES ('last_gc_at', ?) "
                         "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (repr(now),))
        self._gc(now)
        return True

    def _gc(self, now: float) -> None:
        deadline = time.monotonic() + GC_TIME_BUDGET_SEC
        with self._tx() as conn:
            conn.execute(
                """
                DELETE FROM snapshots WHERE rowid IN (
                    SELECT s.rowid FROM (
                        SELECT rowid, page_id, rev, created_at,
                               ROW_NUMBER() OVER (PARTITION BY page_id ORDER BY created_at DESC) AS rn
                        FROM snapshots
                    ) AS s
                    WHERE s.rn > ? AND s.created_at < ?
                      AND NOT EXISTS (
                          SELECT 1 FROM checkouts c
                          WHERE c.pushed_at IS NULL AND c.page_id = s.page_id AND c.base_rev = s.rev
                      )
                )
                """,
                (SNAPSHOT_KEEP_PER_PAGE, now - SNAPSHOT_KEEP_SEC))
            conn.execute("DELETE FROM receipts WHERE created_at < ?", (now - RECEIPT_KEEP_SEC,))
        stale = self._query("SELECT checkout_id, file_path FROM checkouts WHERE pushed_at IS NOT NULL AND pushed_at < ?",
                            (now - CHECKOUT_KEEP_SEC,))
        checkouts_root = self.checkouts_dir.resolve()
        for row in stale:
            if time.monotonic() > deadline:
                break  # remaining rows are picked up by the next GC run
            path = Path(row["file_path"])
            try:
                if path.resolve().is_relative_to(checkouts_root):
                    path.unlink(missing_ok=True)
            except OSError:
                continue
            with self._tx() as conn:
                conn.execute("DELETE FROM checkouts WHERE checkout_id = ?", (row["checkout_id"],))
        self._gc_downloads(now - DOWNLOAD_KEEP_SEC, deadline)

    def _gc_downloads(self, cutoff: float, deadline: float) -> None:
        for folder, _, names in os.walk(self.downloads_dir, topdown=False):
            for name in names:
                if time.monotonic() > deadline:
                    return
                path = os.path.join(folder, name)
                try:
                    if os.stat(path).st_mtime < cutoff:
                        os.unlink(path)
                except OSError:
                    continue
            if Path(folder) != self.downloads_dir:
                try:
                    os.rmdir(folder)
                except OSError:
                    pass  # still holds files
