"""``notion_read`` / ``notion_edit`` / ``notion_create`` / ``notion_file`` orchestration over the core modules."""

from __future__ import annotations

import inspect
import os
import re
import urllib.parse
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from .auth import TokenError, format_auth_error, format_not_found_error, redact_secrets, summarize_identity
from .client import NotionAPIError, NotionNotFoundError, PatchUncertainError, WriteUncertainError
from .compiler import CompileError, compile_patches, materialize_step
from .handles import (
    HANDLE_RE,
    FileRef,
    UnknownHandleError,
    canonicalize_markdown,
    is_signed_url,
    normalize_newlines,
    parse_file_url,
    redact_signed_urls,
    sanitize_name,
)
from .lint import LintError, ensure_clean
from .locks import LockTimeoutError, PageLock
from .merge import OpError, apply_ops, diff_blocks, three_way_merge
from .parser import (
    MAX_OUTPUT_UTF16,
    AtError,
    format_lines,
    format_outline,
    paginate_utf16,
    parse_markdown,
    search_in_doc,
    slice_at,
    truncate_utf16,
    utf16_len,
)
from .store import normalize_page_id

INLINE_MAX_UTF16 = 24_000
PREVIEW_CHARS = 2_000
BATCH_MAX = 5
LOCK_TIMEOUT_SEC = 30.0
# last_edited_time is truncated to the minute (T4): a snapshot is provably current only when it was
# fetched after that minute closed (+2s clock margin) and last_edited_time has not moved since.
CACHE_MARGIN = timedelta(seconds=62)
FULL_TAIL_RESERVE = 160
CONFLICT_TEXT_MAX = 4_000

CHECKOUT_HEADER_RE = re.compile(
    r"<!-- mixdog-notion checkout_id=([0-9a-f]+) page=([0-9a-f]{32}) base_rev=([0-9a-f]{12}) -->")
_CURSOR_RE = re.compile(r"([0-9a-f]{12})\.(\d+)")
_DB_ERROR_RE = re.compile(r"database|data[_ ]?source", re.IGNORECASE)
DB_PARENT_MESSAGE = ("DB_PARENT_USE_NATIVE: parent is a database/data source; create rows with "
                     "mcp__notion__notion-create-pages.")

FILE_BLOCK_TYPES = ("embed", "file", "image", "pdf", "audio", "video")
UPLOAD_MAX_BYTES = 20 * 1024 * 1024
UPLOAD_NAME_MAX_BYTES = 900
APPEND_MAX_CHILDREN = 100
LOCAL_NAME_MAX = 120
# Notion's 429 window lasts up to 60 s; giving up earlier would leave a batch half applied.
ROLLBACK_COOLDOWN_WAIT_SEC = 65.0
DOWNLOAD_TRUNCATED_MARKER = "\n[truncated: attachment list exceeded the 45,000-char output ceiling]"
DEFAULT_CONTENT_TYPE = "application/octet-stream"
# Never fall back to mimetypes: it reads the Windows registry, where Office or editors remap types.
# Unlisted extensions are sent as octet-stream and Notion resolves them from the file name.
CONTENT_TYPES = {
    ".html": "text/html", ".htm": "text/html", ".pdf": "application/pdf",
    ".md": "text/markdown", ".markdown": "text/markdown", ".txt": "text/plain", ".csv": "text/csv",
    ".tsv": "text/tab-separated-values", ".json": "application/json", ".xml": "application/xml",
    ".css": "text/css", ".yaml": "text/yaml", ".yml": "text/yaml", ".zip": "application/zip",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp",
    ".svg": "image/svg+xml", ".bmp": "image/bmp", ".tif": "image/tiff", ".tiff": "image/tiff",
    ".heic": "image/heic", ".ico": "image/vnd.microsoft.icon", ".avif": "image/avif", ".apng": "image/apng",
    ".mp3": "audio/mpeg", ".mpga": "audio/mpeg", ".wav": "audio/wav", ".ogg": "audio/ogg", ".oga": "audio/ogg",
    ".opus": "audio/ogg", ".m4a": "audio/mp4", ".m4b": "audio/mp4", ".aac": "audio/aac", ".adts": "audio/aac",
    ".flac": "audio/x-flac", ".weba": "audio/webm", ".mid": "audio/midi", ".midi": "audio/midi",
    ".wma": "audio/x-ms-wma",
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime", ".qt": "video/quicktime",
    ".webm": "video/webm", ".avi": "video/x-msvideo", ".mpeg": "video/mpeg", ".ogv": "video/ogg",
    ".flv": "video/x-flv", ".f4v": "video/x-f4v", ".wmv": "video/x-ms-wmv", ".asf": "video/x-ms-asf",
    ".amv": "video/x-amv", ".3gp": "video/3gpp", ".3g2": "video/3g2",
    ".mkv": DEFAULT_CONTENT_TYPE,  # a video, but Notion's MIME list has no video/x-matroska
}
_BLOCK_ID_RE = re.compile(r"[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
_LOCAL_NAME_BAD_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]+')
_RESERVED_NAME_RE = re.compile(r"(?:con|prn|aux|nul|com[0-9]|lpt[0-9])\s*(?:\..*)?", re.IGNORECASE)
_UPLOAD_NAME_BAD_RE = re.compile(r"[/\\\x00-\x1f\x7f]")


class ToolError(Exception):
    """Expected tool failure; the message starts with an UPPER_CASE code."""


class _UnidentifiedBlocksError(ToolError):
    """Blocks were inserted but the response does not say which ones."""


class _RaceError(Exception):
    def __init__(self, reason: str, rev: str, patches: int = 0, updates: int = 0):
        super().__init__(reason)
        self.reason = reason
        self.rev = rev
        self.patches = patches
        self.updates = updates


EXPECTED_ERRORS = (ToolError, NotionAPIError, TokenError, LintError, OpError, AtError, CompileError,
                   LockTimeoutError, UnknownHandleError)


def finalize_output(text: str) -> str:
    """Redact credentials and enforce the hard output ceiling."""
    return truncate_utf16(redact_secrets(redact_signed_urls(text)), MAX_OUTPUT_UTF16)


def parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def page_title(page: Any) -> Optional[str]:
    if not isinstance(page, dict):
        return None
    for prop in (page.get("properties") or {}).values():
        if isinstance(prop, dict) and prop.get("type") == "title":
            return "".join(
                part.get("plain_text") or (part.get("text") or {}).get("content") or ""
                for part in prop.get("title") or [] if isinstance(part, dict))
    return None


_TSV_WS_RE = re.compile(r"[\r\n\t]+")


def _heading_text(rich_text: Any) -> str:
    if not isinstance(rich_text, list):
        return ""
    raw = "".join(
        part.get("plain_text") or (part.get("text").get("content") if isinstance(part.get("text"), dict) else None) or ""
        for part in rich_text if isinstance(part, dict))
    return _TSV_WS_RE.sub(" ", raw)


def save_snapshot(store, page_id: str, canon, source: str, *, unknown_ids=(), truncated: bool = False) -> str:
    """Store a canonicalized page (``handles.CanonicalResult``) as a snapshot row."""
    doc = parse_markdown(canon.canonical_md)
    outline = [{"id": s.id, "title": s.title, "lines": [s.start_line, s.end_line]} for s in doc.sections]
    return store.put_snapshot(page_id, canon.rev, source, canon.canonical_md, handles=canon.handles,
                              outline=outline, unknown_ids=list(unknown_ids), truncated=truncated,
                              has_transcript=canon.has_transcript)


def _lines_label(doc) -> str:
    n = doc.line_count
    return f"1-{n}/{n}" if n else "0/0"


_RACE_MSG_RE = re.compile(r"no matches found|multiple matches|matched more than once|base old_str", re.IGNORECASE)


def _is_race(exc: NotionAPIError) -> bool:
    return exc.status == 409 or (exc.status == 400 and bool(_RACE_MSG_RE.search(str(exc))))


def _looks_like_database(ref: str) -> bool:
    text = ref.strip()
    if text.lower().startswith("collection://"):
        return True
    if "://" in text:
        return "v" in urllib.parse.parse_qs(urllib.parse.urlsplit(text).query)
    return False


def _bare_id(value: Any) -> str:
    return str(value or "").replace("-", "").lower()


def _dashed_id(value: str) -> str:
    return str(uuid.UUID(value))


def _content_type(name: str) -> str:
    return CONTENT_TYPES.get(Path(name).suffix.lower(), DEFAULT_CONTENT_TYPE)


