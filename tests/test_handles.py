import hashlib
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server.handles import (  # noqa: E402
    HANDLE_RE,
    canonicalize_markdown,
    expand_handles,
    extract_handles,
    parse_file_url,
    redact_signed_urls,
    UnknownHandleError,
)

SPACE = "f1a2b3c4-0000-4000-8000-000000000001"
FILE = "9e8d7c6b-1111-4222-8333-444455556666"
BLOCK = "a1b2c3d4-e5f6-4000-8000-000000000002"
NAME = "Screenshot 2026-12-19.png"


def rest_url(sig="abc123", date="20261219T164800Z", fragment=True, name="Screenshot%202026-12-19.png"):
    url = (
        f"https://prod-files-secure-apne2.s3.ap-northeast-2.amazonaws.com/{SPACE}/{FILE}/{name}"
        "?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Content-Sha256=UNSIGNED-PAYLOAD"
        f"&X-Amz-Credential=ASIAXYZ%2F20261219%2Fap-northeast-2%2Fs3%2Faws4_request&X-Amz-Date={date}"
        f"&X-Amz-Expires=3600&X-Amz-Security-Token=IQoJb3JpZ2luX2VjE{sig}&X-Amz-Signature={sig}"
        f"&X-Id=GetObject&x-notion-signing-id=sid{sig}&x-notion-source=api"
    )
    if fragment:
        url += f"#notion_record=block.{BLOCK}.{SPACE}"
    return url


NATIVE_URL = f"notion-file-block://{BLOCK}/{FILE}?space_id={SPACE}&name=Screenshot%202026-12-19.png"


def page(url):
    return f"# Title\n\nIntro text\n\n<image source=\"{url}\">\nMy caption\n</image>\n\nAfter\n"


class HandleKeyTests(unittest.TestCase):
    def test_rest_and_native_share_handle_and_rev(self):
        rest = canonicalize_markdown(page(rest_url()))
        native = canonicalize_markdown(page(NATIVE_URL))
        self.assertEqual(rest.canonical_md, native.canonical_md)
        self.assertEqual(rest.rev, native.rev)
        self.assertEqual(list(rest.handles), list(native.handles))
        handle = list(rest.handles)[0]
        key = hashlib.sha256(f"{SPACE}/{FILE}/{BLOCK}".encode()).hexdigest()[:8]
        self.assertEqual(handle, f"\u27e8file:{key}:Screenshot_2026-12-19.png\u27e9")
        self.assertTrue(HANDLE_RE.fullmatch(handle))

    def test_hyphenless_native_ids_match_rest(self):
        native = NATIVE_URL.replace(BLOCK, BLOCK.replace("-", "")).replace(FILE, FILE.replace("-", ""))
        self.assertEqual(parse_file_url(native).handle, parse_file_url(rest_url()).handle)

    def test_t5_native_vs_rest_page_identical(self):
        body = (
            '<toggle heading="h2" color="gray_background">\nSection\n\n<mention url="user://u1" /> said hi\n</toggle>\n\n'
            "{img}\n\n| a | b |\n| - | - |\n| 1 | 2 |\n"
        )
        rest = canonicalize_markdown(body.format(img=f'<image source="{rest_url()}">\ncap\n</image>'))
        native = canonicalize_markdown(body.format(img=f'<image source="{NATIVE_URL}">\ncap\n</image>'))
        self.assertEqual((rest.canonical_md, rest.rev), (native.canonical_md, native.rev))
        self.assertEqual(next(iter(native.handles.values()))["source"], "native")

    def test_rest_metadata_keeps_fragment(self):
        url = rest_url()
        res = canonicalize_markdown(page(url))
        info = next(iter(res.handles.values()))
        self.assertEqual(info["raw_url"], url)
        self.assertIn("#notion_record=block.", info["raw_url"])
        self.assertEqual(info["block_id"], BLOCK)
        self.assertEqual(info["space_id"], SPACE)
        self.assertEqual(info["file_id"], FILE)
        self.assertEqual(info["name"], NAME)

    def test_t3_rotating_signatures_same_rev(self):
        a = canonicalize_markdown(page(rest_url(sig="aaa", date="20261219T164800Z")))
        b = canonicalize_markdown(page(rest_url(sig="bbb", date="20261219T165900Z")))
        self.assertEqual(a.rev, b.rev)
        self.assertNotEqual(next(iter(a.handles.values()))["raw_url"], next(iter(b.handles.values()))["raw_url"])

    def test_fallback_without_notion_record(self):
        url = rest_url(fragment=False, name="report.pdf")
        res = canonicalize_markdown(f'<pdf source="{url}">Doc</pdf>')
        handle = next(iter(res.handles))
        path = f"/{SPACE}/{FILE}/report.pdf"
        self.assertEqual(handle, f"\u27e8file:{hashlib.sha256(path.encode()).hexdigest()[:8]}:report.pdf\u27e9")
        self.assertEqual(res.handles[handle]["source"], "rest-fallback")

    def test_expires_signature_style_detected(self):
        url = "https://s3.example.com/a/b/c.mp3?Expires=1700000000&Signature=zzz&Key-Pair-Id=K"
        self.assertIsNotNone(parse_file_url(url))

    def test_crlf_normalized(self):
        res = canonicalize_markdown("a\r\nb\rc")
        self.assertEqual(res.canonical_md, "a\nb\nc")
        self.assertEqual(res.rev, hashlib.sha256(b"a\nb\nc").hexdigest()[:12])

    def test_transcript_flag(self):
        self.assertTrue(canonicalize_markdown(
            "<meeting-notes-section-transcript>x</meeting-notes-section-transcript>").has_transcript)
        self.assertFalse(canonicalize_markdown("plain").has_transcript)


