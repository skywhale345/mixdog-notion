import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from server.handles import canonicalize_markdown  # noqa: E402
from server.parser import MAX_OUTPUT_UTF16, utf16_len  # noqa: E402
from server.store import StateStore  # noqa: E402
from server.tools import NotionTools  # noqa: E402
from test_tools_mcp import FILE_ID, NATIVE_URL, PID, FakeNotion, big_doc, image_doc, s3_url  # noqa: E402

HOOK = ROOT / "scripts" / "hook_post_fetch.py"
ACCOUNT = "(Notion account: someone@example.com)"


def fetch_text(content, pid=PID, title="Native Page"):
    url = f"https://www.notion.so/{pid}"
    return (f'Here is the result of "view" for the Page with URL {url} as of 2026-12-19T10:00:00.000Z:\n'
            f'<page url="{url}">\n<properties>\n{{"title":"{title}"}}\n</properties>\n'
            f"<content>\n{content}\n</content>\n</page>")


def fetch_payload(content=None, *, data=None, tool="mcp__notion__notion-fetch", footer=ACCOUNT):
    if data is None:
        data = {"metadata": {"type": "page"}, "title": "Native Page", "url": f"https://www.notion.so/{PID}",
                "page_last_edited_at": "2026-12-19T10:00:00.000Z", "text": fetch_text(content)}
    response = json.dumps(data, ensure_ascii=False) + ("\n" + footer if footer else "")
    return {"session_id": "s1", "hook_event_name": "PostToolUse", "tool_name": tool,
            "tool_input": {"id": PID}, "tool_response": response}


class HookTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data_dir = self._tmp.name

    def run_hook(self, payload):
        raw = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        env = dict(os.environ, MIXDOG_PLUGIN_DATA=self.data_dir)
        proc = subprocess.run([sys.executable, str(HOOK)], input=raw, capture_output=True, env=env, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        return proc.stdout.decode("utf-8")

    def output(self, payload):
        out = json.loads(self.run_hook(payload))
        self.assertEqual(set(out), {"hookSpecificOutput"})
        spec = out["hookSpecificOutput"]
        self.assertEqual(spec["hookEventName"], "PostToolUse")
        text = spec["updatedToolOutput"]
        self.assertLessEqual(utf16_len(text), MAX_OUTPUT_UTF16)
        return text

    def open_store(self):
        store = StateStore(self.data_dir)
        self.addCleanup(store.close)
        return store

    def assert_fail_open(self, payload):
        self.assertEqual(self.run_hook(payload), "")
        store = self.open_store()
        self.assertEqual(store.list_snapshot_revs(PID), [])


class HookTests(HookTestCase):
    def test_small_page_inline_and_native_snapshot(self):
        content = image_doc(NATIVE_URL, "Native caption")
        text = self.output(fetch_payload(content))
        canon = canonicalize_markdown(content)
        self.assertEqual(canon.rev, canonicalize_markdown(image_doc(s3_url(), "Native caption")).rev)
        self.assertEqual(text, f"page: {PID} | title: Native Page | rev: {canon.rev} | source: native | "
                               f"edited: 2026-12-19T10:00:00.000Z\n{ACCOUNT}\n---\n{canon.canonical_md}")
        self.assertNotIn("notion-file-block://", text)
        store = self.open_store()
        snap = store.get_snapshot(PID, canon.rev)
        self.assertEqual((snap["source"], snap["has_transcript"]), ("native", False))
        self.assertEqual(snap["canonical_md"], canon.canonical_md)
        self.assertEqual(store.get_page(PID)["title"], "Native Page")

    def test_large_page_outline(self):
        content = big_doc(sections=40)
        text = self.output(fetch_payload(content))
        rev = canonicalize_markdown(content).rev
        self.assertIn(f"Use notion_read(page='{PID}', rev='{rev}', at='<section>') to read sections.", text)
        self.assertIn("outline: 40 sections", text)
        self.assertIn("--- preview ---", text)
        self.assertLess(len(text), len(content))
        self.assertIsNotNone(self.open_store().get_snapshot(PID, rev))

    def test_fail_open_database(self):
        self.assert_fail_open(fetch_payload(data={
            "metadata": {"type": "database"}, "title": "DB", "url": f"https://www.notion.so/{PID}",
            "text": f'<database url="https://www.notion.so/{PID}">\n<data-source/>\n</database>'}))

    def test_fail_open_user(self):
        self.assert_fail_open(fetch_payload(data={
            "metadata": {"type": "user"}, "title": "Someone", "url": "user://1234",
            "text": '<user id="1234" name="Someone"/>'}))

    def test_fail_open_docs(self):
        self.assert_fail_open(fetch_payload(data={
            "title": "Docs", "url": "notion://docs/enhanced-markdown-spec", "text": "# Notion Markdown\n\nSpec"}))

    def test_fail_open_error_and_malformed(self):
        self.assert_fail_open(fetch_payload("x") | {"tool_response": "Error: object_not_found"})
        self.assert_fail_open(b"{not json")
        self.assert_fail_open(fetch_payload(image_doc(NATIVE_URL)) | {"tool_response": {"content": []}})
        self.assert_fail_open(fetch_payload(image_doc(NATIVE_URL), tool="mcp__notion__notion-search"))
        self.assert_fail_open(fetch_payload(data={"metadata": {"type": "page"}, "url": f"https://www.notion.so/{PID}",
                                                  "text": f'<page url="x">\n<content>\nunterminated'}))

    def test_transcript_snapshot_blocks_edit(self):
        content = "Notes\n\n<meeting-notes-section-transcript>\nSpeaker: hi\n</meeting-notes-section-transcript>"
        text = self.output(fetch_payload(content))
        rev = re.search(r"rev: (\w+)", text).group(1)
        store = self.open_store()
        self.assertTrue(store.get_snapshot(PID, rev)["has_transcript"])
        fake = FakeNotion()
        out, is_error = NotionTools(fake, store).call(
            "notion_edit", {"page": PID, "rev": rev, "ops": [{"find": "Notes", "text": "N"}]})
        self.assertTrue(is_error)
        self.assertIn("TRANSCRIPT_READONLY", out)
        self.assertEqual(fake.calls, [])

    def test_native_to_rest_cross_flow_has_no_false_conflict(self):
        native = image_doc(NATIVE_URL, "Native caption")
        rev = re.search(r"rev: (\w+)", self.output(fetch_payload(native))).group(1)
        store = self.open_store()
        fake = FakeNotion()
        tools = NotionTools(fake, store)

        text, is_error = tools.call("notion_read", {"page": PID, "rev": rev, "at": "b3"})
        self.assertFalse(is_error, text)
        self.assertIn("source: native", text)
        self.assertIn("Native caption", text)
        self.assertEqual(fake.calls, [])  # offline

        fake.add_page(PID, image_doc(s3_url("sig7"), "Native caption"))
        text, is_error = tools.call("notion_edit", {"page": PID, "rev": rev,
                                                    "ops": [{"find": "Native caption", "text": "Edited caption"}]})
        self.assertFalse(is_error, text)
        self.assertIn("merge: fast_forward | patches: 1", text)
        payload = json.dumps(fake.payloads())
        self.assertIn("X-Amz-Signature=sig", payload)
        self.assertNotIn("notion-file-block://", payload)
        raw = fake.page(PID)["raw"]
        self.assertIn("Edited caption", raw)
        self.assertIn(f"/{FILE_ID}/pic.png?", raw)
        self.assertEqual(store.get_snapshot(PID, rev)["source"], "rest")  # fresh R upgraded the native row


if __name__ == "__main__":
    unittest.main()
