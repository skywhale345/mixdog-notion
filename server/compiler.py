"""R -> M compiler: minimal unique ``content_updates`` / ``insert_content`` PATCH steps.

Steps are compiled in canonical (handle) form; ``materialize_step`` expands handles with the
freshest remote handle map right before each HTTP send.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .handles import expand_handles
from .merge import _hunks, _side, _Side, _span_text, block_opcodes

MAX_UPDATES = 100


class CompileError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code


class TooManyUpdatesError(CompileError):
    def __init__(self, count: int):
        super().__init__(
            "TOO_MANY_UPDATES",
            f"{count} content updates exceed the limit of {MAX_UPDATES}; split the edit into smaller calls",
        )
        self.count = count


@dataclass
class PatchStep:
    index: int
    command: str  # "update_content" | "insert_content"
    base_md: str
    result_md: str
    allow_delete: bool = False
    content_updates: list[dict] = field(default_factory=list)
    insert: dict | None = None
    note: str = ""


@dataclass
class CompilePlan:
    steps: list[PatchStep] = field(default_factory=list)

    @property
    def update_count(self) -> int:
        return sum(len(s.content_updates) or 1 for s in self.steps)


def _count(text: str, needle: str) -> int:
    n, pos = 0, text.find(needle)
    while pos != -1:
        n += 1
        pos = text.find(needle, pos + 1)
    return n


def _blocked(side: _Side, idx: int) -> bool:
    blocks = side.doc.blocks
    return idx < 0 or idx >= len(blocks) or bool(blocks[idx].file_handles)


def _range_strings(base: _Side, target: _Side, r: list[int]) -> tuple[str, str]:
    i1, i2, j1, j2 = r[:4]
    old, new = _span_text(base, i1, i2), _span_text(target, j1, j2)
    if not new:
        blocks = base.doc.blocks
        if i2 < len(blocks):
            old = base.doc.text[blocks[i1].start_offset:blocks[i2].start_offset]
        elif i1 > 0:
            old = base.doc.text[blocks[i1 - 1].end_offset:blocks[i2 - 1].end_offset]
    return old, new


def _expand(base: _Side, r: list[int]) -> bool:
    """Grow range ``r`` by one neighbor block that carries no file handle, alternating sides."""
    order = ("left", "right") if r[4] % 2 == 0 else ("right", "left")
    for side in order:
        if side == "left" and not _blocked(base, r[0] - 1):
            r[0] -= 1
            r[2] -= 1
            r[4] += 1
            return True
        if side == "right" and not _blocked(base, r[1]):
            r[1] += 1
            r[3] += 1
            r[4] += 1
            return True
    return False


def _merge_ranges(ranges: list[list[int]]) -> list[list[int]]:
    ranges.sort(key=lambda r: (r[0], r[1]))
    out: list[list[int]] = []
    for r in ranges:
        if out and r[0] < out[-1][1]:
            last = out[-1]
            last[1], last[3] = max(last[1], r[1]), max(last[3], r[3])
            last[4] = max(last[4], r[4])
        else:
            out.append(r)
    return out


def _apply_updates(text: str, updates: list[dict]) -> tuple[str, int | None]:
    for k, u in enumerate(updates):
        if _count(text, u["old_str"]) != 1:
            return text, k
        text = text.replace(u["old_str"], u["new_str"], 1)
    return text, None


def _build_updates(base: _Side, target: _Side, hunks) -> list[dict]:
    ranges = [[h.i1, h.i2, h.j1, h.j2, 0] for h in hunks]
    for r in ranges:
        if r[0] == r[1] or r[2] == r[3]:
            if not _expand(base, r) and r[0] == r[1]:
                raise CompileError(
                    "NO_SAFE_ANCHOR",
                    "insertion sits between file blocks; no handle-free neighbor block to anchor old_str",
                )
    while True:
        ranges = _merge_ranges(ranges)
        updates = []
        for r in ranges:
            old, new = _range_strings(base, target, r)
            updates.append({"old_str": old, "new_str": new})
        _, bad = _apply_updates(base.doc.text, updates)
        if bad is None:
            return updates
        if not _expand(base, ranges[bad]):
            raise CompileError(
                "AMBIGUOUS_OLD_STR",
                f"old_str near remote L{base.doc.blocks[ranges[bad][0]].start_line} is not unique and "
                "cannot grow without crossing a file block",
            )


def _anchor(base: _Side, last: int, step: int) -> str | None:
    """Smallest block-aligned unique anchor ending (step=-1) or starting (step=1) at block ``last``."""
    blocks, text = base.doc.blocks, base.doc.text
    k = last
    while 0 <= k < len(blocks) and not blocks[k].file_handles:
        lo, hi = (k, last) if step < 0 else (last, k)
        anchor = text[blocks[lo].start_offset:blocks[hi].end_offset]
        if _count(text, anchor) == 1:
            return anchor
        k += step
    return None


def _insert_step(base: _Side, target: _Side, h) -> dict | None:
    content = _span_text(target, h.j1, h.j2)
    n = len(base.doc.blocks)
    if h.i1 == n:
        return {"content": content, "position": {"type": "end"}}
    if h.i1 == 0:
        return {"content": content, "position": {"type": "start"}}
    anchor = _anchor(base, h.i1 - 1, -1)
    if anchor is not None:
        return {"content": content, "position": {"type": "after_content", "anchor": anchor}}
    anchor = _anchor(base, h.i1, 1)
    if anchor is not None:
        return {"content": content, "position": {"type": "before_content", "anchor": anchor}}
    return None


def _compile_step(base_md: str, target_md: str, allow_delete: bool, index: int, note: str = "") -> PatchStep | None:
    base, target = _side(base_md), _side(target_md)
    hunks, _ = _hunks(base, target)
    if not hunks:
        return None
    step = PatchStep(index, "update_content", base_md, target_md, allow_delete, note=note)
    if not base.doc.blocks:
        step.command = "insert_content"
        step.insert = {"content": target.doc.text.strip("\n"), "position": {"type": "end"}}
        return step
    if len(hunks) == 1 and hunks[0].i1 == hunks[0].i2:
        insert = _insert_step(base, target, hunks[0])
        if insert is not None:
            step.command = "insert_content"
            step.insert = insert
            return step
    updates = _build_updates(base, target, hunks)
    if len(updates) > MAX_UPDATES:
        raise TooManyUpdatesError(len(updates))
    applied, _ = _apply_updates(base_md, updates)
    if _side(applied).keys != target.keys:
        raise CompileError("INTERNAL", "compiled updates do not reproduce the target blocks")
    step.content_updates = updates
    return step


def _single_handle_blocks(side: _Side) -> dict[str, int]:
    seen: dict[str, list[int]] = {}
    for block in side.doc.blocks:
        for h in block.file_handles:
            seen.setdefault(h, []).append(block.idx)
    return {h: idxs[0] for h, idxs in seen.items() if len(idxs) == 1}


def _replace_blocks(side: _Side, replacements: dict[int, str]) -> str:
    text = side.doc.text
    for idx in sorted(replacements, reverse=True):
        b = side.doc.blocks[idx]
        text = text[:b.start_offset] + replacements[idx] + text[b.end_offset:]
    return text


def _moved_and_recaptioned(remote: _Side, target: _Side) -> dict[int, str]:
    """Target block idx -> remote block text, for file blocks that both move and change caption."""
    r_at, t_at = _single_handle_blocks(remote), _single_handle_blocks(target)
    changed = {h for h in r_at.keys() & t_at.keys() if remote.keys[r_at[h]] != target.keys[t_at[h]]}
    if not changed:
        return {}
    reverted = {t_at[h]: remote.keys[r_at[h]] for h in changed}
    inter_keys = [reverted.get(k, key) for k, key in enumerate(target.keys)]
    stayed: set[int] = set()
    for tag, i1, i2, _, _ in block_opcodes(remote.keys, inter_keys):
        if tag == "equal":
            stayed.update(range(i1, i2))
    return {t_at[h]: remote.keys[r_at[h]] for h in changed if r_at[h] not in stayed}


def compile_patches(remote_md: str, target_md: str, *, allow_delete: bool = False) -> CompilePlan:
    """Compile ``R -> M`` into ordered PATCH steps (canonical form, handles not yet expanded).

    A file block that is both moved and re-captioned is split into two steps: step 1 moves it
    with the remote caption, step 2 edits the caption against step 1's response (Notion silently
    drops a caption change combined with a move in one update_content).
    """
    if remote_md == target_md:
        return CompilePlan([])
    remote, target = _side(remote_md), _side(target_md)
    moved = _moved_and_recaptioned(remote, target)
    if not moved:
        step = _compile_step(remote_md, target_md, allow_delete, 1)
        return CompilePlan([step] if step else [])
    inter_md = _replace_blocks(target, moved)
    steps = [
        _compile_step(remote_md, inter_md, allow_delete, 1, "move file block(s), keep remote caption"),
        _compile_step(inter_md, target_md, allow_delete, 2, "update caption of moved file block(s)"),
    ]
    steps = [s for s in steps if s]
    for n, s in enumerate(steps, 1):
        s.index = n
    return CompilePlan(steps)


def materialize_step(step: PatchStep, fresh_handles: dict[str, dict]) -> dict:
    """Exact ``PATCH /v1/pages/{id}/markdown`` body with handles expanded from the latest R / R'."""

    def exp(text: str) -> str:
        return expand_handles(text, fresh_handles, strict=True)

    if step.command == "insert_content":
        position = dict(step.insert["position"])
        if "anchor" in position:
            position["anchor"] = exp(position["anchor"])
        return {
            "type": "insert_content",
            "insert_content": {"content": exp(step.insert["content"]), "position": position},
            "markdown_version": "v2",
        }
    return {
        "type": "update_content",
        "update_content": {
            "content_updates": [
                {"old_str": exp(u["old_str"]), "new_str": exp(u["new_str"])} for u in step.content_updates
            ],
            "allow_deleting_content": step.allow_delete,
        },
        "markdown_version": "v2",
    }
