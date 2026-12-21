"""``notion_read`` / ``notion_edit`` / ``notion_create`` orchestration over the core modules."""

from __future__ import annotations

import inspect
import re
import urllib.parse
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from .auth import TokenError, format_auth_error, format_not_found_error, redact_secrets, summarize_identity
from .client import NotionAPIError, NotionNotFoundError, PatchUncertainError
from .compiler import CompileError, compile_patches, materialize_step
from .handles import UnknownHandleError, canonicalize_markdown, normalize_newlines, redact_signed_urls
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


class ToolError(Exception):
    """Expected tool failure; the message starts with an UPPER_CASE code."""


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
                   "notion_create": self.notion_create}.get(name)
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

    def _fetch_remote(self, page_id: str) -> dict:
        resp = self._page_call(page_id, self.client.get_page_markdown, page_id)
        return self._save_rest(page_id, resp.data)

    def _cached_snapshot(self, page_id: str, rev: str) -> dict:
        snap = self.store.get_snapshot(page_id, rev)
        if snap is None:
            raise ToolError(f"REV_NOT_FOUND: rev {rev} of page {page_id} is not cached; call "
                            f"notion_read(page='{page_id}') for the current rev.")
        return snap

    def _current_snapshot(self, page_id: str) -> dict:
        cached = self.store.get_latest_snapshot(page_id)
        row = self.store.get_page(page_id)
        meta = self._page_call(page_id, self.client.get_page, page_id)
        data = meta.data if isinstance(meta.data, dict) else {}
        let = data.get("last_edited_time")
        fields = {k: v for k, v in (("title", page_title(data)), ("url", data.get("url"))) if v}
        if fields:
            self.store.upsert_page(page_id, **fields)
        if (cached and cached["source"] == "rest" and row and row["latest_rev"] == cached["rev"]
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
