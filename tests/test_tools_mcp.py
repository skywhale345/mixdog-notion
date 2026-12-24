import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from server.client import NotionAPIError, NotionNotFoundError, NotionResponse, PatchUncertainError  # noqa: E402
from server.handles import canonicalize_markdown  # noqa: E402
from server.locks import PageLock  # noqa: E402
from server.mcp_server import INSTRUCTIONS, TOOLS, MCPServer  # noqa: E402
from server.parser import MAX_OUTPUT_UTF16, utf16_len  # noqa: E402
from server.store import StateStore, normalize_page_id  # noqa: E402
from server.tools import NotionTools, save_snapshot  # noqa: E402

PID = "a1b2c3d4e5f640008000000000000001"
PID2 = "11111111222233334444555566667777"
PID3 = "99999999888877776666555544443333"
SPACE = "f1a2b3c4-0000-4000-8000-000000000001"
FILE_ID = "9e8d7c6b-1111-4222-8333-444455556666"
BLOCK = "a1b2c3d4-e5f6-4000-8000-000000000002"
UTC = timezone.utc
EDITED = "2026-12-19T10:00:00.000Z"

TEXT_DOC = """# Plan

Alpha line

Beta line

## Tasks

- one
- two

# Notes

Gamma one

Shared tail"""

FILLER = "Filler paragraph with enough words to keep the deletion guard quiet. " * 4


def s3_url(sig="sig0"):
    return (f"https://prod-files-secure.s3.us-west-2.amazonaws.com/{SPACE}/{FILE_ID}/pic.png"
            f"?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential=ASIA%2F{sig}&X-Amz-Date=20261219T000000Z"
            f"&X-Amz-Signature={sig}&x-notion-signing-id={sig}#notion_record=block.{BLOCK}.{SPACE}")


NATIVE_URL = f"notion-file-block://{BLOCK}/{FILE_ID}?space_id={SPACE}&name=pic.png"


def image_doc(url, caption="Old cap"):
    return (f"# Doc\n\n{FILLER}A\n\nIntro para\n\n<image source=\"{url}\">\n{caption}\n</image>\n\n"
            f"M1 para\n\nM2 para\n\nEnd para\n\n{FILLER}B")


