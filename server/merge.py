"""Op resolution (base -> L) and block-level 3-way merge (base, L, R -> M)."""

from __future__ import annotations

import difflib
from dataclasses import dataclass, field

from .parser import CONTAINER_TAGS, _LIST_RE, AtError, Block, Doc, SliceResult, parse_markdown, slice_at, truncate_utf16

OVERLAPPING_OPS = "OVERLAPPING_OPS"
TRANSCRIPT_READONLY = "TRANSCRIPT_READONLY"


class OpError(ValueError):
    def __init__(self, code: str, message: str, op_index: int | None = None):
        prefix = f"op{op_index} " if op_index else ""
        super().__init__(f"{code}: {prefix}{message}")
        self.code = code
        self.op_index = op_index


class OverlappingOpsError(OpError):
    def __init__(self, message: str, op_index: int | None = None):
        super().__init__(OVERLAPPING_OPS, message, op_index)


@dataclass
class Edit:
    start: int
    end: int
    text: str
    op_index: int


@dataclass
class ApplyResult:
    local_md: str
    op_summaries: list[str] = field(default_factory=list)


_SHAPES = {
    "lines": ({"lines", "text"}, {"lines", "text"}),
    "range": ({"from", "to", "text"}, {"from", "to", "text", "at"}),
    "find": ({"find", "text"}, {"find", "text", "at", "all"}),
    "anchor": ({"text"}, {"after", "before", "text", "at"}),
    "at": ({"at"}, {"at", "text", "append", "prepend", "delete"}),
}


def _shape(op: dict, n: int) -> str:
    keys = {k for k, v in op.items() if v is not None and not (k in ("all", "delete") and v is False)}
    if "lines" in keys:
        shape = "lines"
    elif "from" in keys or "to" in keys:
        shape = "range"
    elif "find" in keys:
        shape = "find"
    elif "after" in keys or "before" in keys:
        shape = "anchor"
        if "after" in keys and "before" in keys:
            raise OpError("INVALID_OP", "use either after or before, not both", n)
    elif "at" in keys:
        shape = "at"
    else:
        raise OpError("INVALID_OP", f"unrecognized op keys {sorted(op)}", n)
    required, allowed = _SHAPES[shape]
    if not required <= keys:
        raise OpError("INVALID_OP", f"{shape} op needs {sorted(required - keys)}", n)
    if keys - allowed:
        raise OpError("INVALID_OP", f"{shape} op does not accept {sorted(keys - allowed)}", n)
    return shape


def _scope(doc: Doc, op: dict, n: int) -> tuple[int, int]:
    at = op.get("at")
    if not at:
        return 0, len(doc.text)
    try:
        sl = slice_at(doc, at)
    except AtError as e:
        raise OpError(e.code, str(e), n) from None
    if sl.kind == "unknown":
        raise OpError("AT_INVALID", f"{at} is an unloaded block; it cannot be edited", n)
    return sl.start_offset, sl.end_offset


def _occurrences(text: str, needle: str, start: int, end: int) -> list[int]:
    out = []
    pos = text.find(needle, start, end)
    while pos != -1:
        out.append(pos)
        pos = text.find(needle, pos + len(needle), end)
    return out


def _unique(doc: Doc, needle: str, scope: tuple[int, int], n: int, what: str) -> int:
    if not needle:
        raise OpError("INVALID_OP", f"{what} must not be empty", n)
    hits = _occurrences(doc.text, needle, *scope)
    if not hits:
        raise OpError("NOT_FOUND", f"{what} {needle[:60]!r} not found", n)
    if len(hits) > 1:
        lines = ", ".join(f"L{doc.line_of(h)}" for h in hits[:10])
        raise OpError("AMBIGUOUS", f"{what} {needle[:60]!r} matches {len(hits)} times ({lines}); add context or at", n)
    return hits[0]


def _with_gap(text: str, start: int, end: int) -> tuple[int, int]:
    j = end
    while j < len(text) and text[j] == "\n":
        j += 1
    if j < len(text):
        return start, j
    i = start
    while i > 0 and text[i - 1] == "\n":
        i -= 1
    return i, end


def _line_delete_span(text: str, start: int, end: int) -> tuple[int, int]:
    if end < len(text) and text[end] == "\n":
        return start, end + 1
    if start > 0 and text[start - 1] == "\n":
        return start - 1, end
    return start, end


