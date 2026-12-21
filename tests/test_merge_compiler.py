import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server.compiler import (  # noqa: E402
    MAX_UPDATES,
    CompileError,
    TooManyUpdatesError,
    compile_patches,
    materialize_step,
)
from server.handles import UnknownHandleError  # noqa: E402
from server.lint import lint_markdown  # noqa: E402
from server.merge import (  # noqa: E402
    OpError,
    OverlappingOpsError,
    apply_ops,
    diff_blocks,
    three_way_merge,
)

H1 = "\u27e8file:0123abcd:pic.png\u27e9"
H2 = "\u27e8file:89abcdef:two.png\u27e9"
FRESH = {
    H1: {"raw_url": "https://s3.example/sp/f1/pic.png?X-Amz-Signature=NEW#notion_record=block.b1.sp"},
    H2: {"raw_url": "https://s3.example/sp/f2/two.png?X-Amz-Signature=NEW#notion_record=block.b2.sp"},
}

BASE = """# Plan

Alpha line

Beta line

## Tasks

- one
- two

# Notes

Gamma one

Shared tail"""


def img(handle, caption):
    return f'<image source="{handle}">\n{caption}\n</image>'


def apply_updates(text, updates):
    for u in updates:
        assert text.count(u["old_str"]) == 1, u["old_str"]
        text = text.replace(u["old_str"], u["new_str"], 1)
    return text


def run_plan(remote, plan):
    text = remote
    for step in plan.steps:
        if step.command == "update_content":
            text = apply_updates(text, step.content_updates)
        else:
            pos = step.insert["position"]
            content = step.insert["content"]
            if pos["type"] == "end":
                text = text + "\n\n" + content
            elif pos["type"] == "start":
                text = content + "\n\n" + text
            elif pos["type"] == "after_content":
                text = text.replace(pos["anchor"], pos["anchor"] + "\n\n" + content, 1)
            else:
                text = text.replace(pos["anchor"], content + "\n\n" + pos["anchor"], 1)
    return text