class PreservationTests(unittest.TestCase):
    def test_non_file_urls_untouched(self):
        md = (
            '<mention url="https://www.notion.so/workspace/Design-a1b2c3d4e5f640008000000000000001">Design</mention>\n'
            '<page url="https://app.notion.com/p/a1b2c3d4e5f640008000000000000001">Child</page>\n'
            '<mention url="user://1234" />\n'
            '<date start="2026-12-19" />\n'
            "[docs](https://developers.notion.com/reference?version=2026-12-01#intro)\n"
            "https://example.com/a(b)c?q=1\n"
            "![x](https://images.unsplash.com/photo.jpg?w=200)\n"
        )
        res = canonicalize_markdown(md)
        self.assertEqual(res.canonical_md, md)
        self.assertEqual(res.handles, {})

    def test_markdown_link_signed_url(self):
        md = f"![cap]({rest_url()})"
        res = canonicalize_markdown(md)
        self.assertTrue(res.canonical_md.startswith("![cap](\u27e8file:"))
        self.assertTrue(res.canonical_md.endswith("\u27e9)"))


class ExpandRedactTests(unittest.TestCase):
    def test_expand_roundtrip_with_fresh_map(self):
        old = canonicalize_markdown(page(rest_url(sig="old")))
        fresh = canonicalize_markdown(page(rest_url(sig="new")))
        self.assertEqual(old.canonical_md, fresh.canonical_md)
        restored = expand_handles(old.canonical_md, fresh.handles)
        self.assertEqual(restored, page(rest_url(sig="new")))
        self.assertEqual(extract_handles(old.canonical_md), list(old.handles))

    def test_expand_strict_unknown(self):
        bogus = "\u27e8file:deadbeef:x.png\u27e9"
        self.assertEqual(expand_handles(bogus, {}), bogus)
        with self.assertRaises(UnknownHandleError):
            expand_handles(bogus, {}, strict=True)

    def test_redact(self):
        url = rest_url(sig="SECRETSIG")
        out = redact_signed_urls(f"error near {url} and X-Amz-Signature=LEAKED")
        self.assertNotIn("SECRETSIG", out)
        self.assertNotIn("LEAKED", out)
        self.assertNotIn("X-Amz-Credential=ASIA", out)
        self.assertIn("#notion_record=block.", out)
        self.assertIn(f"/{SPACE}/{FILE}/", out)
        self.assertEqual(redact_signed_urls("https://example.com/?a=1"), "https://example.com/?a=1")


if __name__ == "__main__":
    unittest.main()
