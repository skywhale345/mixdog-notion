import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server.parser import (  # noqa: E402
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

H = "\u27e8file:0123abcd:pic.png\u27e9"

DOC = f"""Intro para

# Heading One

Para under one
continues here

## Sub A

<toggle heading="h2" color="gray_background">
Toggle title

<toggle>
Inner child
</toggle>
</toggle>

<callout icon="💡" color="yellow_bg">
Callout body
</callout>

<image source="{H}">
Caption text
</image>

```py
print("</toggle>")
```

| a | b |
| - | - |
| 1 | 2 |

<table header-row="true">
<tr><td>x</td></tr>
</table>

- item 1
- [ ] task
\t- nested

### Deep

deep para

# Heading Two

<meeting-notes-section-transcript>
Transcript text
</meeting-notes-section-transcript>
"""


class ParseTests(unittest.TestCase):
    def setUp(self):
        self.doc = parse_markdown(DOC)

    def test_kinds(self):
        kinds = [b.kind for b in self.doc.blocks]
        self.assertEqual(kinds, [
            "paragraph", "heading", "paragraph", "heading", "toggle", "callout", "media_atomic",
            "code", "table", "table", "list", "heading", "paragraph", "heading", "transcript",
        ])

    def test_embed_is_media_atomic(self):
        handle = "\u27e8file:0123abcd:map.html\u27e9"
        md = (f'Before\n<embed source="{handle}" />\nAfter\n\n<embed source="{handle}">\nCaption\n\nmore\n</embed>\n\n'
              '<embed source="https://example.com/x">cap</embed>\n\nEnd')
        doc = parse_markdown(md)
        self.assertEqual([(b.kind, b.tag) for b in doc.blocks], [
            ("paragraph", None), ("media_atomic", "embed"), ("paragraph", None), ("media_atomic", "embed"),
            ("media_atomic", "embed"), ("paragraph", None)])
        self.assertEqual(doc.blocks[1].text, f'<embed source="{handle}" />')
        segs, suffix = doc.segments()
        self.assertEqual("".join(g + c for g, c in segs) + suffix, md)

    def test_lossless_offsets(self):
        segs, suffix = self.doc.segments()
        self.assertEqual("".join(g + c for g, c in segs) + suffix, DOC)
        lines = DOC.split("\n")
        for b in self.doc.blocks:
            self.assertEqual(b.text, DOC[b.start_offset:b.end_offset])
            self.assertEqual(b.text, "\n".join(lines[b.start_line - 1:b.end_line]))

    def test_sections(self):
        ids = [(s.id, s.title) for s in self.doc.sections]
        self.assertEqual(ids, [
            ("s0", "(intro)"),
            ("s1", "Heading One"),
            ("s1.1", "Sub A"),
            ("s1.2", "Toggle title"),
            ("s1.3", "Deep"),
            ("s2", "Heading Two"),
        ])
        self.assertEqual(self.doc.blocks[4].section_id, "s1.2")
        self.assertEqual(self.doc.section("s1.2").last_block, 4)
        s1 = self.doc.section("s1")
        self.assertEqual(s1.end_line, self.doc.blocks[12].end_line)

    def test_toggle_h2_closes_preceding_h3_sibling(self):
        md = "## Func\n\n### Detail\n\nbody\n\n<toggle heading=\"h2\">\nRules\n\n- rule 1\n</toggle>\n\n<toggle heading=\"h2\">\nValues\n\n- val 1\n</toggle>"
        doc = parse_markdown(md)
        self.assertEqual([(s.id, s.title) for s in doc.sections], [
            ("s1", "Func"), ("s1.1", "Detail"), ("s2", "Rules"), ("s3", "Values"),
        ])
        self.assertEqual(slice_at(doc, "s1.1").text, "### Detail\n\nbody")
        self.assertTrue(slice_at(doc, "s2").text.startswith('<toggle heading="h2">\nRules'))
        self.assertEqual(slice_at(doc, "Rules").section_id, "s2")
        out = format_outline(doc)
        self.assertIn("s2  L", out)
        self.assertIn("toggle h2: Rules", out)
    def test_toggle_attrs_and_depth(self):
        toggle = self.doc.blocks[4]
        self.assertEqual(toggle.attrs, {"heading": "h2", "color": "gray_background"})
        self.assertEqual(toggle.depth, 2)
        self.assertEqual(toggle.end_line - toggle.start_line, 6)
        self.assertEqual(self.doc.blocks[5].attrs["color"], "yellow_bg")

    def test_atomic_image_and_code(self):
        image = self.doc.blocks[6]
        self.assertEqual(image.text, f'<image source="{H}">\nCaption text\n</image>')
        self.assertEqual(image.file_handles, [H])
        code = self.doc.blocks[7]
        self.assertIn("</toggle>", code.text)
        self.assertFalse(code.unclosed)

    def test_transcript_readonly(self):
        self.assertTrue(self.doc.blocks[-1].readonly)
        self.assertFalse(any(b.readonly for b in self.doc.blocks[:-1]))

    def test_list_with_nested(self):
        self.assertEqual(self.doc.blocks[10].text, "- item 1\n- [ ] task\n\t- nested")

    def test_unclosed_tag_does_not_swallow(self):
        doc = parse_markdown("<toggle>\nTitle\n\nnext para")
        self.assertTrue(doc.blocks[0].unclosed)
        self.assertEqual(doc.blocks[-1].text, "next para")


class OutlineTests(unittest.TestCase):
    def test_large_doc_outline_folded_and_capped(self):
        parts = []
        for i in range(200):
            parts.append(f"# Top {i}\n\n## Child {i}\n\n" + ("lorem ipsum " * 20) + "\n")
        doc = parse_markdown("\n".join(parts))
        self.assertGreater(len(doc.text), 24_000)
        out = format_outline(doc, unknown_block_ids=["aaa", "bbb"], max_entries=120)
        self.assertLessEqual(utf16_len(out), MAX_OUTPUT_UTF16)
        self.assertNotIn("Child 3", out.split("--- preview ---")[0])
        self.assertIn("entries folded", out)
        self.assertIn("u1=aaa, u2=bbb", out)
        self.assertIn("--- preview ---", out)
        entry_lines = [ln for ln in out.split("--- preview ---")[0].split("\n") if ln.startswith(("s", "  s"))]
        self.assertLessEqual(len(entry_lines), 120)

    def test_outline_ceiling_with_huge_preview(self):
        doc = parse_markdown("😀" * 60_000)
        out = format_outline(doc, preview_chars=100_000)
        self.assertLessEqual(utf16_len(out), MAX_OUTPUT_UTF16)

    def test_outline_lists_toggle_headings(self):
        out = format_outline(parse_markdown(DOC))
        self.assertIn("s1.1  L", out)
        self.assertIn("toggle h2: Toggle title", out)


class SliceTests(unittest.TestCase):
    def setUp(self):
        self.doc = parse_markdown(DOC)

    def test_section_id(self):
        sl = slice_at(self.doc, "s1")
        self.assertTrue(sl.text.startswith("# Heading One"))
        self.assertTrue(sl.text.endswith("deep para"))
        sl_toggle = slice_at(self.doc, "s1.2")
        self.assertTrue(sl_toggle.text.startswith('<toggle heading="h2"'))
        self.assertTrue(sl_toggle.text.endswith("</toggle>"))
    def test_heading_text(self):
        self.assertEqual(slice_at(self.doc, "heading two").section_id, "s2")
        self.assertEqual(slice_at(self.doc, "Sub").section_id, "s1.1")
        with self.assertRaises(AtError) as cm:
            slice_at(self.doc, "Heading")
        self.assertEqual(cm.exception.code, "AT_AMBIGUOUS")
        with self.assertRaises(AtError):
            slice_at(self.doc, "nope nope")

    def test_lines_block_unknown(self):
        sl = slice_at(self.doc, "3-5")
        self.assertEqual(sl.text, "# Heading One\n\nPara under one")
        self.assertEqual((sl.start_line, sl.end_line), (3, 5))
        self.assertEqual(slice_at(self.doc, "b6").kind, "block")
        self.assertEqual(slice_at(self.doc, "u2").unknown_index, 2)
        with self.assertRaises(AtError):
            slice_at(self.doc, "9999-10000")


class SearchAndUtf16Tests(unittest.TestCase):
    def test_search(self):
        out = search_in_doc(parse_markdown(DOC), "Caption", context_lines=1)
        self.assertIn("1 matches", out)
        self.assertIn("@@ s1 ", out)
        self.assertRegex(out, r"\n\d+:\tCaption text")
        self.assertIn("(case-insensitive)", search_in_doc(parse_markdown(DOC), "caption text"))
        self.assertIn("1 matches", search_in_doc(parse_markdown("a (b\nc"), "(b"))
        self.assertIn("0 matches", search_in_doc(parse_markdown("abc"), "zzz"))

    def test_format_lines(self):
        self.assertEqual(format_lines("a\nb\n", 5), "5\ta\n6\tb")

    def test_utf16_helpers(self):
        self.assertEqual(utf16_len("a😀"), 3)
        self.assertEqual(truncate_utf16("😀😀", 3, line_boundary=False), "😀")
        text = "\n".join("😀" * 10 for _ in range(10))
        page = paginate_utf16(text, 0, 50)
        self.assertLessEqual(utf16_len(page.text), 50)
        self.assertTrue(page.text.endswith("\n"))
        rebuilt, cursor = "", 0
        while cursor is not None:
            p = paginate_utf16(text, cursor, 50)
            rebuilt += p.text
            cursor = p.next_cursor
        self.assertEqual(rebuilt, text)


if __name__ == "__main__":
    unittest.main()