class ApplyOpsTests(unittest.TestCase):
    def test_find(self):
        res = apply_ops(BASE, [{"find": "Alpha", "text": "ALPHA"}])
        self.assertIn("ALPHA line", res.local_md)
        self.assertIn("op1 find", res.op_summaries[0])
        with self.assertRaises(OpError) as cm:
            apply_ops(BASE, [{"find": "line", "text": "x"}])
        self.assertEqual(cm.exception.code, "AMBIGUOUS")
        res = apply_ops(BASE, [{"find": "line", "text": "row", "all": True}])
        self.assertEqual(res.local_md.count("row"), 2)
        res = apply_ops(BASE, [{"find": "one", "text": "1", "at": "s2"}])
        self.assertIn("Gamma 1", res.local_md)
        self.assertIn("- one", res.local_md)

    def test_from_to(self):
        res = apply_ops(BASE, [{"from": "Alpha", "to": "Beta line", "text": "Merged"}])
        self.assertIn("# Plan\n\nMerged\n\n## Tasks", res.local_md)

    def test_at_variants(self):
        md = apply_ops(BASE, [{"at": "s1.1", "append": "- three"}]).local_md
        self.assertIn("- two\n\n- three\n\n# Notes", md)
        md = apply_ops(BASE, [{"at": "s2", "delete": True}]).local_md
        self.assertTrue(md.endswith("- two"))
        md = apply_ops(BASE, [{"at": "Tasks", "prepend": "Lead"}]).local_md
        self.assertIn("## Tasks\n\nLead\n\n- one", md)
        md = apply_ops(BASE, [{"at": "b2", "text": "Beta!"}]).local_md
        self.assertIn("\n\nBeta!\n\n", md)
        with self.assertRaises(OpError):
            apply_ops(BASE, [{"at": "u1", "text": "x"}])

    def test_after_before(self):
        md = apply_ops(BASE, [{"after": "Alpha", "text": "Inserted"}]).local_md
        self.assertIn("Alpha line\n\nInserted\n\nBeta line", md)
        md = apply_ops(BASE, [{"before": "Gamma", "text": "Pre"}]).local_md
        self.assertIn("# Notes\n\nPre\n\nGamma one", md)

    def test_container_after_before_and_append_prepend(self):
        doc = '<toggle heading="h2">\nRules\n\n- rule one\n- rule two\n</toggle>\n\nTail'
        md = apply_ops(doc, [{"after": "- rule two", "at": "s1", "text": "- rule three"}]).local_md
        self.assertEqual(md, '<toggle heading="h2">\nRules\n\n- rule one\n- rule two\n- rule three\n</toggle>\n\nTail')
        md = apply_ops(doc, [{"before": "- rule one", "at": "s1", "text": "- rule zero"}]).local_md
        self.assertEqual(md, '<toggle heading="h2">\nRules\n\n- rule zero\n- rule one\n- rule two\n</toggle>\n\nTail')
        md = apply_ops(doc, [{"at": "s1", "append": "- rule three"}]).local_md
        self.assertEqual(md, '<toggle heading="h2">\nRules\n\n- rule one\n- rule two\n- rule three\n</toggle>\n\nTail')
        md = apply_ops(doc, [{"at": "s1", "prepend": "Intro note"}]).local_md
        self.assertEqual(md, '<toggle heading="h2">\nRules\n\nIntro note\n\n- rule one\n- rule two\n</toggle>\n\nTail')
    def test_lines(self):
        md = apply_ops(BASE, [{"lines": [3, 3], "text": "Alpha!"}]).local_md
        self.assertIn("\nAlpha!\n", md)
        md = apply_ops(BASE, [{"lines": [3, 4], "text": ""}]).local_md
        self.assertIn("# Plan\n\nBeta line", md)
        with self.assertRaises(OpError):
            apply_ops(BASE, [{"lines": [0, 99], "text": ""}])

    def test_same_base_offsets(self):
        res = apply_ops(BASE, [
            {"find": "Alpha line", "text": "A\nA2\nA3"},
            {"lines": [5, 5], "text": "B"},
        ])
        self.assertIn("A\nA2\nA3\n\nB\n\n## Tasks", res.local_md)

    def test_overlapping_rejected(self):
        with self.assertRaises(OverlappingOpsError) as cm:
            apply_ops(BASE, [{"find": "Alpha line", "text": "x"}, {"lines": [3, 3], "text": "y"}])
        self.assertEqual(cm.exception.code, "OVERLAPPING_OPS")
        with self.assertRaises(OverlappingOpsError):
            apply_ops(BASE, [{"after": "Alpha", "text": "1"}, {"after": "Alpha line", "text": "2"}])
        with self.assertRaises(OverlappingOpsError):
            apply_ops(BASE, [{"at": "s1.1", "delete": True}, {"find": "- one", "text": "- 1"}])

    def test_transcript_ops_rejected(self):
        base = "Intro\n\n<meeting-notes-section-transcript>\nsecret words\n</meeting-notes-section-transcript>"
        with self.assertRaises(OpError) as cm:
            apply_ops(base, [{"find": "secret", "text": "public"}])
        self.assertEqual(cm.exception.code, "TRANSCRIPT_READONLY")
        self.assertIn("Outro", apply_ops(base, [{"find": "Intro", "text": "Outro"}]).local_md)

    def test_invalid_shape(self):
        with self.assertRaises(OpError):
            apply_ops(BASE, [{"find": "Alpha", "after": "Beta", "text": "x"}])
        with self.assertRaises(OpError):
            apply_ops(BASE, [{"at": "s1", "append": "x", "prepend": "y"}])