def _resolve(doc: Doc, op: dict, n: int) -> tuple[list[Edit], str]:
    shape = _shape(op, n)
    text = doc.text
    if shape == "lines":
        rng = op["lines"]
        if not (isinstance(rng, (list, tuple)) and len(rng) == 2 and all(isinstance(x, int) for x in rng)):
            raise OpError("INVALID_OP", "lines must be [start, end]", n)
        a, b = rng
        total = doc.line_count
        if a < 1 or b < a or b > total:
            raise OpError("AT_INVALID", f"lines {a}-{b} outside 1-{total}", n)
        start, end = doc.line_offset(a), doc.line_end(b)
        if op["text"] == "":
            start, end = _line_delete_span(text, start, end)
            return [Edit(start, end, "", n)], f"op{n} lines {a}-{b}: deleted"
        return [Edit(start, end, op["text"], n)], f"op{n} lines {a}-{b}: replaced"
    scope = _scope(doc, op, n)
    if shape == "find":
        needle = op["find"]
        if not needle:
            raise OpError("INVALID_OP", "find must not be empty", n)
        if op.get("all"):
            hits = _occurrences(text, needle, *scope)
            if not hits:
                raise OpError("NOT_FOUND", f"find {needle[:60]!r} not found", n)
        else:
            hits = [_unique(doc, needle, scope, n, "find")]
        edits = [Edit(h, h + len(needle), op["text"], n) for h in hits]
        where = ", ".join(f"L{doc.line_of(h)}" for h in hits[:5])
        return edits, f"op{n} find: replaced {len(hits)} match(es) at {where}"
    if shape == "range":
        start = _unique(doc, op["from"], scope, n, "from")
        if not op["to"]:
            raise OpError("INVALID_OP", "to must not be empty", n)
        to_pos = text.find(op["to"], start + len(op["from"]), scope[1])
        if to_pos == -1:
            raise OpError("NOT_FOUND", f"to {op['to'][:60]!r} not found after from", n)
        end = to_pos + len(op["to"])
        return [Edit(start, end, op["text"], n)], f"op{n} range L{doc.line_of(start)}-{doc.line_of(end)}: replaced"
    if shape == "anchor":
        body = op["text"].strip("\n")
        if not body:
            raise OpError("INVALID_OP", "text to insert must not be empty", n)
        anchor = op.get("after") or op.get("before")
        pos = _unique(doc, anchor, scope, n, "after" if op.get("after") else "before")
        end_pos = pos + len(anchor)
        if op.get("after"):
            block = doc.block_at(end_pos - 1)
            if block and _inside_container(block, pos, end_pos):
                ln = doc.line_of(end_pos - 1)
                at = doc.line_end(ln)
                sep = _inline_sep(doc.text[doc.line_offset(ln):at], body)
                return [Edit(at, at, sep + body, n)], f"op{n} after L{ln}: inserted"
            if block and block.kind == "list" and _LIST_RE.match(body.lstrip()):
                ln = doc.line_of(end_pos - 1)
                at = doc.line_end(ln)
                return [Edit(at, at, "\n" + body, n)], f"op{n} after L{ln}: inserted"
            at = block.end_offset if block else end_pos
            return [Edit(at, at, "\n\n" + body, n)], f"op{n} after L{doc.line_of(at)}: inserted"
        block = doc.block_at(pos)
        if block and _inside_container(block, pos, end_pos):
            ln = doc.line_of(pos)
            at = doc.line_offset(ln)
            sep = _inline_sep(doc.text[at:doc.line_end(ln)], body)
            return [Edit(at, at, body + sep, n)], f"op{n} before L{ln}: inserted"
        if block and block.kind == "list" and _LIST_RE.match(body.lstrip()):
            ln = doc.line_of(pos)
            at = doc.line_offset(ln)
            return [Edit(at, at, body + "\n", n)], f"op{n} before L{ln}: inserted"
        at = block.start_offset if block else pos
        return [Edit(at, at, body + "\n\n", n)], f"op{n} before L{doc.line_of(at)}: inserted"
    # shape == "at"
    actions = [k for k in ("text", "append", "prepend", "delete") if op.get(k) is not None and op.get(k) is not False]
    if len(actions) != 1:
        raise OpError("INVALID_OP", "at op needs exactly one of text/append/prepend/delete", n)
    action = actions[0]
    sl = slice_at(doc, op["at"])
    start, end = scope
    label = f"op{n} at {op['at']}"
    is_lines = sl.kind == "lines"
    sep = "\n" if is_lines else "\n\n"
    if action == "delete":
        span = _line_delete_span(text, start, end) if is_lines else _with_gap(text, start, end)
        return [Edit(span[0], span[1], "", n)], f"{label}: deleted"
    if action == "text":
        return [Edit(start, end, op["text"] if is_lines else op["text"].strip("\n"), n)], f"{label}: replaced"
    body = op[action].strip("\n")
    if not body:
        raise OpError("INVALID_OP", f"{action} text must not be empty", n)
    container = _single_container(doc, sl)
    if container is not None:
        return _container_edge_edit(doc, container, action, body, n, label)
    if action == "append":
        return [Edit(end, end, sep + body, n)], f"{label}: appended"
    if sl.kind == "section" and sl.section_id != "s0":
        head = doc.blocks[doc.section(sl.section_id).first_block]
        return [Edit(head.end_offset, head.end_offset, sep + body, n)], f"{label}: prepended"
    return [Edit(start, start, body + sep, n)], f"{label}: prepended"