def big_doc(sections=30, words=1000):
    parts = []
    for i in range(1, sections + 1):
        parts.append(f"# Section {i}")
        parts.append(f"Paragraph {i} " + "lorem ipsum " * (words // 12))
    return "\n\n".join(parts)


def race_error():
    return NotionAPIError("NOTION_API_ERROR: PATCH /v1/pages/x/markdown -> HTTP 400 validation_error: "
                          "No matches found for target. Fetch the page again and base old_str on the current page text.",
                          status=400, code="validation_error")


class FakeNotion:
    """In-memory Notion REST double. File URL signatures rotate on every response, and
    ``old_str`` must match the most recently rendered text exactly (strict freshness)."""

    def __init__(self):
        self.pages = {}
        self.block_pages = {}
        self.calls = []
        self.counter = 0
        self.date = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)
        self.me = {"object": "user", "type": "bot", "name": "Test Bot"}
        self.patch_script = []
        self.on_patch = None
        self.after_patch = None
        self.create_error = None
        self.get_page_error = None

    def set_block_pages(self, block_id, *pages):
        self.block_pages[normalize_page_id(block_id)] = list(pages)

    def add_page(self, pid, markdown, title="Test Page", edited=EDITED, unknown=()):
        self.pages[normalize_page_id(pid)] = {"raw": markdown, "title": title, "edited": edited,
                                              "unknown": list(unknown), "rendered": None}

    def page(self, pid):
        return self.pages[normalize_page_id(pid)]

    def remote_edit(self, pid, old, new, edited="2026-12-19T11:00:00.000Z"):
        page = self.page(pid)
        assert old in page["raw"], old
        page["raw"] = page["raw"].replace(old, new, 1)
        page["edited"] = edited

    def count(self, name):
        return sum(1 for c in self.calls if c[0] == name)

    def payloads(self):
        return [c[2] for c in self.calls if c[0] == "patch_page_markdown"]

    def _get(self, pid):
        pid = normalize_page_id(pid)
        if pid not in self.pages:
            raise NotionNotFoundError(f"NOTION_API_ERROR: GET /v1/pages/{pid} -> HTTP 404 object_not_found",
                                      status=404, code="object_not_found")
        return self.pages[pid]

    def _render(self, page):
        self.counter += 1
        page["rendered"] = re.sub(r"sig\d+", f"sig{self.counter}", page["raw"])
        return page["rendered"]

    def _resp(self, data):
        return NotionResponse(200, data, {}, self.date)

    def get_me(self):
        self.calls.append(("get_me",))
        return self._resp(dict(self.me))

    def get_page(self, pid):
        self.calls.append(("get_page", pid))
        if self.get_page_error is not None:
            raise self.get_page_error
        page = self._get(pid)
        pid = normalize_page_id(pid)
        return self._resp({"object": "page", "id": pid, "url": f"https://www.notion.so/{pid}",
                           "last_edited_time": page["edited"],
                           "properties": {"title": {"type": "title", "title": [{"plain_text": page["title"]}]}}})

    def get_page_markdown(self, pid):
        self.calls.append(("get_page_markdown", pid))
        page = self._get(pid)
        return self._resp({"object": "page_markdown", "id": pid, "markdown": self._render(page),
                           "truncated": False, "unknown_block_ids": list(page["unknown"])})

    def get_block_children(self, block_id, *, start_cursor=None, page_size=100):
        bid = normalize_page_id(block_id)
        self.calls.append(("get_block_children", bid, start_cursor, page_size))
        if bid not in self.block_pages:
            if bid in self.pages:
                return self._resp({"object": "list", "results": [], "has_more": False, "next_cursor": None})
            raise NotionNotFoundError(
                f"NOTION_API_ERROR: GET /v1/blocks/{bid}/children -> HTTP 404 object_not_found",
                status=404, code="object_not_found")
        pages = self.block_pages[bid]
        idx = int(start_cursor.split(":", 1)[1]) if start_cursor else 0
        results = pages[idx] if idx < len(pages) else []
        has_more = idx + 1 < len(pages)
        next_cursor = f"{bid}:{idx + 1}" if has_more else None
        return self._resp({"object": "list", "results": results, "has_more": has_more, "next_cursor": next_cursor})

    def _apply(self, page, payload):
        text = page["rendered"] if page["rendered"] is not None else page["raw"]
        if payload["type"] == "update_content":
            for u in payload["update_content"]["content_updates"]:
                if text.count(u["old_str"]) != 1:
                    raise race_error()
                text = text.replace(u["old_str"], u["new_str"], 1)
        else:
            ins = payload["insert_content"]
            pos, content = ins["position"], ins["content"]
            if pos["type"] == "end":
                text = text + "\n\n" + content
            elif pos["type"] == "start":
                text = content + "\n\n" + text
            else:
                if text.count(pos["anchor"]) != 1:
                    raise race_error()
                if pos["type"] == "after_content":
                    text = text.replace(pos["anchor"], pos["anchor"] + "\n\n" + content, 1)
                else:
                    text = text.replace(pos["anchor"], content + "\n\n" + pos["anchor"], 1)
        page["raw"] = text
        page["edited"] = "2026-12-19T12:00:00.000Z"

    def patch_page_markdown(self, pid, payload):
        self.calls.append(("patch_page_markdown", pid, payload))
        assert "allow_async" not in payload
        page = self._get(pid)
        if self.on_patch is not None:
            hook, self.on_patch = self.on_patch, None
            hook(page)
        kind, arg = self.patch_script.pop(0) if self.patch_script else ("ok", None)
        if kind == "raise":
            raise arg
        self._apply(page, payload)
        if kind == "uncertain":
            raise arg
        if self.after_patch is not None:
            hook, self.after_patch = self.after_patch, None
            hook(page)
        return self._resp({"object": "page_markdown", "id": pid, "markdown": self._render(page),
                           "truncated": False, "unknown_block_ids": [],
                           "warnings": arg if kind == "warn" else []})

    def patch_page_properties(self, pid, properties):
        self.calls.append(("patch_page_properties", pid, properties))
        page = self._get(pid)
        page["title"] = properties["title"]["title"][0]["text"]["content"]
        return self._resp({"object": "page", "id": pid})

    def create_page(self, parent, title, markdown=None):
        self.calls.append(("create_page", parent, title, markdown))
        if self.create_error is not None:
            raise self.create_error
        new_id = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        self.add_page(new_id, markdown or "", title=title)
        return self._resp({"object": "page", "id": new_id, "url": f"https://www.notion.so/{new_id.replace('-', '')}"})


class ToolsTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = StateStore(self._tmp.name)
        self.addCleanup(self.store.close)
        self.fake = FakeNotion()
        self.tools = NotionTools(self.fake, self.store)

    def call(self, name, **args):
        text, is_error = self.tools.call(name, args)
        self.assertLessEqual(utf16_len(text), MAX_OUTPUT_UTF16)
        return text, is_error

    def ok(self, name, **args):
        text, is_error = self.call(name, **args)
        self.assertFalse(is_error, text)
        return text

    def err(self, name, **args):
        text, is_error = self.call(name, **args)
        self.assertTrue(is_error, text)
        return text

    def read_rev(self, pid=PID, **args):
        text = self.ok("notion_read", page=pid, **args)
        return re.search(r"rev: ([0-9a-f]{12})", text).group(1), text


class ReadTests(ToolsTestCase):
    def test_inline_small_page(self):
        self.fake.add_page(PID, TEXT_DOC)
        text = self.ok("notion_read", page=f"https://www.notion.so/Plan-{PID}")
        rev = canonicalize_markdown(TEXT_DOC).rev
        self.assertTrue(text.startswith(f"page: {PID} | title: Test Page | rev: {rev} | lines: 1-16/16 | "
                                        f"edited: {EDITED}\n---\n"))
        self.assertTrue(text.endswith(TEXT_DOC))
        self.assertEqual(self.store.get_page(PID)["rest_access"], "read")

    def test_lines_prefix(self):
        self.fake.add_page(PID, TEXT_DOC)
        text = self.ok("notion_read", page=PID, lines=True)
        self.assertIn("1\t# Plan\n2\t\n3\tAlpha line", text)

    def test_large_page_outline_with_unknown_blocks(self):
        doc = big_doc()
        self.assertGreater(len(doc), 24_000)
        self.fake.add_page(PID, doc, unknown=["b10c0000-0000-4000-8000-000000000001"])
        text = self.ok("notion_read", page=PID)
        self.assertIn("mode: outline", text)
        self.assertIn("outline: 30 sections", text)
        self.assertIn("s2  L5-7", text)
        self.assertIn("u1=b10c0000-0000-4000-8000-000000000001", text)
        self.assertIn("--- preview ---", text)
        self.assertIn("at='<section|a-b>'", text)
        self.assertLess(len(text), len(doc))

    def test_at_section_heading_lines_block(self):
        self.fake.add_page(PID, TEXT_DOC)
        rev, _ = self.read_rev()
        sec = self.ok("notion_read", page=PID, rev=rev, at="s1.1")
        self.assertIn("at: s1.1", sec)
        self.assertTrue(sec.endswith("## Tasks\n\n- one\n- two"))
        heading = self.ok("notion_read", page=PID, rev=rev, at="Notes")
        self.assertIn("lines: 12-16/16", heading)
        self.assertTrue(heading.endswith("# Notes\n\nGamma one\n\nShared tail"))
        lines = self.ok("notion_read", page=PID, rev=rev, at="3-5", lines=True)
        self.assertTrue(lines.endswith("3\tAlpha line\n4\t\n5\tBeta line"))
        self.assertIn("lines: 3-5/16", lines)
        self.assertIn("NOT_FOUND", self.err("notion_read", page=PID, rev=rev, at="s9"))

    def test_at_unknown_block_lazy_fetch(self):
        block_id = "b10c0000-0000-4000-8000-000000000001"
        self.fake.add_page(PID, TEXT_DOC, unknown=[block_id, "b10c0000-0000-4000-8000-000000000002"])
        self.fake.add_page(block_id, "Synced block body")
        rev, text = self.read_rev()
        self.assertIn("unknown blocks (read with at=uN): u1=", text)
        out = self.ok("notion_read", page=PID, rev=rev, at="u1")
        self.assertIn(f"at: u1 | block: {block_id}", out)
        self.assertTrue(out.endswith("Synced block body"))
        self.assertIn("UNKNOWN_BLOCK_UNAVAILABLE", self.err("notion_read", page=PID, rev=rev, at="u2"))
        self.assertIn("AT_NOT_FOUND", self.err("notion_read", page=PID, rev=rev, at="u3"))

    def test_find(self):
        self.fake.add_page(PID, TEXT_DOC)
        text = self.ok("notion_read", page=PID, find="Gamma")
        self.assertIn("find 'Gamma': 1 matches", text)
        self.assertIn("14:\tGamma one", text)

    def test_since_diff(self):
        self.fake.add_page(PID, TEXT_DOC)
        rev1, _ = self.read_rev()
        self.fake.remote_edit(PID, "Gamma one", "Gamma changed")
        rev2, _ = self.read_rev()
        self.assertNotEqual(rev1, rev2)
        text = self.ok("notion_read", page=PID, since=rev1)
        self.assertIn(f"rev: {rev2}", text)
        self.assertIn("-Gamma one", text)
        self.assertIn("+Gamma changed", text)
        self.assertIn("REV_NOT_FOUND", self.err("notion_read", page=PID, since="000000000000"))

    def test_full_cursor_pagination(self):
        doc = big_doc(sections=80, words=2000)
        self.assertGreater(utf16_len(doc), 3 * MAX_OUTPUT_UTF16)
        self.fake.add_page(PID, doc)
        text = self.ok("notion_read", page=PID, full=True)
        rev = re.search(r"rev: (\w+)", text).group(1)
        bodies, chunks = [], 0
        while True:
            chunks += 1
            self.assertLessEqual(utf16_len(text), MAX_OUTPUT_UTF16)
            body = text.split("\n---\n", 1)[1]
            m = re.search(r"\n--- next: notion_read\(page='\w+', cursor='(\w+\.\d+)'\)$", body)
            if not m:
                self.assertTrue(body.endswith("\n--- end of page"))
                bodies.append(body[:-len("\n--- end of page")])
                break
            bodies.append(body[:m.start()])
            self.assertTrue(m.group(1).startswith(rev + "."))
            text = self.ok("notion_read", page=PID, cursor=m.group(1))
        self.assertGreaterEqual(chunks, 4)
        self.assertEqual("".join(bodies), doc)
        self.assertEqual(self.fake.count("get_page_markdown"), 1)  # cursor reads are pinned to rev
        numbered = self.ok("notion_read", page=PID, full=True, lines=True)
        self.assertIn("1\t# Section 1", numbered)
        self.assertIn("INVALID_CURSOR", self.err("notion_read", page=PID, cursor="bogus"))

    def test_file_checkout(self):
        self.fake.add_page(PID, TEXT_DOC)
        text = self.ok("notion_read", page=PID, file=True)
        path = Path(re.search(r"^file: (.+)$", text, re.M).group(1))
        cid = re.search(r"checkout_id: (\w+)", text).group(1)
        rev = canonicalize_markdown(TEXT_DOC).rev
        self.assertTrue(path.is_file())
        self.assertEqual(path.parent, self.store.checkouts_dir.resolve())
        content = path.read_text(encoding="utf-8")
        self.assertEqual(content, f"<!-- mixdog-notion checkout_id={cid} page={PID} base_rev={rev} -->\n{TEXT_DOC}")
        row = self.store.get_checkout(cid)
        self.assertEqual((row["page_id"], row["base_rev"], row["pushed_at"]), (PID, rev, None))

    def test_batch_read_shares_budget(self):
        self.fake.add_page(PID, big_doc(), title="One")
        self.fake.add_page(PID2, TEXT_DOC, title="Two")
        self.fake.add_page(PID3, big_doc(sections=40), title="Three")
        text = self.ok("notion_read", page=[PID, PID2, PID3, "00000000000000000000000000000000"])
        self.assertIn(f"page: {PID} | title: One", text)
        self.assertIn(f"page: {PID2} | title: Two", text)
        self.assertTrue(TEXT_DOC in text)
        self.assertEqual(text.count("mode: outline"), 2)
        self.assertIn("NOT_FOUND_OR_UNSHARED", text)
        for part in text.split("\n\npage: "):
            self.assertLessEqual(utf16_len(part), MAX_OUTPUT_UTF16 // 4 + 10)
        self.assertIn("INVALID_ARGS", self.err("notion_read", page=[PID] * 6))
        self.assertIn("INVALID_ARGS", self.err("notion_read", page=[PID, PID2], at="s1"))

    def test_title_lookup(self):
        self.fake.add_page(PID, TEXT_DOC, title="Design Doc")
        self.fake.add_page(PID2, TEXT_DOC, title="Design Notes")
        self.ok("notion_read", page=PID)
        self.ok("notion_read", page=PID2)
        self.assertIn(f"page: {PID} ", self.ok("notion_read", page="title:design doc"))
        ambiguous = self.err("notion_read", page="title:Design")
        self.assertIn("AMBIGUOUS_TITLE", ambiguous)
        self.assertIn(PID2, ambiguous)
        self.assertIn("mcp__notion__notion-search", self.err("notion_read", page="title:Missing"))

    def test_t4_cache_hit_after_62s(self):
        self.fake.add_page(PID, TEXT_DOC, edited="2026-12-19T11:58:00.000Z")
        self.fake.date = datetime(2026, 12, 19, 11, 59, 30, tzinfo=UTC)
        self.read_rev()
        self.fake.date += timedelta(minutes=5)
        rev, _ = self.read_rev()
        self.assertEqual(self.fake.count("get_page_markdown"), 1)
        self.assertEqual(self.fake.count("get_page"), 2)
        self.assertEqual(rev, canonicalize_markdown(TEXT_DOC).rev)

    def test_t4_cache_miss_within_62s(self):
        self.fake.add_page(PID, TEXT_DOC, edited="2026-12-19T12:00:00.000Z")
        self.fake.date = datetime(2026, 12, 19, 12, 0, 30, tzinfo=UTC)
        self.read_rev()
        self.fake.date = datetime(2026, 12, 19, 12, 0, 50, tzinfo=UTC)
        self.read_rev()
        self.assertEqual(self.fake.count("get_page_markdown"), 2)

    def test_t4_cache_miss_when_snapshot_predates_minute_close(self):
        # Fetched 30s into the edit minute: a later same-minute edit would not move last_edited_time.
        self.fake.add_page(PID, TEXT_DOC, edited="2026-12-19T12:00:00.000Z")
        self.fake.date = datetime(2026, 12, 19, 12, 0, 30, tzinfo=UTC)
        self.read_rev()
        self.fake.page(PID)["raw"] = TEXT_DOC.replace("Gamma one", "Gamma same-minute")
        self.fake.date = datetime(2026, 12, 19, 12, 5, 0, tzinfo=UTC)
        _, text = self.read_rev()
        self.assertIn("Gamma same-minute", text)
        self.assertEqual(self.fake.count("get_page_markdown"), 2)
        self.read_rev()
        self.assertEqual(self.fake.count("get_page_markdown"), 2)

    def test_t4_cache_miss_when_last_edited_changes(self):
        self.fake.add_page(PID, TEXT_DOC)
        self.read_rev()
        self.fake.remote_edit(PID, "Alpha line", "Alpha remote", edited="2026-12-19T10:30:00.000Z")
        _, text = self.read_rev()
        self.assertIn("Alpha remote", text)
        self.assertEqual(self.fake.count("get_page_markdown"), 2)

    def test_offline_rev_read_of_native_snapshot(self):
        canon = canonicalize_markdown(image_doc(NATIVE_URL))
        save_snapshot(self.store, PID, canon, "native")
        text = self.ok("notion_read", page=PID, rev=canon.rev)
        self.assertIn("source: native", text)
        self.assertIn("\u27e8file:", text)
        self.assertNotIn("notion-file-block://", text)
        self.assertIn("Old cap", self.ok("notion_read", page=PID, rev=canon.rev, at="b3"))
        self.assertEqual(self.fake.calls, [])
        self.assertIn("REV_NOT_FOUND", self.err("notion_read", page=PID, rev="ffffffffffff"))

    def test_not_found_diagnostic_resolves_identity_once(self):
        for _ in range(2):
            text = self.err("notion_read", page=PID)
            self.assertIn(f'NOT_FOUND_OR_UNSHARED: Page {PID} not accessible by bot "Test Bot"', text)
        self.assertEqual(self.fake.count("get_me"), 1)
        self.assertEqual(self.store.get_page(PID)["rest_access"], "denied")

    def test_secret_redaction(self):
        self.fake.get_page_error = NotionAPIError(
            "NOTION_API_ERROR: boom Authorization: Bearer ntn_abcdefghijklmnop12 url "
            "https://s3.amazonaws.com/a/b/c.png?X-Amz-Signature=deadbeef1234&X-Amz-Credential=AKIAXYZ", status=500)
        text = self.err("notion_read", page=PID)
        self.assertNotIn("ntn_abcdefghijklmnop12", text)
        self.assertNotIn("deadbeef1234", text)
        self.assertNotIn("AKIAXYZ", text)
        self.assertIn("NOTION_API_ERROR", text)

    def test_invalid_args(self):
        self.assertIn("INVALID_ARGS", self.err("notion_read", page=PID, at="s1", find="x"))
        self.assertIn("INVALID_ARGS", self.err("notion_read", page=PID, bogus=1))
        self.assertIn("INVALID_PAGE_ID", self.err("notion_read", page="not a page"))
        self.assertEqual(self.tools.call("nope", {}), ("UNKNOWN_TOOL: nope", True))

    def test_headings_traversal_nested_pagination_skips_and_sanitizes(self):
        def hblock(bid, level, rich_text, has_children=False):
            return {"id": bid, "type": f"heading_{level}", "has_children": has_children,
                    f"heading_{level}": {"rich_text": rich_text}}

        h1_id = "10000000-0000-4000-8000-000000000001"
        tog_id = "20000000-0000-4000-8000-000000000002"
        h2_id = "30000000-0000-4000-8000-000000000003"
        h3_id = "40000000-0000-4000-8000-000000000004"
        h4_id = "50000000-0000-4000-8000-000000000005"
        child_page_id = "60000000-0000-4000-8000-000000000006"
        child_db_id = "70000000-0000-4000-8000-000000000007"
        para_id = "80000000-0000-4000-8000-000000000008"

        self.store.upsert_page(PID, title="Class Doc")
        self.fake.set_block_pages(
            PID,
            [
                hblock(h1_id.upper(), 1, [{"plain_text": "Overview"}]),
                {"id": para_id, "type": "paragraph", "has_children": False, "paragraph": {"rich_text": []}},
                {"id": tog_id, "type": "toggle", "has_children": True, "toggle": {"rich_text": [{"plain_text": "T"}]}},
            ],
            [
                {"id": child_page_id, "type": "child_page", "has_children": True, "child_page": {"title": "Sub"}},
                {"id": child_db_id, "type": "child_database", "has_children": True, "child_database": {"title": "DB"}},
                hblock(h4_id, 4, [{"plain_text": "Line1\r\nLine2\tCol\n\nEnd"}]),
            ],
        )
        # Toggle contains a toggleable heading_2 which itself contains a paginated heading_3.
        self.fake.set_block_pages(
            tog_id,
            [hblock(h2_id, 2, [{"plain_text": "Methods "}, {"type": "text", "text": {"content": "(Public)"}}],
                    has_children=True)],
        )
        self.fake.set_block_pages(
            h2_id,
            [{"id": "90000000-0000-4000-8000-000000000009", "type": "paragraph", "has_children": False}],
            [hblock(h3_id, 3, [{"type": "text", "text": {"content": "Tick()"}}])],
        )
        # Ensure child_page and child_database have headings that MUST NOT be visited.
        self.fake.set_block_pages(child_page_id, [hblock("aaaaaaaa-0000-4000-8000-000000000001", 1, [{"plain_text": "NO"}])])
        self.fake.set_block_pages(child_db_id, [hblock("bbbbbbbb-0000-4000-8000-000000000001", 1, [{"plain_text": "NO2"}])])

        text = self.ok("notion_read", page=f"https://app.notion.com/p/{PID}", headings=True)
        expected = (
            f"page: {PID} | title: Class Doc | mode: headings | count: 4\n---\n"
            f"{h1_id.replace('-', '')}\theading_1\tOverview\n"
            f"{h2_id.replace('-', '')}\theading_2\tMethods (Public)\n"
            f"{h3_id.replace('-', '')}\theading_3\tTick()\n"
            f"{h4_id.replace('-', '')}\theading_4\tLine1 Line2 Col End"
        )
        self.assertEqual(text, expected)
        for line in text.split("\n---\n", 1)[1].splitlines():
            self.assertEqual(len(line.split("\t")), 3)
        fetched_ids = [c[1] for c in self.fake.calls if c[0] == "get_block_children"]
        self.assertNotIn(normalize_page_id(child_page_id), fetched_ids)
        self.assertNotIn(normalize_page_id(child_db_id), fetched_ids)
        self.assertEqual(self.fake.count("get_page"), 0)
        self.assertEqual(self.fake.count("get_page_markdown"), 0)

    def test_headings_cycle_guard_and_empty_and_404(self):
        tog1 = "21000000-0000-4000-8000-000000000001"
        tog2 = "22000000-0000-4000-8000-000000000002"
        h1 = "23000000-0000-4000-8000-000000000003"
        dashed_pid = f"{PID[:8]}-{PID[8:12]}-{PID[12:16]}-{PID[16:20]}-{PID[20:]}"
        self.fake.set_block_pages(PID, [
            {"id": tog1, "type": "toggle", "has_children": True},
            {"id": h1, "type": "heading_2", "has_children": False, "heading_2": {"rich_text": [{"plain_text": "Once"}]}},
            {"id": h1.replace("-", ""), "type": "heading_2", "has_children": False,
             "heading_2": {"rich_text": [{"plain_text": "Dup"}]}},
        ])
        self.fake.set_block_pages(tog1, [
            {"id": tog2, "type": "toggle", "has_children": True},
            {"id": dashed_pid, "type": "toggle", "has_children": True},
        ])
        self.fake.set_block_pages(tog2, [
            {"id": tog1, "type": "toggle", "has_children": True},
        ])
        text = self.ok("notion_read", page=PID, headings=True)
        self.assertEqual(text, f"page: {PID} | title: - | mode: headings | count: 1\n---\n"
                               f"{h1.replace('-', '')}\theading_2\tOnce")

        # Empty headings
        self.fake.add_page(PID2, "No headings here", title="Plain")
        self.store.upsert_page(PID2, title="Plain")
        empty = self.ok("notion_read", page=PID2, headings=True)
        self.assertEqual(empty, f"page: {PID2} | title: Plain | mode: headings | count: 0\n---\n(no headings)")

        # 404 -> NOT_FOUND_OR_UNSHARED
        not_found = self.err("notion_read", page=PID3, headings=True)
        self.assertIn(f'NOT_FOUND_OR_UNSHARED: Page {PID3} not accessible by bot "Test Bot"', not_found)
        self.assertEqual(self.store.get_page(PID3)["rest_access"], "denied")

    def test_headings_exclusivity_and_output_cap(self):
        for kwargs in (
            {"at": "s1"},
            {"find": "x"},
            {"since": "0123456789ab"},
            {"full": True},
            {"cursor": "0123456789ab.10"},
            {"file": True},
            {"rev": "0123456789ab"},
            {"lines": True},
        ):
            self.assertIn("INVALID_ARGS", self.err("notion_read", page=PID, headings=True, **kwargs), kwargs)
        self.assertIn("INVALID_ARGS", self.err("notion_read", page=[PID], headings=True))
        self.assertIn("INVALID_ARGS", self.err("notion_read", page=[PID, PID2], headings=True))

        # Output ceiling <= 45,000 UTF-16 chars
        many = [
            {"id": f"{i:032x}", "type": "heading_4", "has_children": False,
             "heading_4": {"rich_text": [{"plain_text": f"Function_{i}_" + "x" * 120}]}}
            for i in range(1, 500)
        ]
        self.fake.set_block_pages(PID, many)
        text = self.ok("notion_read", page=PID, headings=True)
        self.assertLessEqual(utf16_len(text), MAX_OUTPUT_UTF16)
        self.assertIn("mode: headings | count: 499", text)
        self.assertIn("[truncated: heading list exceeded", text)
        self.assertNotIn("at='<section>'", text)
        self.assertNotIn("full=true", text)


class EditTests(ToolsTestCase):
    def test_fast_forward_and_zero_post_write_get(self):
        self.fake.add_page(PID, TEXT_DOC)
        rev, _ = self.read_rev()
        gets, metas = self.fake.count("get_page_markdown"), self.fake.count("get_page")
        text = self.ok("notion_edit", page=PID, rev=rev, ops=[{"find": "Beta line", "text": "Beta edited"}])
        self.assertIn("EDITED", text)
        self.assertIn("merge: fast_forward | patches: 1 | updates: 1 | warnings: 0", text)
        self.assertEqual(self.fake.count("get_page_markdown"), gets + 1)  # fresh R only
        self.assertEqual(self.fake.count("get_page"), metas)
        payload = self.fake.payloads()[0]
        self.assertEqual(payload["update_content"]["content_updates"], [{"old_str": "Beta line", "new_str": "Beta edited"}])
        self.assertFalse(payload["update_content"]["allow_deleting_content"])
        new_rev = canonicalize_markdown(TEXT_DOC.replace("Beta line", "Beta edited")).rev
        self.assertIn(f"rev: {rev} -> {new_rev}", text)
        page = self.store.get_page(PID)
        self.assertEqual((page["latest_rev"], page["rest_access"]), (new_rev, "write"))
        receipt = self.store.get_receipt(re.search(r"receipt: (\w+)", text).group(1))
        self.assertEqual((receipt["base_rev"], receipt["after_rev"]), (rev, new_rev))
        calls = len(self.fake.calls)
        self.assertIn("Beta edited", self.ok("notion_read", page=PID, rev=new_rev))
        self.assertEqual(len(self.fake.calls), calls)

    def test_three_way_auto_merge(self):
        self.fake.add_page(PID, TEXT_DOC)
        rev, _ = self.read_rev()
        self.fake.remote_edit(PID, "Gamma one", "Gamma remote")
        text = self.ok("notion_edit", page=PID, rev=rev, ops=[{"find": "Alpha line", "text": "Alpha local"}])
        self.assertIn("merge: merged", text)
        self.assertIn("auto_merged:\n- s2 ", text)
        raw = self.fake.page(PID)["raw"]
        self.assertIn("Alpha local", raw)
        self.assertIn("Gamma remote", raw)

    def test_overlap_conflict_sends_nothing(self):
        self.fake.add_page(PID, TEXT_DOC)
        rev, _ = self.read_rev()
        self.fake.remote_edit(PID, "Beta line", "Beta remote")
        text = self.err("notion_edit", page=PID, rev=rev, ops=[{"find": "Beta line", "text": "Beta local"}])
        self.assertIn("CONFLICT", text)
        self.assertIn("Beta remote", text)
        new_rev = canonicalize_markdown(TEXT_DOC.replace("Beta line", "Beta remote")).rev
        self.assertIn(f"new_rev: {new_rev}", text)
        self.assertEqual(self.fake.count("patch_page_markdown"), 0)
        self.assertIsNotNone(self.store.get_snapshot(PID, new_rev))

    def test_preview_skips_lock_and_write(self):
        self.fake.add_page(PID, TEXT_DOC)
        rev, _ = self.read_rev()
        with PageLock(self.store.locks_dir, PID):
            text = self.ok("notion_edit", page=PID, rev=rev, preview=True, title="T2",
                           ops=[{"find": "Alpha line", "text": "Alpha preview"}])
        self.assertIn("PREVIEW", text)
        self.assertIn("lint: ok | patches: 1 | updates: 1", text)
        self.assertIn("+Alpha preview", text)
        self.assertIn("title: would set 'T2'", text)
        self.assertEqual(self.fake.count("patch_page_markdown"), 0)
        self.assertEqual(self.fake.count("patch_page_properties"), 0)

    def test_checkout_file_push(self):
        self.fake.add_page(PID, TEXT_DOC)
        text = self.ok("notion_read", page=PID, file=True)
        path = Path(re.search(r"^file: (.+)$", text, re.M).group(1))
        cid = re.search(r"checkout_id: (\w+)", text).group(1)
        path.write_text(path.read_text(encoding="utf-8").replace("- two", "- two\n- three"), encoding="utf-8")
        out = self.ok("notion_edit", page=PID, file=str(path))
        self.assertIn("EDITED", out)
        self.assertIn("- three", self.fake.page(PID)["raw"])
        self.assertIsNotNone(self.store.get_checkout(cid)["pushed_at"])
        self.assertIn("CHECKOUT_MISMATCH", self.err("notion_edit", page=PID2, file=str(path)))
        self.assertIn("INVALID_ARGS", self.err("notion_edit", page=PID, file=str(path), ops=[{"find": "a", "text": "b"}]))
        bad = Path(self._tmp.name) / "bad.md"
        bad.write_text("no header\nbody", encoding="utf-8")
        self.assertIn("CHECKOUT_INVALID", self.err("notion_edit", page=PID, file=str(bad)))

    def test_title_only_and_with_ops(self):
        self.fake.add_page(PID, TEXT_DOC)
        text = self.ok("notion_edit", page=PID, title="Renamed")
        self.assertIn("title: set to 'Renamed'", text)
        self.assertEqual(self.fake.page(PID)["title"], "Renamed")
        self.assertEqual(self.store.get_page(PID)["title"], "Renamed")
        rev, _ = self.read_rev()
        text = self.ok("notion_edit", page=PID, rev=rev, title="Again", ops=[{"find": "two", "text": "2"}])
        self.assertIn("title: set to 'Again'", text)
        self.assertEqual(self.fake.count("patch_page_properties"), 2)
        self.assertIn("REV_REQUIRED", self.err("notion_edit", page=PID, ops=[{"find": "a", "text": "b"}]))
        self.assertIn("INVALID_ARGS", self.err("notion_edit", page=PID))

    def test_move_plus_caption_two_steps_with_rotated_handles(self):
        self.fake.add_page(PID, image_doc(s3_url()))
        rev, _ = self.read_rev()
        handle = list(self.store.get_snapshot(PID, rev)["handles"])[0]
        new_img = f'<image source="{handle}">\nNew cap\n</image>'
        text = self.ok("notion_edit", page=PID, rev=rev,
                       ops=[{"at": "b3", "delete": True}, {"after": "M2 para", "text": new_img}])
        self.assertIn("patches: 2", text)
        p1, p2 = self.fake.payloads()
        self.assertNotIn("New cap", json.dumps(p1))
        step2_old = p2["update_content"]["content_updates"][0]["old_str"]
        self.assertIn("Old cap", step2_old)
        # Step 2 must use the URL signature rotated by the Step 1 response, not the pre-PATCH GET.
        self.assertIn(f"X-Amz-Signature=sig{self.fake.counter - 1}", step2_old)
        self.assertNotIn("\u27e8file:", json.dumps([p1, p2]))
        raw = self.fake.page(PID)["raw"]
        self.assertLess(raw.index("M2 para"), raw.index("New cap"))
        self.assertNotIn("Old cap", raw)

    def test_split_step_rebases_on_diverged_step1_response(self):
        self.fake.add_page(PID, image_doc(s3_url()))
        rev, _ = self.read_rev()
        handle = list(self.store.get_snapshot(PID, rev)["handles"])[0]
        self.fake.after_patch = lambda page: page.update(raw=page["raw"].replace("Intro para", "Intro remote"))
        text = self.ok("notion_edit", page=PID, rev=rev, ops=[
            {"at": "b3", "delete": True}, {"after": "M2 para", "text": f'<image source="{handle}">\nNew cap\n</image>'}])
        self.assertIn("patches: 2", text)
        raw = self.fake.page(PID)["raw"]
        self.assertIn("Intro remote", raw)
        self.assertIn("New cap", raw)

    def test_race_recovery_once(self):
        self.fake.add_page(PID, TEXT_DOC)
        rev, _ = self.read_rev()
        self.fake.on_patch = lambda page: page.update(raw=page["raw"].replace("Gamma one", "Gamma racer"))
        self.fake.patch_script = [("raise", race_error())]
        text = self.ok("notion_edit", page=PID, rev=rev, ops=[{"find": "Alpha line", "text": "Alpha local"}])
        self.assertIn("retried: 1", text)
        self.assertEqual(self.fake.count("patch_page_markdown"), 2)
        raw = self.fake.page(PID)["raw"]
        self.assertIn("Alpha local", raw)
        self.assertIn("Gamma racer", raw)

    def test_race_warnings_then_noop(self):
        self.fake.add_page(PID, TEXT_DOC)
        rev, _ = self.read_rev()
        self.fake.patch_script = [("warn", ["content partially applied"])]
        text = self.ok("notion_edit", page=PID, rev=rev, ops=[{"find": "Alpha line", "text": "Alpha local"}])
        self.assertIn("retried: 1", text)
        self.assertEqual(self.fake.count("patch_page_markdown"), 1)

    def test_race_second_failure_stops(self):
        self.fake.add_page(PID, TEXT_DOC)
        rev, _ = self.read_rev()
        self.fake.patch_script = [("raise", race_error()), ("raise", race_error())]
        text = self.err("notion_edit", page=PID, rev=rev, ops=[{"find": "Alpha line", "text": "Alpha local"}])
        self.assertIn("RACE_RETRY_FAILED", text)
        self.assertIn("Latest rev:", text)
        self.assertEqual(self.fake.count("patch_page_markdown"), 2)

    def test_patch_uncertain_rereads_without_resend(self):
        self.fake.add_page(PID, TEXT_DOC)
        rev, _ = self.read_rev()
        self.fake.patch_script = [("uncertain", PatchUncertainError(
            "PATCH_UNCERTAIN: PATCH /v1/pages/x/markdown may or may not have been applied (TimeoutError); "
            "re-read the page before retrying.", method="PATCH"))]
        gets = self.fake.count("get_page_markdown")
        text = self.err("notion_edit", page=PID, rev=rev, ops=[{"find": "Alpha line", "text": "Alpha local"}])
        self.assertIn("PATCH_UNCERTAIN", text)
        self.assertIn("already matches the intended edit", text)
        new_rev = canonicalize_markdown(TEXT_DOC.replace("Alpha line", "Alpha local")).rev
        self.assertIn(f"Current rev: {new_rev}", text)
        self.assertEqual(self.fake.count("patch_page_markdown"), 1)
        self.assertEqual(self.fake.count("get_page_markdown"), gets + 2)
        self.assertIsNotNone(self.store.get_snapshot(PID, new_rev))

    def test_transcript_readonly(self):
        doc = TEXT_DOC + "\n\n<meeting-notes-section-transcript>\nSpeaker: hi\n</meeting-notes-section-transcript>"
        self.fake.add_page(PID, doc)
        rev, _ = self.read_rev()
        gets = self.fake.count("get_page_markdown")
        text = self.err("notion_edit", page=PID, rev=rev, ops=[{"find": "Alpha line", "text": "x"}])
        self.assertIn("TRANSCRIPT_READONLY", text)
        self.assertEqual(self.fake.count("get_page_markdown"), gets)

    def test_delete_guard(self):
        self.fake.add_page(PID, TEXT_DOC)
        rev, _ = self.read_rev()
        gets = self.fake.count("get_page_markdown")
        text = self.err("notion_edit", page=PID, rev=rev, ops=[{"at": "s1", "delete": True}])
        self.assertIn("DELETE_GUARD", text)
        self.assertEqual(self.fake.count("get_page_markdown"), gets)
        self.assertEqual(self.fake.count("patch_page_markdown"), 0)
        self.ok("notion_edit", page=PID, rev=rev, ops=[{"at": "s1", "delete": True}], allow_delete=True)
        self.assertTrue(self.fake.payloads()[0]["update_content"]["allow_deleting_content"])

    def test_op_errors(self):
        self.fake.add_page(PID, TEXT_DOC)
        rev, _ = self.read_rev()
        self.assertIn("OVERLAPPING_OPS", self.err("notion_edit", page=PID, rev=rev, ops=[
            {"find": "Alpha line", "text": "x"}, {"find": "Alpha", "text": "y"}]))
        self.assertIn("NOT_FOUND", self.err("notion_edit", page=PID, rev=rev, ops=[{"find": "zzz", "text": "y"}]))
        self.assertIn("UNCLOSED_TAG", self.err("notion_edit", page=PID, rev=rev, ops=[
            {"find": "Alpha line", "text": "<toggle>\nopen"}]))
        self.assertEqual(self.fake.count("patch_page_markdown"), 0)


class CreateTests(ToolsTestCase):
    def test_lint_rejects_before_create(self):
        text = self.err("notion_create", parent=PID, title="New", markdown="<callout>\nnever closed")
        self.assertIn("UNCLOSED_TAG", text)
        self.assertEqual(self.fake.count("create_page"), 0)
        self.assertIn("INVALID_ARGS", self.err("notion_create", parent=PID, title="New", markdown="a", file="b"))

    def test_create_success_stores_snapshot(self):
        body = "# Hello\n\nWorld"
        text = self.ok("notion_create", parent=f"https://www.notion.so/Parent-{PID}", title="New", markdown=body)
        new_id = "aaaaaaaabbbb4ccc8dddeeeeeeeeeeee"
        rev = canonicalize_markdown(body).rev
        self.assertEqual(text, f"CREATED page: {new_id} | title: New | rev: {rev} | url: https://www.notion.so/{new_id}")
        self.assertEqual(self.fake.calls[0], ("create_page", PID, "New", body))
        self.assertEqual(self.store.get_snapshot(new_id, rev)["canonical_md"], body)
        self.assertEqual(self.store.get_page(new_id)["rest_access"], "write")

    def test_create_from_file(self):
        path = Path(self._tmp.name) / "body.md"
        path.write_bytes("Line one\r\n\r\nLine two".encode("utf-8"))
        self.ok("notion_create", parent=PID, title="F", file=str(path))
        self.assertEqual(self.fake.calls[0][3], "Line one\n\nLine two")

    def test_database_parent_redirect(self):
        self.fake.create_error = NotionAPIError(
            "NOTION_API_ERROR: POST /v1/pages -> HTTP 400 validation_error: parent is a database, not a page",
            status=400, code="validation_error")
        self.assertIn("DB_PARENT_USE_NATIVE", self.err("notion_create", parent=PID, title="Row"))
        text = self.err("notion_create", parent=f"https://www.notion.so/{PID}?v=1234", title="Row")
        self.assertIn("mcp__notion__notion-create-pages", text)
        self.assertEqual(self.fake.count("create_page"), 1)


class MCPServerTests(unittest.TestCase):
    def test_schema_budget(self):
        size = len(json.dumps(TOOLS, separators=(",", ":")).encode("utf-8"))
        self.assertLessEqual(size, 3500)
        self.assertEqual([t["name"] for t in TOOLS], ["notion_read", "notion_edit", "notion_create", "notion_file"])
        self.assertEqual(INSTRUCTIONS.count("\n"), 0)
        self.assertLessEqual(len(INSTRUCTIONS), 96)

    def test_in_process_dispatch(self):
        fake = FakeNotion()
        fake.add_page(PID, TEXT_DOC)
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(tmp)
            server = MCPServer(lambda: NotionTools(fake, store))
            init = server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                  "params": {"protocolVersion": "2025-03-26"}})
            self.assertEqual(init["result"]["protocolVersion"], "2025-03-26")
            self.assertEqual(init["result"]["instructions"], INSTRUCTIONS)
            self.assertIsNone(server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))
            self.assertEqual(server.handle({"jsonrpc": "2.0", "id": 2, "method": "nope"})["error"]["code"], -32601)
            listed = server.handle({"jsonrpc": "2.0", "id": 20, "method": "tools/list"})["result"]["tools"]
            self.assertIn("headings", listed[0]["inputSchema"]["properties"])
            res = server.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                 "params": {"name": "notion_read", "arguments": {"page": PID}}})["result"]
            self.assertFalse(res["isError"])
            self.assertTrue(res["content"][0]["text"].endswith(TEXT_DOC))
            h_id = "c1c2c3c4-0000-4000-8000-000000000001"
            fake.set_block_pages(PID, [{"id": h_id, "type": "heading_4", "has_children": False,
                                        "heading_4": {"rich_text": [{"plain_text": "Update()"}]}}])
            hres = server.handle({"jsonrpc": "2.0", "id": 30, "method": "tools/call",
                                  "params": {"name": "notion_read", "arguments": {"page": PID, "headings": True}}})["result"]
            self.assertFalse(hres["isError"])
            self.assertIn(f"mode: headings | count: 1\n---\n{h_id.replace('-', '')}\theading_4\tUpdate()",
                          hres["content"][0]["text"])
            fake.get_page_error = RuntimeError("bug")
            with mock.patch("server.mcp_server._log") as log:
                res = server.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                                     "params": {"name": "notion_read", "arguments": {"page": PID}}})["result"]
            self.assertIn("RuntimeError: bug", log.call_args.args[0])
            self.assertTrue(res["isError"])
            self.assertIn("INTERNAL_ERROR: RuntimeError: bug", res["content"][0]["text"])
            server.close()

    def test_stdio_subprocess(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(tmp)
            canon = canonicalize_markdown("# 한글 제목\n\nBody ✓")
            save_snapshot(store, PID, canon, "rest")
            store.upsert_page(PID, title="Seeded", latest_rev=canon.rev)
            store.close()
            env = {k: v for k, v in os.environ.items()
                   if k not in ("NOTION_TOKEN", "NOTION_TOKEN_FILE")}
            env["MIXDOG_PLUGIN_DATA"] = tmp
            msgs = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "ping"},
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                 "params": {"name": "notion_read", "arguments": {"page": PID, "rev": canon.rev}}},
                {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                 "params": {"name": "notion_read", "arguments": {"page": PID2}}},
            ]
            stdin = "\n".join(json.dumps(m, ensure_ascii=False) for m in msgs) + "\nnot json\n"
            proc = subprocess.run([sys.executable, str(ROOT / "server" / "mcp_server.py")], input=stdin.encode("utf-8"),
                                  capture_output=True, env=env, timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
            lines = proc.stdout.decode("utf-8").split("\n")
            self.assertEqual(lines[-1], "")
            replies = [json.loads(line) for line in lines[:-1]]
            self.assertEqual([r.get("id") for r in replies], [1, 2, 3, 4, 5, None])
            self.assertEqual(replies[0]["result"]["serverInfo"]["name"], "mixdog-notion")
            self.assertEqual(replies[1]["result"]["tools"], json.loads(json.dumps(TOOLS)))
            self.assertEqual(replies[2]["result"], {})
            read = replies[3]["result"]
            self.assertFalse(read["isError"])
            self.assertIn("page: " + PID + " | title: Seeded", read["content"][0]["text"])
            self.assertTrue(read["content"][0]["text"].endswith("# 한글 제목\n\nBody ✓"))
            auth = replies[4]["result"]
            self.assertTrue(auth["isError"])
            self.assertTrue(auth["content"][0]["text"].startswith("AUTH_ERROR"))
            self.assertEqual(replies[5]["error"]["code"], -32700)


if __name__ == "__main__":
    unittest.main()