class MergeTests(unittest.TestCase):
    def test_fast_forward(self):
        local = BASE.replace("Alpha", "ALPHA")
        res = three_way_merge(BASE, local, BASE)
        self.assertEqual(res.status, "fast_forward")
        self.assertEqual(res.merged_md, local)

    def test_disjoint_auto_merge(self):
        local = BASE.replace("Alpha line", "Alpha local")
        remote = BASE.replace("Gamma one", "Gamma remote") + "\n\nRemote tail"
        res = three_way_merge(BASE, local, remote)
        self.assertEqual(res.status, "merged")
        self.assertEqual(res.merged_md, remote.replace("Alpha line", "Alpha local"))
        self.assertEqual(len(res.auto_merged_blocks), 2)
        self.assertTrue(any(e.startswith("s2 ") and "remote modified" in e for e in res.auto_merged_blocks))
        self.assertTrue(any("remote inserted" in e for e in res.auto_merged_blocks))

    def test_adjacent_insertions_merge(self):
        local = BASE.replace("Beta line", "Beta line\n\nLocal new")
        remote = BASE.replace("# Plan\n\n", "# Plan\n\nRemote first\n\n")
        res = three_way_merge(BASE, local, remote)
        self.assertEqual(res.status, "merged")
        self.assertIn("Remote first\n\nAlpha line\n\nBeta line\n\nLocal new", res.merged_md)

    def test_overlap_conflict(self):
        local = BASE.replace("Alpha line", "Alpha local")
        remote = BASE.replace("Alpha line", "Alpha remote")
        res = three_way_merge(BASE, local, remote)
        self.assertEqual(res.status, "conflict")
        self.assertIsNone(res.merged_md)
        self.assertEqual(res.conflicts[0].remote_text, "Alpha remote")
        self.assertEqual(res.conflicts[0].local_text, "Alpha local")
        self.assertEqual(res.conflicts[0].section_id, "s1")
        self.assertTrue(res.local_changes[0].startswith("s1 "))

    def test_same_change_both_sides(self):
        local = BASE.replace("Alpha line", "Alpha same")
        remote = BASE.replace("Alpha line", "Alpha same").replace("Gamma one", "Gamma two")
        res = three_way_merge(BASE, local, remote)
        self.assertEqual(res.status, "merged")
        self.assertEqual(res.merged_md, remote)

    def test_diff_blocks(self):
        out = diff_blocks(BASE, BASE.replace("Beta line", "Beta new"))
        self.assertIn("-Beta line", out)
        self.assertIn("+Beta new", out)
        self.assertEqual(diff_blocks(BASE, BASE), "(no block changes)")

    def test_large_toggle_unified_diff_and_intra_merge(self):
        items = "\n".join(f"- item {i}" for i in range(1, 31))
        base = f'<toggle heading="h2">\nBig Toggle\n\n{items}\n</toggle>'
        local = base.replace("- item 28", "- item 28 local")
        remote = base.replace("- item 3", "- item 3 remote")
        diff = diff_blocks(base, local)
        self.assertIn("- item 28", diff)
        self.assertIn("+- item 28 local", diff)
        self.assertNotIn("- item 1\n", diff)
        self.assertLess(len(diff.splitlines()), 12)
        merged = three_way_merge(base, local, remote)
        self.assertEqual(merged.status, "merged")
        self.assertIn("- item 3 remote", merged.merged_md)
        self.assertIn("- item 28 local", merged.merged_md)
        self.assertTrue(any("inside toggle" in a for a in merged.auto_merged_blocks))
        conflict = three_way_merge(base, local, base.replace("- item 28", "- item 28 remote"))
        self.assertEqual(conflict.status, "conflict")