def _inside_container(block: Block, pos: int, end_pos: int) -> bool:
    return (
        block.tag in CONTAINER_TAGS
        and not block.unclosed
        and block.end_line > block.start_line + 1
        and pos > block.start_offset
        and end_pos < block.end_offset
    )


def _inline_sep(anchor_line: str, body: str) -> str:
    return "\n" if (_LIST_RE.match(anchor_line.lstrip()) and _LIST_RE.match(body.lstrip())) else "\n\n"


def _single_container(doc: Doc, sl: SliceResult) -> Block | None:
    blk: Block | None = None
    if sl.kind == "section" and sl.section_id and sl.section_id != "s0":
        sec = doc.section(sl.section_id)
        if sec and sec.first_block == sec.last_block:
            blk = doc.blocks[sec.first_block]
    elif sl.kind == "block":
        blk = doc.block_at(sl.start_offset)
    if blk and blk.tag in CONTAINER_TAGS and not blk.unclosed and blk.end_line > blk.start_line:
        return blk
    return None


def _container_edge_edit(doc: Doc, blk: Block, action: str, body: str, n: int, label: str) -> tuple[list[Edit], str]:
    if action == "append":
        for ln in range(blk.end_line - 1, blk.start_line, -1):
            line_text = doc.text[doc.line_offset(ln):doc.line_end(ln)]
            if line_text.strip():
                at = doc.line_end(ln)
                sep = _inline_sep(line_text, body)
                return [Edit(at, at, sep + body, n)], f"{label}: appended"
        at = doc.line_end(blk.start_line)
        return [Edit(at, at, "\n" + body, n)], f"{label}: appended"
    # prepend inside container (after title line for <toggle>, else right after opening tag)
    if blk.kind == "toggle" and blk.start_line + 1 < blk.end_line:
        title_line = doc.text[doc.line_offset(blk.start_line + 1):doc.line_end(blk.start_line + 1)]
        if title_line.strip():
            at = doc.line_end(blk.start_line + 1)
            return [Edit(at, at, "\n\n" + body, n)], f"{label}: prepended"
    at = doc.line_end(blk.start_line)
    return [Edit(at, at, "\n" + body, n)], f"{label}: prepended"

def _overlaps(a: Edit, b: Edit) -> bool:
    a_ins, b_ins = a.start == a.end, b.start == b.end
    if a_ins and b_ins:
        return a.start == b.start
    if a_ins:
        return b.start < a.start < b.end
    if b_ins:
        return a.start < b.start < a.end
    return a.start < b.end and b.start < a.end