def _infer_block_type(name: str) -> str:
    if Path(name).suffix.lower() == ".mkv":
        return "video"
    known = _content_type(name)
    if known == "text/html":
        return "embed"
    if known == "application/pdf":
        return "pdf"
    family = known.split("/", 1)[0]
    return family if family in ("image", "audio", "video") else "file"


def _local_name(name: str) -> str:
    """A single safe Windows path component for a remote file name."""
    cleaned = _LOCAL_NAME_BAD_RE.sub("_", name).strip().rstrip(" .") or "file"
    if len(cleaned) > LOCAL_NAME_MAX:
        ext = Path(cleaned).suffix[:20]
        cleaned = cleaned[:LOCAL_NAME_MAX - len(ext)].rstrip(" .") + ext
    return f"_{cleaned}" if _RESERVED_NAME_RE.fullmatch(cleaned) else cleaned


def _handle_key(handle: str) -> str:
    return HANDLE_RE.fullmatch(handle).group(1)


def _block_media(block: dict) -> tuple[Optional[str], bool]:
    """(url, hosted by Notion) of a file-backed block; embeds expose hosted files as a plain signed ``url``."""
    body = block.get(block.get("type")) or {}
    hosted = body.get("file")
    if isinstance(hosted, dict) and hosted.get("url"):
        return hosted["url"], True
    url = body.get("url") or (body.get("external") or {}).get("url")
    return url, block.get("type") == "embed" and bool(url) and is_signed_url(url)


def _hosted_ref(url: str, block_id: str) -> Optional[FileRef]:
    """File reference for a block API URL, which lacks the ``#notion_record`` part that keys Markdown handles."""
    parts = urllib.parse.urlsplit(url)
    if not parts.fragment:
        space_id = parts.path.lstrip("/").split("/", 1)[0]
        url = f"{url}#notion_record=block.{_dashed_id(block_id)}.{space_id}"
    return parse_file_url(url)


def _write_uncertain(exc: Exception) -> bool:
    return isinstance(exc, WriteUncertainError) or (getattr(exc, "status", None) or 0) >= 500


def _listing(handles) -> str:
    return "\n".join(handles) if handles else "(none)"


@dataclass
class _LocalFile:
    path: Path
    name: str
    size: int
    content_type: str
    target: Optional[str] = None
    block_type: str = "file"
    position: str = "end"
    upload_id: str = ""
    media_type: str = "file"

    def require_compatible(self, block_type: str) -> None:
        if block_type not in ("embed", "file", self.media_type):
            raise ToolError(f"INVALID_ARGS: {self.name} ({self.content_type}) is not compatible with block type "
                            f"{block_type}")

    def read(self) -> bytes:
        try:
            content = self.path.read_bytes()
        except OSError as exc:
            raise ToolError(f"FILE_READ_ERROR: cannot read {self.path} ({exc})") from None
        if len(content) != self.size:
            raise ToolError(f"FILE_READ_ERROR: {self.path} changed while it was being uploaded")
        return content


@dataclass
class _Replacement:
    file: _LocalFile
    block_id: str
    handle: str
    block_type: str
    url: Optional[str]
    hosted: bool
    label: Optional[str] = None
    backup: Optional[bytes] = None

    @property
    def old_name(self) -> str:
        return urllib.parse.unquote(urllib.parse.urlsplit(self.url or "").path.rsplit("/", 1)[-1]) or "file"

    def payload(self, upload_id: str, name: str) -> dict:
        # PATCH /v1/blocks/{id} rejects an inner "type" key and preserves omitted captions.
        body: dict[str, Any] = {"file_upload": {"id": upload_id}}
        if self.block_type == "file":
            body["name"] = name
        return {self.block_type: body}

    def external_payload(self) -> dict:
        if self.block_type == "embed":
            return {"embed": {"url": self.url}}
        body: dict[str, Any] = {"external": {"url": self.url}}
        if self.label:
            body["name"] = self.label
        return {self.block_type: body}

@dataclass
class _PushResult:
    snapshot: dict
    status: str
    auto_merged: list[str] = field(default_factory=list)
    patches: int = 0
    updates: int = 0
    retried: bool = False