class LintTests(unittest.TestCase):
    def codes(self, md, **kw):
        return [i.code for i in lint_markdown(md, **kw)]

    def test_clean(self):
        self.assertEqual(self.codes(BASE + "\n\n" + img(H1, "cap") + "\n\n```\n<toggle>\n```"), [])

    def test_unclosed(self):
        self.assertIn("UNCLOSED_TAG", self.codes("<toggle>\nTitle"))
        self.assertIn("UNCLOSED_TAG", self.codes("<callout>\nx\n<toggle>\ny\n</callout>"))
        self.assertIn("UNCLOSED_FENCE", self.codes("```py\nx = 1"))
        self.assertIn("UNCLOSED_TAG", self.codes("<table>\n<tr><td>x</td></tr>"))
        self.assertIn("UNEXPECTED_CLOSE_TAG", self.codes("x\n</callout>"))

    def test_split_image(self):
        self.assertIn("MEDIA_SPLIT", self.codes(f'<image source="{H1}">\ncaption'))
        self.assertIn("MEDIA_SPLIT", self.codes("caption\n</image>"))
        self.assertIn("MEDIA_MALFORMED", self.codes(f'<image source="{H1}">\n<file source="x">a</file>\n</image>'))

    def test_handles(self):
        self.assertIn("DUPLICATE_HANDLE", self.codes(img(H1, "a") + "\n\n" + img(H1, "b")))
        self.assertIn("CORRUPT_HANDLE", self.codes("<image source=\"\u27e8file:zz:pic\">\nc\n</image>"))
        self.assertIn("UNKNOWN_HANDLE", self.codes(img(H2, "a"), known_handles=[H1]))
        self.assertEqual(self.codes(img(H1, "a"), known_handles=[H1]), [])

    def test_transcript(self):
        base = "Intro\n\n<meeting-notes-section-transcript>\nwords\n</meeting-notes-section-transcript>"
        self.assertIn("TRANSCRIPT_READONLY", self.codes(base.replace("words", "edited"), base_md=base, allow_delete=True))
        self.assertEqual(self.codes(base.replace("Intro", "Outro"), base_md=base, allow_delete=True), [])

    def test_delete_guard(self):
        base = BASE + '\n\n<page url="https://app.notion.com/p/abc">Child</page>'
        self.assertIn("DELETE_GUARD", self.codes(BASE, base_md=base))
        self.assertEqual(self.codes(BASE, base_md=base, allow_delete=True), [])
        self.assertIn("DELETE_GUARD", self.codes("# Plan", base_md=BASE))
        self.assertEqual(self.codes(BASE.replace("Gamma one", "Gamma"), base_md=BASE), [])