def apply_ops(base_md: str, ops: list[dict]) -> ApplyResult:
    """Resolve every op against the same ``base_md`` offsets, reject overlaps, and apply them."""
    if not ops:
        raise OpError("INVALID_OP", "ops is empty")
    doc = parse_markdown(base_md)
    edits: list[Edit] = []
    summaries: list[str] = []
    for n, op in enumerate(ops, 1):
        if not isinstance(op, dict):
            raise OpError("INVALID_OP", "op must be an object", n)
        resolved, summary = _resolve(doc, op, n)
        edits.extend(resolved)
        summaries.append(summary)
    for i, a in enumerate(edits):
        for b in edits[i + 1:]:
            if _overlaps(a, b):
                raise OverlappingOpsError(
                    f"op{a.op_index} and op{b.op_index} target overlapping text "
                    f"(L{doc.line_of(a.start)} / L{doc.line_of(b.start)})",
                    b.op_index,
                )
    for block in doc.blocks:
        if not block.readonly:
            continue
        probe = Edit(block.start_offset, block.end_offset, "", 0)
        for e in edits:
            if _overlaps(e, probe):
                raise OpError(TRANSCRIPT_READONLY, "meeting-notes transcript is read-only", e.op_index)
    out = base_md
    for e in sorted(edits, key=lambda e: (e.start, e.end), reverse=True):
        out = out[:e.start] + e.text + out[e.end:]
    return ApplyResult(out, summaries)


# ---------------------------------------------------------------- block diff / 3-way merge


@dataclass
class Hunk:
    i1: int
    i2: int
    j1: int
    j2: int


@dataclass
class Conflict:
    section_id: str
    remote_lines: tuple[int, int] | None
    remote_text: str
    base_text: str
    local_text: str


@dataclass
class MergeResult:
    status: str  # fast_forward | merged | noop | conflict
    merged_md: str | None
    auto_merged_blocks: list[str] = field(default_factory=list)
    conflicts: list[Conflict] = field(default_factory=list)
    local_changes: list[str] = field(default_factory=list)


@dataclass
class _Side:
    doc: Doc
    segs: list[tuple[str, str]]
    suffix: str

    @property
    def keys(self) -> list[str]:
        return [content for _, content in self.segs]


def _side(md: str) -> _Side:
    doc = parse_markdown(md)
    segs, suffix = doc.segments()
    return _Side(doc, segs, suffix)


def block_opcodes(a: list[str], b: list[str]) -> list[tuple[str, int, int, int, int]]:
    return difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes()


def _hunks(a: _Side, b: _Side) -> tuple[list[Hunk], dict[int, int]]:
    hunks, equal = [], {}
    for tag, i1, i2, j1, j2 in block_opcodes(a.keys, b.keys):
        if tag == "equal":
            equal.update({i1 + k: j1 + k for k in range(i2 - i1)})
        else:
            hunks.append(Hunk(i1, i2, j1, j2))
    return hunks, equal


def _clash(x: Hunk, y: Hunk) -> bool:
    x_ins, y_ins = x.i1 == x.i2, y.i1 == y.i2
    if x_ins and y_ins:
        return x.i1 == y.i1
    if x_ins:
        return y.i1 < x.i1 < y.i2
    if y_ins:
        return x.i1 < y.i1 < x.i2
    return x.i1 < y.i2 and y.i1 < x.i2


def _span_text(side: _Side, j1: int, j2: int) -> str:
    if j1 >= j2:
        return ""
    blocks = side.doc.blocks
    return side.doc.text[blocks[j1].start_offset:blocks[j2 - 1].end_offset]


def _describe(base: _Side, side: _Side, h: Hunk, who: str) -> str:
    if h.j2 > h.j1:
        blocks = side.doc.blocks[h.j1:h.j2]
        verb = "inserted" if h.i1 == h.i2 else "modified"
    else:
        blocks = base.doc.blocks[h.i1:h.i2]
        verb = "deleted"
    first = blocks[0]
    preview = " ".join(first.summary.split())[:60]
    count = f" {len(blocks)} blocks" if len(blocks) > 1 else f" {first.kind}"
    return f"{first.section_id} L{first.start_line}-{blocks[-1].end_line} {who} {verb}{count}: {preview}"


def _join(items: list[tuple[str, str]], prefix: str, suffix: str) -> str:
    out = []
    for n, (gap, content) in enumerate(items):
        out.append(prefix if n == 0 else (gap if "\n" in gap else "\n\n"))
        out.append(content)
    if not items:
        out.append(prefix)
    out.append(suffix)
    return "".join(out)