class NotionTools:
    def __init__(self, client, store, token_manager=None, plugin_root=None):
        self.client = client
        self.store = store
        self.token_manager = token_manager
        self.plugin_root = plugin_root
        self._identity_checked = False
        self._bot = None

    # ------------------------------------------------------------------ dispatch

    def call(self, name: str, arguments: Optional[dict] = None) -> tuple[str, bool]:
        """Run one tool; returns (redacted bounded text, is_error)."""
        handler = {"notion_read": self.notion_read, "notion_edit": self.notion_edit,
                   "notion_create": self.notion_create, "notion_file": self.notion_file}.get(name)
        if handler is None:
            return f"UNKNOWN_TOOL: {name}", True
        args = {} if arguments is None else arguments
        if not isinstance(args, dict):
            return "INVALID_ARGS: arguments must be an object", True
        try:
            inspect.signature(handler).bind(**args)
        except TypeError as exc:
            return f"INVALID_ARGS: {exc}", True
        try:
            return finalize_output(handler(**args)), False
        except EXPECTED_ERRORS as exc:
            return finalize_output(self._describe(exc)), True

    def _describe(self, exc: BaseException) -> str:
        if isinstance(exc, UnknownHandleError):
            return (f"UNKNOWN_HANDLE: {', '.join(exc.handles)} is not in the latest remote page; "
                    "re-read the page and retry.")
        if isinstance(exc, TokenError):
            return format_auth_error(getattr(self.token_manager, "source", None), self.plugin_root)
        return str(exc)

    # ------------------------------------------------------------------ shared helpers

    def _bot_name(self) -> Optional[str]:
        if not self._identity_checked:
            self._identity_checked = True
            try:
                ident = summarize_identity(self.client.get_me().data or {})
                self._bot = ident["name"] if ident["type"] == "bot" else None
            except NotionAPIError:
                self._bot = None
        return self._bot

    def _page_call(self, page_id: str, fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except NotionNotFoundError:
            self.store.upsert_page(page_id, rest_access="denied")
            raise ToolError(format_not_found_error(page_id, self._bot_name())) from None

    def _resolve_page(self, page: Any) -> str:
        if not isinstance(page, str) or not page.strip():
            raise ToolError("INVALID_PAGE_ID: page must be a non-empty string")
        text = page.strip()
        if text[:6].lower() == "title:":
            query = text[6:].strip()
            matches = self.store.find_pages_by_title(query)
            if len(matches) == 1:
                return matches[0]["page_id"]
            if not matches:
                raise ToolError(f"TITLE_NOT_FOUND: no cached page titled {query!r}; find it with "
                                "mcp__notion__notion-search and pass its ID or URL.")
            listing = "\n".join(f"{m['page_id']}  {m['title']}" for m in matches)
            raise ToolError(f"AMBIGUOUS_TITLE: {query!r} matches {len(matches)} pages; pass one ID:\n{listing}")
        try:
            return normalize_page_id(text)
        except ValueError as exc:
            raise ToolError(str(exc)) from None

    def _save_rest(self, page_id: str, data: Any, *, last_edited_time: Optional[str] = None,
                   server_date: Optional[datetime] = None, access: Optional[str] = None) -> dict:
        data = data if isinstance(data, dict) else {}
        markdown = data.get("markdown")
        if not isinstance(markdown, str):
            raise ToolError("UNEXPECTED_RESPONSE: Notion returned no markdown; re-read the page with "
                            "notion_read before retrying.")
        canon = canonicalize_markdown(markdown)
        save_snapshot(self.store, page_id, canon, "rest", unknown_ids=data.get("unknown_block_ids") or [],
                      truncated=bool(data.get("truncated")))
        if access is None:
            row = self.store.get_page(page_id)
            access = "write" if row and row["rest_access"] == "write" else "read"
        self.store.upsert_page(page_id, latest_rev=canon.rev, last_edited_time=last_edited_time,
                               server_date=server_date.isoformat() if server_date else None, rest_access=access)
        return self.store.get_snapshot(page_id, canon.rev)

    def _fetch_remote(self, page_id: str, *, access: Optional[str] = None) -> dict:
        resp = self._page_call(page_id, self.client.get_page_markdown, page_id)
        return self._save_rest(page_id, resp.data, access=access)

    def _cached_snapshot(self, page_id: str, rev: str) -> dict:
        snap = self.store.get_snapshot(page_id, rev)
        if snap is None:
            raise ToolError(f"REV_NOT_FOUND: rev {rev} of page {page_id} is not cached; call "
                            f"notion_read(page='{page_id}') for the current rev.")
        return snap

    def _current_snapshot(self, page_id: str, *, use_cache: bool = True) -> dict:
        cached = self.store.get_latest_snapshot(page_id)
        row = self.store.get_page(page_id)
        meta = self._page_call(page_id, self.client.get_page, page_id)
        data = meta.data if isinstance(meta.data, dict) else {}
        let = data.get("last_edited_time")
        fields = {k: v for k, v in (("title", page_title(data)), ("url", data.get("url"))) if v}
        if fields:
            self.store.upsert_page(page_id, **fields)
        if (use_cache and cached and cached["source"] == "rest" and row and row["latest_rev"] == cached["rev"]
                and self._cache_fresh(row, let, meta.date)):
            return cached
        resp = self._page_call(page_id, self.client.get_page_markdown, page_id)
        snap = self._save_rest(page_id, resp.data, last_edited_time=let, server_date=resp.date)
        self.store.maybe_gc()
        return snap

    @staticmethod
    def _cache_fresh(row: dict, let: Optional[str], date: Optional[datetime]) -> bool:
        edited, fetched = parse_iso(let), parse_iso(row["server_date"])
        if edited is None or date is None or fetched is None or row["last_edited_time"] != let:
            return False
        threshold = edited + CACHE_MARGIN
        return date >= threshold and fetched >= threshold

    def _header(self, page_id: str, snap: dict, lines_label: str, extra=()) -> str:
        row = self.store.get_page(page_id) or {}
        parts = [f"page: {page_id}", f"title: {row.get('title') or '-'}", f"rev: {snap['rev']}",
                 f"lines: {lines_label}"]
        if snap["source"] == "native":
            parts.append("source: native")
        if snap["truncated"]:
            parts.append("truncated: true")
        if row.get("last_edited_time"):
            parts.append(f"edited: {row['last_edited_time']}")
        parts.extend(extra)
        return " | ".join(parts) + "\n---\n"

    @staticmethod
    def _fit(head: str, body: str, budget: int, tail: str = "", marker: Optional[str] = None) -> str:
        room = budget - utf16_len(head) - utf16_len(tail)
        if utf16_len(body) > room:
            note = marker or "\n[truncated: narrow the read with at='<section>' or at='a-b' lines, or use full=true]"
            body = truncate_utf16(body, max(0, room - utf16_len(note))) + note
        return head + body + tail

    # ------------------------------------------------------------------ notion_read

    def notion_read(self, page, rev=None, at=None, find=None, since=None, full=False, cursor=None,
                    lines=False, file=False, headings=False) -> str:
        modes = [name for name, on in (("at", at), ("find", find), ("since", since), ("full", full or cursor),
                                       ("file", file), ("headings", headings)) if on]
        if len(modes) > 1:
            raise ToolError(f"INVALID_ARGS: use only one of at/find/since/full/file/headings (got {', '.join(modes)})")
        if headings and (rev or lines):
            raise ToolError("INVALID_ARGS: headings cannot be combined with rev or lines")
        if isinstance(page, list):
            if not 1 <= len(page) <= BATCH_MAX:
                raise ToolError(f"INVALID_ARGS: a page list holds 1-{BATCH_MAX} pages")
            if rev or at or since or full or cursor or file or headings:
                raise ToolError("INVALID_ARGS: page lists support only find and lines; read pages one by one "
                                "for rev/at/since/full/cursor/file/headings")
            sep = "\n\n"
            budget = (MAX_OUTPUT_UTF16 - utf16_len(sep) * (len(page) - 1)) // len(page)
            parts = []
            for item in page:
                try:
                    parts.append(self._read_one(item, budget, find=find, lines=lines))
                except EXPECTED_ERRORS as exc:
                    parts.append(truncate_utf16(f"page: {item}\n---\n{self._describe(exc)}", budget))
            return sep.join(parts)
        return self._read_one(page, MAX_OUTPUT_UTF16, rev=rev, at=at, find=find, since=since, full=full,
                              cursor=cursor, lines=lines, file=file, headings=headings)

    def _read_one(self, page, budget: int, *, rev=None, at=None, find=None, since=None, full=False,
                  cursor=None, lines=False, file=False, headings=False) -> str:
        page_id = self._resolve_page(page)
        if headings:
            return self._read_headings(page_id, budget)
        offset = 0
        if cursor:
            m = _CURSOR_RE.fullmatch(str(cursor).strip())
            if not m:
                raise ToolError("INVALID_CURSOR: pass the cursor exactly as returned by a previous read")
            if rev and rev != m.group(1):
                raise ToolError(f"INVALID_ARGS: cursor is pinned to rev {m.group(1)}, not {rev}")
            rev, offset, full = m.group(1), int(m.group(2)), True
        snap = self._cached_snapshot(page_id, rev) if rev else self._current_snapshot(page_id)
        if file:
            return self._checkout(page_id, snap)
        doc = parse_markdown(snap["canonical_md"])
        if since:
            old = self._cached_snapshot(page_id, since)
            body = ("(no changes)" if old["rev"] == snap["rev"]
                    else diff_blocks(old["canonical_md"], snap["canonical_md"]))
            return self._fit(self._header(page_id, snap, _lines_label(doc), [f"since: {since}"]), body, budget)
        if at:
            return self._read_at(page_id, snap, doc, at, lines, budget)
        if find:
            head = self._header(page_id, snap, _lines_label(doc), [f"find: {find}"])
            return self._fit(head, search_in_doc(doc, find), budget)
        if full:
            return self._read_full(page_id, snap, doc, offset, lines, budget)
        return self._read_default(page_id, snap, doc, lines, budget)

    def _read_default(self, page_id: str, snap: dict, doc, lines: bool, budget: int) -> str:
        if snap["char_len"] <= INLINE_MAX_UTF16:
            unknown = snap["unknown_ids"]
            tail = ("\nunknown blocks (read with at=uN): " + ", ".join(f"u{n}={b}" for n, b in enumerate(unknown, 1))
                    if unknown else "")
            head = self._header(page_id, snap, _lines_label(doc))
            body = format_lines(snap["canonical_md"]) if lines else snap["canonical_md"]
            if utf16_len(head) + utf16_len(body) + utf16_len(tail) <= budget:
                return head + body + tail
        head = self._header(page_id, snap, _lines_label(doc), ["mode: outline"])
        guide = (f"Use notion_read(page='{page_id}', rev='{snap['rev']}', at='<section|a-b>') to read sections, "
                 "or full=true for the whole body.\n")
        outline = format_outline(doc, snap["unknown_ids"], preview_chars=PREVIEW_CHARS)
        return head + guide + truncate_utf16(outline, max(0, budget - utf16_len(head) - utf16_len(guide)))

    def _read_at(self, page_id: str, snap: dict, doc, at: str, lines: bool, budget: int) -> str:
        sl = slice_at(doc, at)
        if sl.kind == "unknown":
            return self._read_unknown(page_id, snap, sl.unknown_index, budget)
        head = self._header(page_id, snap, f"{sl.start_line}-{sl.end_line}/{doc.line_count}", [f"at: {sl.label}"])
        return self._fit(head, format_lines(sl.text, sl.start_line) if lines else sl.text, budget)

    def _read_unknown(self, page_id: str, snap: dict, index: int, budget: int) -> str:
        ids = snap["unknown_ids"]
        if not 1 <= index <= len(ids):
            raise ToolError(f"AT_NOT_FOUND: u{index} is not in rev {snap['rev']} ({len(ids)} unknown blocks)")
        block_id = ids[index - 1]
        try:
            resp = self.client.get_page_markdown(block_id)
        except NotionNotFoundError:
            raise ToolError(f"UNKNOWN_BLOCK_UNAVAILABLE: block {block_id} (u{index}) is not accessible via REST "
                            "(404); read it with mcp__notion__notion-fetch.") from None
        except ValueError as exc:
            raise ToolError(str(exc)) from None
        markdown = resp.data.get("markdown") if isinstance(resp.data, dict) else None
        body = canonicalize_markdown(markdown or "").canonical_md
        head = f"page: {page_id} | rev: {snap['rev']} | at: u{index} | block: {block_id}\n---\n"
        return self._fit(head, body, budget)

    def _read_full(self, page_id: str, snap: dict, doc, offset: int, lines: bool, budget: int) -> str:
        md, n = snap["canonical_md"], doc.line_count
        probe = self._header(page_id, snap, f"{n}-{n}/{n}")
        room = budget - utf16_len(probe) - FULL_TAIL_RESERVE
        limit = room
        while True:
            chunk = paginate_utf16(md, offset, limit)
            start_line = md.count("\n", 0, chunk.start) + 1
            body = format_lines(chunk.text, start_line) if lines else chunk.text
            over = utf16_len(body) - room
            if over <= 0:
                break
            limit -= over
        end_line = start_line + chunk.text.count("\n") - (1 if chunk.text.endswith("\n") else 0)
        label = f"{start_line}-{end_line}/{n}" if chunk.text else f"0/{n}"
        if chunk.next_cursor is not None:
            tail = f"\n--- next: notion_read(page='{page_id}', cursor='{snap['rev']}.{chunk.next_cursor}')"
        else:
            tail = "\n--- end of page"
        return self._header(page_id, snap, label) + body + tail

    def _checkout(self, page_id: str, snap: dict) -> str:
        checkout_id = uuid.uuid4().hex[:16]
        self.store.checkouts_dir.mkdir(parents=True, exist_ok=True)
        path = (self.store.checkouts_dir / f"{checkout_id}.md").resolve()
        header = f"<!-- mixdog-notion checkout_id={checkout_id} page={page_id} base_rev={snap['rev']} -->"
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(header + "\n" + snap["canonical_md"])
        self.store.add_checkout(checkout_id, page_id, snap["rev"], path)
        return (f"CHECKOUT page: {page_id} | rev: {snap['rev']} | checkout_id: {checkout_id}\n"
                f"file: {path}\n"
                "Edit the body below the header line, then push with "
                f"notion_edit(page='{page_id}', file='{path}').")

    def _read_headings(self, page_id: str, budget: int) -> str:
        headings: list[str] = []
        visited: set[str] = {page_id}

        def walk(block_id: str) -> None:
            cursor: Optional[str] = None
            while True:
                if block_id == page_id:
                    resp = self._page_call(page_id, self.client.get_block_children, block_id, start_cursor=cursor)
                else:
                    resp = self.client.get_block_children(block_id, start_cursor=cursor)
                data = resp.data if isinstance(resp.data, dict) else {}
                results = data.get("results")
                if not isinstance(results, list):
                    break
                for block in results:
                    if not isinstance(block, dict):
                        continue
                    raw_id = block.get("id")
                    if not isinstance(raw_id, str) or not raw_id.strip():
                        continue
                    bid = raw_id.strip().replace("-", "").lower()
                    if bid in visited:
                        continue
                    visited.add(bid)
                    btype = block.get("type")
                    if isinstance(btype, str) and btype.startswith("heading_"):
                        body = block.get(btype)
                        rich = body.get("rich_text") if isinstance(body, dict) else None
                        headings.append(f"{bid}\t{btype}\t{_heading_text(rich)}")
                    if block.get("has_children") and btype not in ("child_page", "child_database"):
                        walk(bid)
                next_cursor = data.get("next_cursor")
                if not data.get("has_more") or not next_cursor or str(next_cursor) == cursor:
                    break
                cursor = str(next_cursor)

        walk(page_id)
        row = self.store.get_page(page_id) or {}
        head = (f"page: {page_id} | title: {row.get('title') or '-'} | "
                f"mode: headings | count: {len(headings)}\n---\n")
        body = "\n".join(headings) if headings else "(no headings)"
        return self._fit(head, body, budget,
                         marker="\n[truncated: heading list exceeded the 45,000-char output ceiling]")

    # ------------------------------------------------------------------ notion_edit

    def notion_edit(self, page, rev=None, ops=None, file=None, title=None, allow_delete=False,
                    preview=False) -> str:
        if ops and file is not None:
            raise ToolError("INVALID_ARGS: ops and file are mutually exclusive")
        has_body = bool(ops) or file is not None
        if not has_body and title is None:
            raise ToolError("INVALID_ARGS: nothing to edit; pass ops, file, or title")
        page_id = self._resolve_page(page)
        local_body = checkout_id = None
        if file is not None:
            local_body, checkout_id, file_rev = self._read_checkout(file, page_id)
            if rev and rev != file_rev:
                raise ToolError(f"CHECKOUT_MISMATCH: rev {rev} differs from the checkout base_rev {file_rev}")
            rev = file_rev
        if has_body and not rev:
            raise ToolError("REV_REQUIRED: pass the rev returned by notion_read")
        args = (page_id, rev, ops, local_body, checkout_id, title, bool(allow_delete), bool(preview))
        if preview:
            return self._edit(*args)
        with PageLock(self.store.locks_dir, page_id, timeout_sec=LOCK_TIMEOUT_SEC):
            return self._edit(*args)

    def _read_checkout(self, file: str, page_id: str) -> tuple[str, str, str]:
        try:
            text = Path(file).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError, TypeError) as exc:
            raise ToolError(f"CHECKOUT_INVALID: cannot read {file} ({exc})") from None
        first, _, body = normalize_newlines(text).lstrip("\ufeff").partition("\n")
        m = CHECKOUT_HEADER_RE.fullmatch(first.strip())
        if not m:
            raise ToolError("CHECKOUT_INVALID: the first line must be the '<!-- mixdog-notion checkout_id=... -->' "
                            "header written by notion_read(file=true)")
        checkout_id, header_page, base_rev = m.groups()
        row = self.store.get_checkout(checkout_id)
        if row is None or row["page_id"] != header_page or row["base_rev"] != base_rev:
            raise ToolError(f"CHECKOUT_INVALID: header does not match registered checkout {checkout_id}")
        if header_page != page_id:
            raise ToolError(f"CHECKOUT_MISMATCH: checkout belongs to page {header_page}, not {page_id}")
        return body, checkout_id, base_rev

    def _edit(self, page_id, rev, ops, local_body, checkout_id, title, allow_delete, preview) -> str:
        if not ops and local_body is None:
            return self._edit_title_only(page_id, title, preview)
        base = self._cached_snapshot(page_id, rev)
        if base["has_transcript"]:
            raise ToolError("TRANSCRIPT_READONLY: this page contains a meeting-notes transcript; edit it in "
                            "Notion or with mcp__notion tools.")
        base_md = base["canonical_md"]
        if ops:
            applied = apply_ops(base_md, ops)
            local_md, summary = applied.local_md, applied.op_summaries
        else:
            local_md, summary = local_body, [f"checkout {checkout_id}"]
        ensure_clean(local_md, base_md=base_md, known_handles=set(base["handles"]), allow_delete=allow_delete)
        remote = self._fetch_remote(page_id)
        merge = three_way_merge(base_md, local_md, remote["canonical_md"])
        if merge.status == "conflict":
            raise ToolError(self._conflict_text(page_id, base, remote, merge))
        if preview:
            return self._preview_text(page_id, base, remote, merge, summary, title, allow_delete)
        result = self._push(page_id, base, local_md, remote, merge, allow_delete)
        final = result.snapshot
        title_note = self._apply_title(page_id, title) if title is not None else ""
        receipt_id = None
        if result.patches or (title is not None and not title_note.startswith("title: FAILED")):
            receipt_id = uuid.uuid4().hex[:12]
            self.store.add_receipt(receipt_id, page_id, base["rev"], final["rev"],
                                   summary + (["title"] if title is not None else []), result.auto_merged)
        if checkout_id:
            self.store.mark_checkout_pushed(checkout_id)
        self.store.maybe_gc()
        verb = "EDITED" if result.patches else "NOOP"
        out = [f"{verb} page: {page_id} | rev: {base['rev']} -> {final['rev']} | merge: {result.status} | "
               f"patches: {result.patches} | updates: {result.updates} | warnings: 0"
               + (" | retried: 1" if result.retried else "")]
        if not result.patches:
            out.append("remote already contains this edit; nothing was sent")
        out.append("applied: " + "; ".join(summary))
        if result.auto_merged:
            out.append("auto_merged:\n" + "\n".join(f"- {a}" for a in result.auto_merged))
        if title_note:
            out.append(title_note)
        if receipt_id:
            out.append(f"receipt: {receipt_id}")
        return "\n".join(out)

    def _edit_title_only(self, page_id: str, title: str, preview: bool) -> str:
        if preview:
            return f"PREVIEW page: {page_id} | title: would set {title!r}"
        self._set_title(page_id, title)
        receipt_id = uuid.uuid4().hex[:12]
        rev = (self.store.get_page(page_id) or {}).get("latest_rev") or "-"
        self.store.add_receipt(receipt_id, page_id, rev, rev, ["title"], [])
        return f"EDITED page: {page_id} | title: set to {title!r} | receipt: {receipt_id}"

    def _set_title(self, page_id: str, title: str) -> None:
        self._page_call(page_id, self.client.patch_page_properties, page_id,
                        {"title": {"title": [{"type": "text", "text": {"content": title}}]}})
        self.store.upsert_page(page_id, title=title)

    def _apply_title(self, page_id: str, title: str) -> str:
        try:
            self._set_title(page_id, title)
        except EXPECTED_ERRORS as exc:
            return f"title: FAILED ({self._describe(exc)})"
        return f"title: set to {title!r}"

    def _push(self, page_id: str, base: dict, local_md: str, remote: dict, merge, allow_delete: bool) -> _PushResult:
        auto = list(merge.auto_merged_blocks)
        patches = updates = 0
        for attempt in (1, 2):
            if merge.status == "noop":
                return _PushResult(remote, merge.status, auto, patches, updates, attempt > 1)
            try:
                final, n, u, extra = self._run_steps(page_id, remote, merge.merged_md, allow_delete)
                return _PushResult(final, merge.status, auto + extra, patches + n, updates + u, attempt > 1)
            except _RaceError as race:
                patches += race.patches
                updates += race.updates
                if attempt == 2:
                    raise ToolError(f"RACE_RETRY_FAILED: {race.reason}; stopped after one re-merge retry. "
                                    f"Latest rev: {race.rev}. Re-read with notion_read(page='{page_id}', "
                                    f"since='{base['rev']}') and retry.") from None
            remote = self._fetch_remote(page_id)
            merge = three_way_merge(base["canonical_md"], local_md, remote["canonical_md"])
            if merge.status == "conflict":
                raise ToolError(self._conflict_text(page_id, base, remote, merge))
            auto += merge.auto_merged_blocks
        raise AssertionError("unreachable")

    def _run_steps(self, page_id: str, remote: dict, target_md: str, allow_delete: bool):
        current = remote
        handles = dict(remote["handles"])
        steps = list(compile_patches(remote["canonical_md"], target_md, allow_delete=allow_delete).steps)
        done = updates = 0
        auto: list[str] = []
        while done < len(steps):
            step = steps[done]
            payload = materialize_step(step, handles)
            try:
                resp = self.client.patch_page_markdown(page_id, payload)
            except PatchUncertainError as exc:
                raise self._uncertain(page_id, target_md, exc) from None
            except NotionAPIError as exc:
                if _is_race(exc):
                    raise _RaceError(f"old_str mismatch ({exc})", current["rev"], done, updates) from None
                raise
            current = self._save_rest(page_id, resp.data, access="write")
            handles.update(current["handles"])
            done += 1
            updates += len(step.content_updates) or 1
            warnings = resp.data.get("warnings") if isinstance(resp.data, dict) else None
            if warnings:
                raise _RaceError("PATCH warnings: " + "; ".join(str(w) for w in warnings), current["rev"],
                                 done, updates)
            if done < len(steps) and current["canonical_md"] != step.result_md:
                # Step 1's response is not the expected intermediate state: rebase the target onto it
                # so a concurrent change that landed in between is kept, not reverted.
                rebase = three_way_merge(step.result_md, target_md, current["canonical_md"])
                if rebase.status == "conflict":
                    raise _RaceError("page changed between split PATCH steps", current["rev"], done, updates)
                target_md = rebase.merged_md
                auto += rebase.auto_merged_blocks
                steps = steps[:done] + compile_patches(current["canonical_md"], target_md,
                                                       allow_delete=allow_delete).steps
        return current, done, updates, auto

    def _uncertain(self, page_id: str, target_md: str, exc: PatchUncertainError) -> ToolError:
        try:
            check = self._fetch_remote(page_id)
        except EXPECTED_ERRORS as err:
            return ToolError(f"PATCH_UNCERTAIN: {exc} Re-read also failed ({self._describe(err)}); do not resend "
                             f"blindly, check with notion_read(page='{page_id}').")
        state = ("already matches the intended edit" if check["canonical_md"] == target_md
                 else "does not match the intended edit")
        return ToolError(f"PATCH_UNCERTAIN: the PATCH may or may not have been applied; the page now {state}. "
                         f"Current rev: {check['rev']}. Nothing was resent; verify with "
                         f"notion_read(page='{page_id}', rev='{check['rev']}') before retrying.")

    def _conflict_text(self, page_id: str, base: dict, remote: dict, merge) -> str:
        out = [f"CONFLICT: page {page_id} changed remotely in the blocks you edited; nothing was written. "
               f"| base: {base['rev']} | new_rev: {remote['rev']}", "your changes:"]
        out.extend(f"- {c}" for c in merge.local_changes)
        for n, c in enumerate(merge.conflicts, 1):
            where = f"L{c.remote_lines[0]}-{c.remote_lines[1]}" if c.remote_lines else "(deleted remotely)"
            out.append(f"conflict {n}: {c.section_id} remote {where}:")
            out.append(truncate_utf16(c.remote_text, CONFLICT_TEXT_MAX) if c.remote_text else "(block deleted remotely)")
        out.append(f"Re-apply your edit on rev {remote['rev']} (notion_read(page='{page_id}', rev='{remote['rev']}') "
                   f"or since='{base['rev']}') and retry with rev='{remote['rev']}'.")
        return "\n".join(out)

    def _preview_text(self, page_id, base, remote, merge, summary, title, allow_delete) -> str:
        try:
            plan = compile_patches(remote["canonical_md"], merge.merged_md, allow_delete=allow_delete)
            compiled = f"patches: {len(plan.steps)} | updates: {plan.update_count if plan.steps else 0}"
        except CompileError as exc:
            compiled = f"compile: {exc}"
        out = [f"PREVIEW page: {page_id} | base: {base['rev']} | remote: {remote['rev']} | merge: {merge.status} | "
               f"lint: ok | {compiled}", "applied: " + "; ".join(summary)]
        if merge.auto_merged_blocks:
            out.append("auto_merged:\n" + "\n".join(f"- {a}" for a in merge.auto_merged_blocks))
        if title is not None:
            out.append(f"title: would set {title!r}")
        out.append("diff (remote -> merged):")
        out.append(diff_blocks(remote["canonical_md"], merge.merged_md))
        return "\n".join(out)

    # ------------------------------------------------------------------ notion_create

    def notion_create(self, parent, title, markdown=None, file=None) -> str:
        if markdown is not None and file is not None:
            raise ToolError("INVALID_ARGS: pass at most one of markdown and file")
        if not isinstance(title, str) or not title.strip():
            raise ToolError("INVALID_ARGS: title must be a non-empty string")
        body = markdown
        if file is not None:
            try:
                body = Path(file).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError, TypeError) as exc:
                raise ToolError(f"FILE_READ_ERROR: cannot read {file} ({exc})") from None
        if isinstance(parent, str) and _looks_like_database(parent):
            raise ToolError(DB_PARENT_MESSAGE)
        parent_id = self._resolve_page(parent)
        if body is not None:
            body = normalize_newlines(body).lstrip("\ufeff")
            if body.strip():
                ensure_clean(body, known_handles=())
            else:
                body = None
        try:
            resp = self.client.create_page(parent_id, title, body)
        except NotionNotFoundError:
            raise ToolError(format_not_found_error(parent_id, self._bot_name())) from None
        except NotionAPIError as exc:
            if exc.status == 400 and _DB_ERROR_RE.search(str(exc)):
                raise ToolError(DB_PARENT_MESSAGE) from None
            raise
        data = resp.data if isinstance(resp.data, dict) else {}
        try:
            page_id = normalize_page_id(str(data.get("id") or ""))
        except ValueError:
            raise ToolError("UNEXPECTED_RESPONSE: Notion created a page but returned no id") from None
        url = data.get("url")
        self.store.upsert_page(page_id, title=title, url=url, rest_access="write")
        md_data = data if isinstance(data.get("markdown"), str) else \
            self._page_call(page_id, self.client.get_page_markdown, page_id).data
        snap = self._save_rest(page_id, md_data, access="write")
        self.store.maybe_gc()
        return f"CREATED page: {page_id} | title: {title} | rev: {snap['rev']} | url: {url or '-'}"

    # ------------------------------------------------------------------ notion_file

    def notion_file(self, page, action, rev=None, targets=None, dest=None, files=None, preview=False) -> str:
        if action == "download":
            if rev or files or preview:
                raise ToolError("INVALID_ARGS: download reads the current page; it takes only targets and dest")
            return self._file_download(self._resolve_page(page), targets, dest)
        if action not in ("replace", "insert"):
            raise ToolError("INVALID_ARGS: action must be download, replace, or insert")
        if targets or dest:
            raise ToolError(f"INVALID_ARGS: targets and dest are for download; {action} takes rev, files, and preview")
        if not isinstance(rev, str) or not rev.strip():
            raise ToolError("REV_REQUIRED: pass the rev returned by notion_read or a notion_file download")
        run = self._file_replace if action == "replace" else self._file_insert
        page_id = self._resolve_page(page)
        items = self._local_files(files, action)
        args = (page_id, rev.strip(), items, bool(preview))
        if preview:
            return run(*args)
        with PageLock(self.store.locks_dir, page_id, timeout_sec=LOCK_TIMEOUT_SEC):
            return run(*args)

    @staticmethod
    def _local_files(files: Any, action: str) -> list[_LocalFile]:
        if not isinstance(files, list) or not files:
            raise ToolError(f"INVALID_ARGS: {action} needs a non-empty files list")
        allowed = {"path", "name"} | ({"target"} if action == "replace" else {"type", "after"})
        out = []
        for n, item in enumerate(files, 1):
            if not isinstance(item, dict):
                raise ToolError(f"INVALID_ARGS: files[{n}] must be an object")
            item = {k: v for k, v in item.items() if v is not None}
            extra = sorted(set(item) - allowed)
            if extra:
                raise ToolError(f"INVALID_ARGS: files[{n}] has keys not used by {action}: {', '.join(extra)}")
            required = {"path", "target"} if action == "replace" else {"path"}
            for key in sorted(required | set(item)):
                if not isinstance(item.get(key), str) or not item[key].strip():
                    raise ToolError(f"INVALID_ARGS: files[{n}].{key} must be a non-empty string")
            path = Path(item["path"])
            name = item.get("name") or path.name
            try:
                name_bytes = len(name.encode("utf-8"))
            except UnicodeEncodeError:
                name_bytes = 0
            if not 0 < name_bytes <= UPLOAD_NAME_MAX_BYTES or _UPLOAD_NAME_BAD_RE.search(name):
                raise ToolError(f"INVALID_ARGS: files[{n}] file name must be 1-{UPLOAD_NAME_MAX_BYTES} UTF-8 bytes "
                                "without path separators or control characters")
            try:
                if not path.is_file():
                    raise ToolError(f"FILE_READ_ERROR: {path} does not exist or is not a regular file")
                with open(path, "rb") as fh:
                    size = os.fstat(fh.fileno()).st_size
            except (OSError, ValueError) as exc:
                raise ToolError(f"FILE_READ_ERROR: cannot read {path} ({exc})") from None
            if size == 0:
                raise ToolError(f"FILE_READ_ERROR: {path} is empty")
            if size > UPLOAD_MAX_BYTES:
                raise ToolError(f"FILE_TOO_LARGE: {path} is {size} bytes (limit {UPLOAD_MAX_BYTES})")
            # A dot in a display name ("Map v1.2") is not a file extension.
            typed_name = name if Path(name).suffix.lower() in CONTENT_TYPES or not path.suffix else path.name
            media_type = _infer_block_type(typed_name)
            block_type = item.get("type") or media_type
            if block_type not in FILE_BLOCK_TYPES:
                raise ToolError(f"INVALID_ARGS: files[{n}].type must be one of {', '.join(FILE_BLOCK_TYPES)}")
            position = item.get("after", "end").strip()
            if position not in ("end", "start"):
                if not _BLOCK_ID_RE.fullmatch(position):
                    raise ToolError(f"INVALID_ARGS: files[{n}].after must be 'end', 'start', or a block ID")
                position = _dashed_id(position)
            out.append(_LocalFile(path, name, size, _content_type(typed_name), item.get("target"), block_type,
                                  position, media_type=media_type))
            out[-1].require_compatible(block_type)
        return out

    @staticmethod
    def _resolve_target(target: str, handles: dict[str, dict]) -> tuple[Optional[str], str]:
        """(handle, 32-hex block id); the handle is None for a block ID that the page Markdown does not show."""
        text = target.strip()
        is_id = bool(_BLOCK_ID_RE.fullmatch(text))
        lowered = text.lower()
        names = {h: {info["name"], sanitize_name(info["name"])} for h, info in handles.items()}
        for match in (
            lambda h: h == text,
            lambda h: _handle_key(h) == lowered,
            lambda h: is_id and _bare_id(handles[h]["block_id"]) == _bare_id(text),
            lambda h: text in names[h],
            lambda h: lowered in {name.lower() for name in names[h]},
        ):
            found = [h for h in handles if match(h)]
            if len(found) > 1:
                raise ToolError(f"AMBIGUOUS_TARGET: {target!r} matches {len(found)} attachments; pass one handle:\n"
                                + _listing(found))
            if found:
                return found[0], _bare_id(handles[found[0]]["block_id"])
        if is_id:
            return None, _bare_id(text)
        raise ToolError(f"TARGET_NOT_FOUND: {target!r} is not an attachment of this page. Available:\n"
                        + _listing(handles))

    def _get_media_block(self, block_id: str, handles: dict[str, dict]) -> dict:
        try:
            block = self.client.get_block(block_id).data
        except NotionNotFoundError:
            raise ToolError(f"TARGET_NOT_FOUND: block {block_id} does not exist or is not shared with the "
                            f"integration. Available:\n{_listing(handles)}") from None
        block = block if isinstance(block, dict) else {}
        if block.get("type") not in FILE_BLOCK_TYPES:
            raise ToolError(f"UNSUPPORTED_BLOCK_TYPE: block {block_id} is {block.get('type')!r}, not one of "
                            + ", ".join(FILE_BLOCK_TYPES))
        if block.get("in_trash"):
            raise ToolError(f"BLOCK_IN_TRASH: block {block_id} is in the trash; restore it in Notion first")
        return block

    # --- download

    def _file_download(self, page_id: str, targets: Any, dest: Any) -> str:
        if targets is not None and (not isinstance(targets, list) or not targets
                                    or not all(isinstance(t, str) and t.strip() for t in targets)):
            raise ToolError("INVALID_ARGS: targets must be a non-empty list of non-empty strings")
        if dest is not None and (not isinstance(dest, str) or not dest.strip()):
            raise ToolError("INVALID_ARGS: dest must be a non-empty directory path")
        snap = self._current_snapshot(page_id, use_cache=False)
        handles = {h: info for h, info in snap["handles"].items() if info["source"] != "native"}
        found = dict(handles)
        if targets is None:
            chosen = list(handles)
        else:
            chosen = []
            for target in targets:
                handle, block_id = self._resolve_target(target, handles)
                if handle is None:
                    ref = self._fetch_ref(block_id, handles)
                    handle = ref.handle
                    found[handle] = ref.to_dict()
                if handle not in chosen:
                    chosen.append(handle)
        local = {h: _local_name(info["name"]) for h, info in found.items()}
        uses = Counter(name.lower() for name in local.values())
        rows = []
        saved = []

        def failure(message: str) -> ToolError:
            head = f"{message} [{len(saved)} of {len(chosen)} files were saved"
            return ToolError(self._fit(head, "".join([":"] + [f"\n{p}" for p in saved]) if saved else "",
                                       MAX_OUTPUT_UTF16, "]", DOWNLOAD_TRUNCATED_MARKER))

        try:
            root = (Path(dest) if dest is not None
                    else self.store.downloads_dir / page_id / snap["rev"]).resolve()
            for handle in chosen:
                name = local[handle]
                if uses[name.lower()] > 1:
                    part = Path(name)
                    name = f"{part.stem}_{_handle_key(handle)}{part.suffix}"
                path = root / name
                size = self.client.download_file(found[handle]["raw_url"].replace("&amp;", "&"), path)
                saved.append(path)
                rows.append(f"{handle}\t{_bare_id(found[handle]['block_id']) or '-'}\t{size}\t{path}")
        except NotionAPIError as exc:
            raise failure(f"{exc} [{handle}]") from None
        except FileExistsError as exc:
            raise failure(f"FILE_EXISTS: {exc}; pass a different dest or move/remove the existing file first") from None
        except (OSError, ValueError) as exc:
            raise failure(f"FILE_WRITE_ERROR: cannot save attachments ({exc})") from None
        title = (self.store.get_page(page_id) or {}).get("title") or "-"
        note = ("note: page markdown was truncated; pass explicit block IDs in targets to download omitted blocks\n"
                if targets is None and snap["truncated"] else "")
        head = (f"DOWNLOADED page: {page_id} | title: {title} | rev: {snap['rev']} | count: {len(rows)}\n"
                f"{note}---\n")
        return self._fit(head, "\n".join(rows) or "(no attachments)", MAX_OUTPUT_UTF16,
                         marker=DOWNLOAD_TRUNCATED_MARKER)

    def _fetch_ref(self, block_id: str, handles: dict[str, dict]) -> FileRef:
        url, hosted = _block_media(self._get_media_block(block_id, handles))
        ref = _hosted_ref(url, block_id) if hosted else None
        if ref is None:
            raise ToolError(f"NOT_DOWNLOADABLE: block {block_id} links to an external URL, not a file stored in Notion")
        return ref

    # --- shared by replace and insert

    def _require_current(self, page_id: str, rev: str, state: str = "nothing was uploaded or written") -> dict:
        base = self._cached_snapshot(page_id, rev)
        remote = self._fetch_remote(page_id)
        if remote["rev"] != rev:
            raise ToolError(f"STALE_REV: page {page_id} changed since rev {rev}; {state}. "
                            f"Check the diff and retry with rev='{remote['rev']}'.\n"
                            + diff_blocks(base["canonical_md"], remote["canonical_md"]))
        return remote

    def _upload(self, name: str, content: bytes, content_type: str,
                max_cooldown_wait_sec: Optional[float] = None) -> str:
        try:
            created = self.client.create_file_upload(filename=name, content_type=content_type,
                                                     max_cooldown_wait_sec=max_cooldown_wait_sec).data
            upload_id = created.get("id") if isinstance(created, dict) else None
            if not isinstance(upload_id, str) or not upload_id:
                raise ToolError(f"UPLOAD_FAILED: {name}: Notion returned no file upload id")
            sent = self.client.send_file_upload(upload_id, name, content, content_type,
                                                max_cooldown_wait_sec=max_cooldown_wait_sec).data
        except NotionAPIError as exc:
            raise ToolError(f"UPLOAD_FAILED: {name}: {exc}") from None
        status = sent.get("status") if isinstance(sent, dict) else None
        if status != "uploaded":
            raise ToolError(f"UPLOAD_FAILED: {name}: file upload status is {status!r}, expected 'uploaded'")
        return upload_id

    def _upload_all(self, page_id: str, rev: str, items: list[_LocalFile]) -> None:
        """Upload every file, then make sure the page did not change meanwhile."""
        for item in items:
            try:
                item.upload_id = self._upload(item.name, item.read(), item.content_type)
            except ToolError as exc:
                raise ToolError(f"{exc} [no block on the page was changed]") from None
        self._require_current(page_id, rev, "the files were uploaded but no block was changed")

    def _refresh_after_failure(self, page_id: str) -> tuple[Optional[dict], str]:
        try:
            snap = self._fetch_remote(page_id, access="write")
        except EXPECTED_ERRORS as exc:
            return None, f"unknown (re-read failed: {self._describe(exc)})"
        return snap, snap["rev"]

    def _finish_file_write(self, page_id: str, rev: str, verb: str, summary: list[str]) -> tuple[dict, str]:
        """Refresh the page and store the receipt; returns (snapshot, output header)."""
        try:
            final = self._fetch_remote(page_id, access="write")
        except EXPECTED_ERRORS as exc:
            raise ToolError(f"REREAD_FAILED: all {len(summary)} blocks were {verb.lower()}, but the page could not be "
                            f"read back ({self._describe(exc)}). Do not repeat the call; get the new rev with "
                            f"notion_read(page='{page_id}').") from None
        receipt_id = uuid.uuid4().hex[:12]
        self.store.add_receipt(receipt_id, page_id, rev, final["rev"], summary, [])
        self.store.maybe_gc()
        return final, (f"{verb} page: {page_id} | rev: {rev} -> {final['rev']} | count: {len(summary)} | "
                       f"receipt: {receipt_id}\n---\n")

    # --- replace

    def _file_replace(self, page_id: str, rev: str, files: list[_LocalFile], preview: bool) -> str:
        handles = self._require_current(page_id, rev)["handles"]
        resolved = [self._resolve_target(f.target, handles) for f in files]
        for (_, block_id), f in zip(resolved, files):
            if not block_id:
                raise ToolError(f"TARGET_NOT_FOUND: {f.target!r} is a link in the text, not a file block")
        repeated = [block_id for block_id, uses in Counter(b for _, b in resolved).items() if uses > 1]
        if repeated:
            raise ToolError(f"DUPLICATE_TARGET: several files target the same block: {', '.join(repeated)}")
        items = []
        for f, (handle, block_id) in zip(files, resolved):
            block = self._get_media_block(block_id, handles)
            f.require_compatible(block["type"])
            if handle is None:
                self._require_on_page(page_id, block_id, block)
            url, hosted = _block_media(block)
            body = block[block["type"]]
            items.append(_Replacement(f, block_id, handle or "-", block["type"], url, hosted, body.get("name")))
        if preview:
            return (f"PREVIEW_REPLACE page: {page_id} | rev: {rev} | count: {len(items)}\n---\n" + "\n".join(
                f"{i.block_id}\t{i.block_type}\t{i.handle}\t{i.file.name}\t{i.file.size}\t{i.file.content_type}"
                for i in items))
        self._backup(items[:-1])
        self._upload_all(page_id, rev, files)
        for n, item in enumerate(items):
            try:
                if n or item.handle == "-":
                    self._require_old_file(item)
                self._swap_file(item)
            except (NotionAPIError, ToolError) as exc:
                raise self._replace_failure(page_id, items, n, exc) from None
        final, head = self._finish_file_write(page_id, rev, "REPLACED",
                                              [f"replace {i.block_id} with {i.file.name}" for i in items])
        new = {_bare_id(info["block_id"]): h for h, info in final["handles"].items()}
        return head + "\n".join(
            f"{i.block_id}\t{i.block_type}\t{i.handle} -> {new.get(i.block_id, '-')}\t{i.file.name}\t{i.file.size}"
            for i in items)

    def _require_on_page(self, page_id: str, block_id: str, block: dict) -> None:
        """The rev only covers this page, so a raw block ID must belong to it."""
        parent = block.get("parent") or {}
        while parent.get("type") == "block_id":
            parent = self.client.get_block(parent["block_id"]).data.get("parent") or {}
        if parent.get("type") != "page_id" or _bare_id(parent.get("page_id")) != page_id:
            raise ToolError(f"TARGET_NOT_FOUND: block {block_id} is not on page {page_id}")

    def _backup(self, items: list[_Replacement]) -> None:
        """Keep what a rollback needs: the original bytes, or just the URL of an external file."""
        for item in items:
            try:
                if not item.url:
                    raise ToolError("the block has no file URL")
                if item.hosted:
                    item.backup = self.client.download_bytes(item.url, max_bytes=UPLOAD_MAX_BYTES)
            except (NotionAPIError, ToolError) as exc:
                raise ToolError(f"BACKUP_FAILED: cannot back up block {item.block_id}, so a failed batch could not be "
                                f"rolled back; nothing was changed. Replace it in its own call. ({exc})") from None

    def _require_old_file(self, item: _Replacement) -> None:
        holds = self._holds_old_file(item)
        if holds is None:
            raise ToolError(f"CONCURRENCY_CHECK_FAILED: cannot read block {item.block_id} to check for a concurrent "
                            "modification")
        if not holds:
            raise ToolError(f"CONCURRENT_MODIFICATION: someone else changed the file of block {item.block_id} during "
                            "this batch; their file was kept")

    def _swap_file(self, item: _Replacement) -> None:
        try:
            self.client.update_block(item.block_id, item.payload(item.file.upload_id, item.file.name))
        except NotionAPIError as exc:
            if not _write_uncertain(exc) or self._holds_old_file(item) is not False:
                raise

    def _holds_old_file(self, item: _Replacement) -> Optional[bool]:
        """Whether the block still has its original file; None when it cannot be read."""
        try:
            url, _ = _block_media(self.client.get_block(item.block_id).data)
        except NotionAPIError:
            return None
        if not item.hosted:
            return url == item.url
        # Signatures rotate on every read; the path names the stored file.
        return urllib.parse.urlsplit(url or "")[:3] == urllib.parse.urlsplit(item.url)[:3]

    def _replace_failure(self, page_id: str, items: list[_Replacement], failed: int, exc: Exception) -> ToolError:
        # Notion can still commit a timed-out write later, so a block that shows the old file now proves nothing.
        unknown = _write_uncertain(exc)
        restored = 0
        states = {}
        for n in reversed(range(failed)):
            try:
                self._restore(items[n])
                restored += 1
                states[n] = "rolled back to the original file"
            except (NotionAPIError, ToolError) as err:
                states[n] = f"ROLLBACK FAILED, probably still holds the new file ({err})"
        state = ("UNKNOWN, may hold the new file" if unknown
                 else "not written" if isinstance(exc, ToolError) else "failed, unchanged")
        states[failed] = f"{state} ({exc})"
        _, rev = self._refresh_after_failure(page_id)
        if failed == 0:
            code = "PATCH_UNCERTAIN" if unknown else "REPLACE_FAILED"
        else:
            code = "PARTIAL_REPLACE_ROLLED_BACK" if restored == failed and not unknown else "PARTIAL_REPLACE_FAILED"
        rows = [f"{item.block_id}\t{item.file.name}\t{states.get(n, 'not attempted, unchanged')}"
                for n, item in enumerate(items)]
        outcome = "may or may not have been replaced; re-read it before retrying" if unknown else "was not replaced"
        return ToolError(f"{code}: block {failed + 1} of {len(items)} {outcome}. | page: {page_id} | "
                         f"rev: {rev}\n---\n" + "\n".join(rows))

    def _restore(self, item: _Replacement) -> None:
        if item.backup is None:
            payload = item.external_payload()
        else:
            name = item.old_name
            upload_id = self._upload(name, item.backup, _content_type(name), ROLLBACK_COOLDOWN_WAIT_SEC)
            payload = item.payload(upload_id, item.label or name)
        self.client.update_block(item.block_id, payload, max_cooldown_wait_sec=ROLLBACK_COOLDOWN_WAIT_SEC)

    # --- insert

    def _file_insert(self, page_id: str, rev: str, files: list[_LocalFile], preview: bool) -> str:
        remote = self._require_current(page_id, rev)
        for position in dict.fromkeys(f.position for f in files):
            if position not in ("start", "end"):
                self._require_insert_anchor(page_id, position)
        if preview:
            return (f"PREVIEW_INSERT page: {page_id} | rev: {rev} | count: {len(files)}\n---\n" + "\n".join(
                f"{f.block_type}\t{f.position}\t{f.name}\t{f.size}\t{f.content_type}" for f in files))
        self._upload_all(page_id, rev, files)
        groups: list[list[_LocalFile]] = []
        for f in files:
            if groups and groups[-1][0].position == f.position and len(groups[-1]) < APPEND_MAX_CHILDREN:
                groups[-1].append(f)
            else:
                groups.append([f])
        known_ids = {_bare_id(info["block_id"]) for info in remote["handles"].values() if info.get("block_id")}
        known_ids |= {_bare_id(f.position) for f in files if f.position not in ("start", "end")}
        created: list[str] = []
        last_at: dict[str, str] = {}
        for group in groups:
            try:
                ids = self._append_files(page_id, group, last_at, known_ids)
            except (NotionAPIError, ToolError) as exc:
                raise self._insert_failure(page_id, remote, created, len(files), exc) from None
            created += ids
            known_ids.update(ids)
            last_at[group[0].position] = _dashed_id(ids[-1])
        _, head = self._finish_file_write(page_id, rev, "INSERTED",
                                          [f"insert {b} {f.name}" for b, f in zip(created, files)])
        return head + "\n".join(f"{b}\t{f.block_type}\t{f.name}\t{f.size}" for b, f in zip(created, files))

    def _require_insert_anchor(self, page_id: str, block_id: str) -> None:
        try:
            block = self.client.get_block(block_id).data
        except NotionNotFoundError:
            raise ToolError(f"TARGET_NOT_FOUND: after block {block_id} does not exist or is not shared with the "
                            "integration") from None
        if block.get("in_trash"):
            raise ToolError(f"BLOCK_IN_TRASH: after block {block_id} is in the trash; restore it in Notion first")
        parent = block.get("parent") or {}
        if parent.get("type") != "page_id" or _bare_id(parent.get("page_id")) != page_id:
            raise ToolError(f"INVALID_ARGS: after block {block_id} is not a direct child of page {page_id}; Notion "
                            "only allows inserting after direct children of the page")

    def _append_files(self, page_id: str, group: list[_LocalFile], last_at: dict[str, str],
                      known_ids: set[str]) -> list[str]:
        position = group[0].position
        # A later group at the same spot goes after the earlier one, keeping the caller's file order.
        after = last_at.get(position, position)
        where = ({"type": position} if position == "end" or after == "start"
                 else {"type": "after_block", "after_block": {"id": after}})
        children = []
        for f in group:
            body: dict[str, Any] = {"type": "file_upload", "file_upload": {"id": f.upload_id}}
            if f.block_type == "file":
                body["name"] = f.name
            children.append({"object": "block", "type": f.block_type, f.block_type: body})
        data = self.client.append_block_children(page_id, children, position=where).data
        results = data.get("results") if isinstance(data, dict) else None
        results = results if isinstance(results, list) else []
        # Notion returns the newly inserted blocks first, followed by trailing sibling blocks for start/after_block.
        head = results[:len(group)]
        if len(head) != len(group) or any(not isinstance(b, dict) for b in head):
            raise _UnidentifiedBlocksError("UNEXPECTED_RESPONSE: Notion accepted the insert but did not return the "
                                           "created blocks")
        if [b.get("type") for b in head] != [f.block_type for f in group]:
            raise _UnidentifiedBlocksError("UNEXPECTED_RESPONSE: Notion accepted the insert but returned unexpected "
                                           "block types")
        try:
            ids = [normalize_page_id(str(b.get("id") or "")) for b in head]
        except ValueError:
            raise _UnidentifiedBlocksError("UNEXPECTED_RESPONSE: Notion accepted the insert but returned invalid block "
                                           "IDs") from None
        if len(ids) != len(set(ids)) or (set(ids) & known_ids):
            # Rollback trashes these IDs, so never accept duplicate or pre-existing block IDs.
            raise _UnidentifiedBlocksError("UNEXPECTED_RESPONSE: Notion accepted the insert but returned pre-existing "
                                           "or duplicate block IDs")
        return ids

    def _insert_failure(self, page_id: str, remote: dict, created: list[str], total: int, exc: Exception) -> ToolError:
        rows = []
        trashed = 0
        for block_id in reversed(created):
            try:
                self.client.update_block(block_id, {"in_trash": True},
                                         max_cooldown_wait_sec=ROLLBACK_COOLDOWN_WAIT_SEC)
                trashed += 1
                rows.append(f"{block_id}\tmoved to trash")
            except NotionAPIError as err:
                rows.append(f"{block_id}\tROLLBACK FAILED, probably still on the page ({err})")
        snap, rev = self._refresh_after_failure(page_id)
        extra = [h for h in snap["handles"] if h not in remote["handles"]] if snap else []
        # A timed-out insert can still be committed after this re-read, so seeing no new file proves nothing.
        unknown = isinstance(exc, _UnidentifiedBlocksError) or _write_uncertain(exc)
        if created:
            code = "PARTIAL_INSERT_ROLLED_BACK" if trashed == len(created) and not unknown else "PARTIAL_INSERT_FAILED"
        else:
            code = "PATCH_UNCERTAIN" if unknown else "INSERT_FAILED"
        out = [f"{code}: {len(created)} of {total} files were inserted before a failure: {exc} | page: {page_id} | "
               f"rev: {rev}\n---"]
        out += rows
        if unknown:
            out.append("The failed insert may have been applied; check the page before retrying.")
        if extra:
            out.append("Files on the page now that were not in the base rev:\n" + "\n".join(extra))
        return ToolError("\n".join(out))
