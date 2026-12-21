"""PostToolUse handler for ``mcp__notion__notion-fetch`` page results.

Unwraps ``<content>``, canonicalizes file URLs to the same handles/rev as REST reads, stores a
``source="native"`` snapshot, and replaces the tool output with clean Markdown (or an outline for
large pages). Fail-open: any error or non-page result exits 0 with no stdout, keeping the original.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Optional

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from server.auth import resolve_plugin_data_dir  # noqa: E402
from server.handles import canonicalize_markdown, normalize_newlines  # noqa: E402
from server.parser import MAX_OUTPUT_UTF16, format_outline, parse_markdown, truncate_utf16, utf16_len  # noqa: E402
from server.store import StateStore, normalize_page_id  # noqa: E402
from server.tools import INLINE_MAX_UTF16, PREVIEW_CHARS, save_snapshot  # noqa: E402

_PAGE_TAG_RE = re.compile(r"<page\b([^>]*)>")
_URL_ATTR_RE = re.compile(r'\burl="([^"]+)"')
_CONTENT_OPEN = "<content>"
_CONTENT_CLOSE = "</content>"


def parse_fetch(payload) -> Optional[dict]:
    """Page fields from a notion-fetch PostToolUse payload, or None for anything that is not a page."""
    if not isinstance(payload, dict):
        return None
    tool = payload.get("tool_name")
    if isinstance(tool, str) and not tool.endswith("notion-fetch"):
        return None
    resp = payload.get("tool_response")
    if not isinstance(resp, str):
        return None
    resp = resp.lstrip()
    try:
        data, end = json.JSONDecoder().raw_decode(resp)
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("text"), str):
        return None
    meta = data.get("metadata")
    if isinstance(meta, dict) and meta.get("type") not in (None, "page"):
        return None
    text = normalize_newlines(data["text"])
    tag = _PAGE_TAG_RE.search(text)
    if not tag:
        return None
    start = text.find(_CONTENT_OPEN, tag.end())
    stop = text.rfind(_CONTENT_CLOSE)
    if start < 0 or stop < start:
        return None
    content = text[start + len(_CONTENT_OPEN):stop]
    if content.startswith("\n"):
        content = content[1:]
    if content.endswith("\n"):
        content = content[:-1]
    attr = _URL_ATTR_RE.search(tag.group(1))
    url = data.get("url") if isinstance(data.get("url"), str) else (attr.group(1) if attr else "")
    try:
        page_id = normalize_page_id(url)
    except ValueError:
        return None
    title = data.get("title")
    edited = data.get("page_last_edited_at")
    return {
        "page_id": page_id,
        "title": title if isinstance(title, str) else None,
        "url": url or None,
        "edited": edited if isinstance(edited, str) else None,
        "content": content,
        "footer": resp[end:].strip(),
    }


def render(info: dict, canonical_md: str, rev: str) -> str:
    meta = f"page: {info['page_id']} | title: {info['title'] or '-'} | rev: {rev} | source: native"
    if info["edited"]:
        meta += f" | edited: {info['edited']}"
    if info["footer"]:
        meta += "\n" + info["footer"]
    if utf16_len(canonical_md) <= INLINE_MAX_UTF16:
        return meta + "\n---\n" + canonical_md
    guide = f"Use notion_read(page='{info['page_id']}', rev='{rev}', at='<section>') to read sections."
    outline = format_outline(parse_markdown(canonical_md), (), preview_chars=PREVIEW_CHARS)
    return truncate_utf16(f"{meta}\n{guide}\n---\n{outline}", MAX_OUTPUT_UTF16)


def handle(payload, data_dir=None) -> Optional[str]:
    info = parse_fetch(payload)
    if info is None:
        return None
    canon = canonicalize_markdown(info["content"])
    store = StateStore(data_dir if data_dir is not None else resolve_plugin_data_dir())
    try:
        save_snapshot(store, info["page_id"], canon, "native")
        fields = {k: info[k] for k in ("title", "url") if info[k]}
        store.upsert_page(info["page_id"], **fields)
        store.maybe_gc()
    finally:
        store.close()
    return render(info, canon.canonical_md, canon.rev)


def main() -> int:
    try:
        out = handle(json.loads(sys.stdin.buffer.read().decode("utf-8")))
        if out is not None:
            body = {"hookSpecificOutput": {"hookEventName": "PostToolUse", "updatedToolOutput": out}}
            sys.stdout.buffer.write(json.dumps(body).encode("utf-8"))
            sys.stdout.buffer.flush()
    except Exception as exc:  # fail-open: Mixdog keeps the original tool result
        print(f"[mixdog-notion hook] skipped: {type(exc).__name__}: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