def _line_three_way_merge(
    base_text: str,
    local_text: str,
    remote_text: str,
) -> tuple[str | None, list[tuple[int, int]]]:
    """Line-level 3-way merge inside a single container block; returns (merged, remote_changed_1based_ranges)."""
    bl, ll, rl = base_text.split("\n"), local_text.split("\n"), remote_text.split("\n")
    if not bl or len(bl) < 3 or bl[0] != ll[0] or bl[0] != rl[0] or bl[-1] != ll[-1] or bl[-1] != rl[-1]:
        return None, []
    lh = [Hunk(i1, i2, j1, j2) for tag, i1, i2, j1, j2 in block_opcodes(bl, ll) if tag != "equal"]
    rh = [Hunk(i1, i2, j1, j2) for tag, i1, i2, j1, j2 in block_opcodes(bl, rl) if tag != "equal"]

    def same(x: Hunk, y: Hunk) -> bool:
        return (x.i1, x.i2) == (y.i1, y.i2) and ll[x.j1:x.j2] == rl[y.j1:y.j2]

    shared: set[int] = set()
    for x in lh:
        for k, y in enumerate(rh):
            if same(x, y):
                shared.add(k)
            elif _clash(x, y):
                return None, []
    remote_only = [y for k, y in enumerate(rh) if k not in shared]
    tagged = [(h, ll) for h in lh] + [(h, rl) for h in remote_only]
    tagged.sort(key=lambda t: (t[0].i1, 0 if t[0].i1 == t[0].i2 else 1))
    out: list[str] = []
    pos = 0
    for h, lines in tagged:
        out.extend(bl[pos:h.i1])
        out.extend(lines[h.j1:h.j2])
        pos = max(pos, h.i2)
    out.extend(bl[pos:])
    ranges = [(y.j1 + 1, max(y.j1 + 1, y.j2)) for y in remote_only]
    return "\n".join(out), ranges


def three_way_merge(base_md: str, local_md: str, remote_md: str) -> MergeResult:
    if remote_md == base_md:
        return MergeResult("fast_forward", local_md)
    if local_md == base_md or local_md == remote_md:
        return MergeResult("noop", remote_md)
    base, local, remote = _side(base_md), _side(local_md), _side(remote_md)
    lh, lmap = _hunks(base, local)
    rh, rmap = _hunks(base, remote)
    local_changes = [_describe(base, local, h, "local") for h in lh]

    def same(x: Hunk, y: Hunk) -> bool:
        return (x.i1, x.i2) == (y.i1, y.i2) and local.keys[x.j1:x.j2] == remote.keys[y.j1:y.j2]

    # Map every clash so we can safely attempt line-level sub-merge on 1:1 container clashes.
    clashes_l: dict[int, list[int]] = {}
    clashes_r: dict[int, list[int]] = {}
    shared: set[int] = set()
    for li, x in enumerate(lh):
        for ri, y in enumerate(rh):
            if same(x, y):
                shared.add(ri)
            elif _clash(x, y):
                clashes_l.setdefault(li, []).append(ri)
                clashes_r.setdefault(ri, []).append(li)

    conflicts: list[Conflict] = []
    sub_merged: dict[int, tuple[int, str, list[str]]] = {}  # li -> (ri, merged_block_text, auto_notes)
    sub_remote_used: set[int] = set()

    for li, ris in clashes_l.items():
        x = lh[li]
        if len(ris) == 1 and len(clashes_r[ris[0]]) == 1:
            ri = ris[0]
            y = rh[ri]
            if (x.i1 == y.i1 and x.i2 == y.i2 == x.i1 + 1 and x.j2 == x.j1 + 1 and y.j2 == y.j1 + 1):
                blk = base.doc.blocks[x.i1]
                if blk.tag in CONTAINER_TAGS and not blk.readonly:
                    merged_blk, r_ranges = _line_three_way_merge(
                        base.keys[x.i1], local.keys[x.j1], remote.keys[y.j1],
                    )
                    if merged_blk is not None:
                        r_blk = remote.doc.blocks[y.j1]
                        notes = [
                            f"{r_blk.section_id} L{r_blk.start_line + a - 1}-{r_blk.start_line + b - 1} "
                            f"remote modified inside {r_blk.kind}: {' '.join(r_blk.summary.split())[:60]}"
                            for a, b in r_ranges
                        ]
                        sub_merged[li] = (ri, merged_blk, notes)
                        sub_remote_used.add(ri)
                        continue
        for ri in ris:
            y = rh[ri]
            first = remote.doc.blocks[y.j1] if y.j2 > y.j1 else None
            sec = first.section_id if first else base.doc.blocks[y.i1].section_id
            lines = (first.start_line, remote.doc.blocks[y.j2 - 1].end_line) if first else None
            conflicts.append(Conflict(
                sec, lines, _span_text(remote, y.j1, y.j2),
                _span_text(base, y.i1, y.i2) if y.i2 > y.i1 else _span_text(base, x.i1, x.i2),
                _span_text(local, x.j1, x.j2),
            ))
    if conflicts:
        return MergeResult("conflict", None, [], conflicts, local_changes)

    remote_only = [y for k, y in enumerate(rh) if k not in shared and k not in sub_remote_used]
    auto = [_describe(base, remote, y, "remote") for y in remote_only]
    for _, _, notes in sub_merged.values():
        auto.extend(notes)

    tagged: list[tuple[Hunk, list[tuple[str, str]]]] = []
    for li, h in enumerate(lh):
        if li in sub_merged:
            _, merged_blk, _ = sub_merged[li]
            tagged.append((h, [(local.segs[h.j1][0], merged_blk)]))
        else:
            tagged.append((h, local.segs[h.j1:h.j2]))
    for h in remote_only:
        tagged.append((h, remote.segs[h.j1:h.j2]))
    tagged.sort(key=lambda t: (t[0].i1, 0 if t[0].i1 == t[0].i2 else 1))

    def base_item(k: int) -> tuple[str, str]:
        if k in lmap:
            return local.segs[lmap[k]]
        if k in rmap:
            return remote.segs[rmap[k]]
        return base.segs[k]

    items: list[tuple[str, str]] = []
    pos = 0
    for h, segs in tagged:
        items.extend(base_item(k) for k in range(pos, h.i1))
        items.extend(segs)
        pos = max(pos, h.i2)
    items.extend(base_item(k) for k in range(pos, len(base.segs)))
    prefix = local.segs[0][0] if local.segs else ""
    suffix = local.suffix if local.suffix != base.suffix else remote.suffix
    return MergeResult("merged", _join(items, prefix, suffix), auto, [], local_changes)