class CompilerTests(unittest.TestCase):
    def test_single_block_update(self):
        target = BASE.replace("Beta line", "Beta edited")
        plan = compile_patches(BASE, target)
        self.assertEqual(len(plan.steps), 1)
        self.assertEqual(plan.steps[0].content_updates, [{"old_str": "Beta line", "new_str": "Beta edited"}])
        self.assertEqual(run_plan(BASE, plan), target)
        self.assertEqual(compile_patches(BASE, BASE).steps, [])

    def test_ambiguous_old_str_gets_context(self):
        remote = "Head\n\nSame\n\nX\n\nSame\n\nY"
        target = "Head\n\nSame\n\nX\n\nChanged\n\nY"
        plan = compile_patches(remote, target)
        u = plan.steps[0].content_updates
        self.assertEqual(len(u), 1)
        self.assertEqual(remote.count(u[0]["old_str"]), 1)
        self.assertEqual(run_plan(remote, plan), target)

    def test_context_skips_file_lines(self):
        remote = f"Dup\n\n{img(H1, 'cap')}\n\nDup\n\nTail\n\nDup"
        target = f"Dup\n\n{img(H1, 'cap')}\n\nNew\n\nTail\n\nDup"
        u = compile_patches(remote, target).steps[0].content_updates
        self.assertEqual(u, [{"old_str": "Dup\n\nTail", "new_str": "New\n\nTail"}])
        remote = f"Dup\n\n{img(H1, 'a')}\n\nDup\n\n{img(H2, 'b')}\n\nDup"
        with self.assertRaises(CompileError) as cm:
            compile_patches(remote, remote.replace(f"{img(H1, 'a')}\n\nDup", f"{img(H1, 'a')}\n\nNew"))
        self.assertEqual(cm.exception.code, "AMBIGUOUS_OLD_STR")

    def test_deletion_and_multi_hunk(self):
        target = BASE.replace("Beta line\n\n", "").replace("Gamma one", "Gamma 1")
        plan = compile_patches(BASE, target, allow_delete=True)
        self.assertEqual(len(plan.steps[0].content_updates), 2)
        self.assertEqual(run_plan(BASE, plan), target)
        payload = materialize_step(plan.steps[0], FRESH)
        self.assertTrue(payload["update_content"]["allow_deleting_content"])

    def test_pure_insert(self):
        target = BASE.replace("Beta line", "Beta line\n\nInserted para")
        step = compile_patches(BASE, target).steps[0]
        self.assertEqual(step.command, "insert_content")
        self.assertEqual(step.insert["position"], {"type": "after_content", "anchor": "Beta line"})
        self.assertEqual(run_plan(BASE, compile_patches(BASE, target)), target)
        end = compile_patches(BASE, BASE + "\n\nLast").steps[0]
        self.assertEqual(end.insert, {"content": "Last", "position": {"type": "end"}})
        payload = materialize_step(step, FRESH)
        self.assertEqual(payload["type"], "insert_content")
        self.assertEqual(payload["insert_content"]["content"], "Inserted para")
        self.assertEqual(payload["markdown_version"], "v2")

    def test_insert_after_file_block_uses_before_anchor(self):
        remote = f"Intro\n\n{img(H1, 'cap')}\n\nOutro"
        target = f"Intro\n\n{img(H1, 'cap')}\n\nNew\n\nOutro"
        step = compile_patches(remote, target).steps[0]
        self.assertEqual(step.insert["position"], {"type": "before_content", "anchor": "Outro"})

    def test_too_many_updates(self):
        remote = "\n\n".join(f"keep {i}\n\nedit {i}" for i in range(MAX_UPDATES + 1))
        target = "\n\n".join(f"keep {i}\n\nEDITED {i}" for i in range(MAX_UPDATES + 1))
        with self.assertRaises(TooManyUpdatesError) as cm:
            compile_patches(remote, target)
        self.assertEqual(cm.exception.code, "TOO_MANY_UPDATES")
        ok_target = "\n\n".join(f"keep {i}\n\n{'EDITED' if i < MAX_UPDATES else 'edit'} {i}" for i in range(MAX_UPDATES + 1))
        self.assertEqual(len(compile_patches(remote, ok_target).steps[0].content_updates), MAX_UPDATES)

    def test_move_plus_caption_split_into_two_steps(self):
        remote = f"Intro\n\n{img(H1, 'Old cap')}\n\nM1\n\nM2\n\nEnd"
        target = f"Intro\n\nM1\n\nM2\n\n{img(H1, 'New cap')}\n\nEnd"
        plan = compile_patches(remote, target)
        self.assertEqual(len(plan.steps), 2)
        s1, s2 = plan.steps
        self.assertIn(img(H1, "Old cap"), s1.result_md)
        self.assertNotIn("New cap", s1.result_md)
        self.assertEqual(s1.result_md, f"Intro\n\nM1\n\nM2\n\n{img(H1, 'Old cap')}\n\nEnd")
        self.assertEqual(s2.base_md, s1.result_md)
        self.assertEqual(run_plan(remote, plan), target)
        self.assertTrue(all("New cap" not in u["new_str"] for u in s1.content_updates))
        self.assertEqual(len(s2.content_updates), 1)
        self.assertIn("Old cap", s2.content_updates[0]["old_str"])
        self.assertIn("New cap", s2.content_updates[0]["new_str"])
        fresh_after_step1 = {H1: {"raw_url": "notion-file-block://b1/f1?space_id=sp&name=pic.png"}}
        payload = materialize_step(s2, fresh_after_step1)
        self.assertIn('source="notion-file-block://b1/f1?space_id=sp&name=pic.png"',
                      payload["update_content"]["content_updates"][0]["old_str"])
        self.assertNotIn("\u27e8file:", str(payload))

    def test_in_place_caption_edit_single_step(self):
        remote = f"Intro\n\n{img(H1, 'Old cap')}\n\nEnd"
        target = f"Intro\n\n{img(H1, 'New cap')}\n\nEnd"
        plan = compile_patches(remote, target)
        self.assertEqual(len(plan.steps), 1)
        self.assertEqual(plan.steps[0].content_updates[0]["old_str"], img(H1, "Old cap"))
        payload = materialize_step(plan.steps[0], FRESH)
        self.assertIn("X-Amz-Signature=NEW#notion_record=block.b1.sp",
                      payload["update_content"]["content_updates"][0]["old_str"])
        with self.assertRaises(UnknownHandleError):
            materialize_step(plan.steps[0], {})


if __name__ == "__main__":
    unittest.main()