def diff_blocks(old_md: str, new_md: str) -> str:
    """Compact block/line diff: whole-block for short spans, unified ±2 line hunks for large modified blocks."""
    old, new = _side(old_md), _side(new_md)
    hunks, _ = _hunks(old, new)
    if not hunks:
        return "(no block changes)"
    sections: list[str] = []
    hunk_count = 0
    for h in hunks:
        if h.i2 > h.i1:
            ob = old.doc.blocks
            old_start = ob[h.i1].start_line
            old_range = f"old L{old_start}-{ob[h.i2 - 1].end_line}"
            sec = ob[h.i1].section_id
        else:
            old_start = 0
            old_range = "old +"
            sec = new.doc.blocks[h.j1].section_id
        if h.j2 > h.j1:
            nb = new.doc.blocks
            new_start = nb[h.j1].start_line
            new_range = f"new L{new_start}-{nb[h.j2 - 1].end_line}"
        else:
            new_start = 0
            new_range = "new -"
        old_lines = _span_text(old, h.i1, h.i2).split("\n") if h.i2 > h.i1 else []
        new_lines = _span_text(new, h.j1, h.j2).split("\n") if h.j2 > h.j1 else []
        if old_lines and new_lines and len(old_lines) + len(new_lines) > 12:
            groups = list(difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_grouped_opcodes(n=2))
            for grp in groups:
                hunk_count += 1
                oi1, oi2 = grp[0][1], grp[-1][2]
                nj1, nj2 = grp[0][3], grp[-1][4]
                orng = f"old L{old_start + oi1}-{old_start + oi2 - 1}" if oi2 > oi1 else "old +"
                nrng = f"new L{new_start + nj1}-{new_start + nj2 - 1}" if nj2 > nj1 else "new -"
                sections.append(f"@@ {sec} {orng} -> {nrng} @@")
                for tag, i1, i2, j1, j2 in grp:
                    if tag == "equal":
                        sections.extend(" " + line for line in old_lines[i1:i2])
                    else:
                        if i2 > i1:
                            sections.extend("-" + line for line in old_lines[i1:i2])
                        if j2 > j1:
                            sections.extend("+" + line for line in new_lines[j1:j2])
        else:
            hunk_count += 1
            sections.append(f"@@ {sec} {old_range} -> {new_range} @@")
            sections.extend("-" + line for line in old_lines)
            sections.extend("+" + line for line in new_lines)
    return truncate_utf16("\n".join([f"diff: {hunk_count} changed hunk(s)", *sections]))
