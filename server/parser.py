"""Notion-flavored Markdown (v2) block parser, outline and slicers.

Blocks are top-level spans of the canonical text with exact offsets, so any untouched
block can be reproduced byte-for-byte from ``Doc.text``.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from functools import lru_cache

from .handles import HANDLE_RE

MAX_OUTPUT_UTF16 = 45_000

MEDIA_TAGS = frozenset({"embed", "image", "file", "pdf", "audio", "video"})
CONTAINER_TAGS = frozenset({
    "toggle", "callout", "quote", "columns", "column", "tabs", "tab", "meeting-notes",
    "synced-block", "synced-block-reference", "details", "ul", "ol", "li", "mail",
})
INLINE_TAGS = frozenset({
    "b", "i", "s", "u", "span", "mention", "date", "link-preview", "br", "a", "code", "em",
    "strong", "sup", "sub",
})
TRANSCRIPT_TAG = "meeting-notes-section-transcript"

_HEADING_RE = re.compile(r"^(#{1,6})(?:[ \t]+(.*?))?[ \t]*$")
_FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$")
_LIST_RE = re.compile(r"^(?:[-*+]|\d+[.)])(?:[ \t]|$)")
_TAG_START_RE = re.compile(r"^<([A-Za-z][\w-]*)(?=[\s>/])")
_ATTR_RE = re.compile(r"([\w-]+)=\"([^\"]*)\"")
_DIVIDER_RE = re.compile(r"^(?:-{3,}|\*{3,}|_{3,})[ \t]*$")
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
_STRIP_TAGS_RE = re.compile(r"<[^>]+>")


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def est_tokens(text: str) -> int:
    return math.ceil(utf16_len(text) / 3.5)


def utf16_prefix_end(text: str, start: int, limit: int) -> int:
    """Largest char index ``end`` such that ``text[start:end]`` fits in ``limit`` UTF-16 units."""
    chunk = text[start:start + limit]
    if utf16_len(chunk) <= limit:
        return start + len(chunk)
    used = 0
    end = start
    for ch in chunk:
        width = 2 if ord(ch) > 0xFFFF else 1
        if used + width > limit:
            break
        used += width
        end += 1
    return end


def truncate_utf16(text: str, limit: int = MAX_OUTPUT_UTF16, *, line_boundary: bool = True) -> str:
    end = utf16_prefix_end(text, 0, limit)
    if end >= len(text):
        return text
    if line_boundary:
        nl = text.rfind("\n", 0, end)
        if nl > 0:
            end = nl
    return text[:end]


@dataclass
class Page:
    text: str
    start: int
    end: int
    next_cursor: int | None


def paginate_utf16(text: str, cursor: int = 0, limit: int = MAX_OUTPUT_UTF16) -> Page:
    """One page of ``text`` from char offset ``cursor``, cut after a newline when possible."""
    cursor = max(0, min(cursor, len(text)))
    end = utf16_prefix_end(text, cursor, limit)
    if end < len(text):
        nl = text.rfind("\n", cursor, end)
        if nl >= cursor:
            end = nl + 1
    return Page(text[cursor:end], cursor, end, end if end < len(text) else None)


@dataclass
class Block:
    idx: int
    kind: str
    start_line: int
    end_line: int
    start_offset: int
    end_offset: int
    text: str
    section_id: str = "s0"
    tag: str | None = None
    attrs: dict = field(default_factory=dict)
    level: int = 0
    depth: int = 0
    readonly: bool = False
    unclosed: bool = False
    file_handles: list[str] = field(default_factory=list)
    est_tokens: int = 0

    @property
    def block_idx(self) -> int:
        return self.idx

    @property
    def summary(self) -> str:
        if self.kind == "heading":
            return _heading_title(self.text.split("\n", 1)[0])
        for line in self.text.split("\n"):
            plain = _STRIP_TAGS_RE.sub("", line).strip()
            if plain:
                return plain
        return self.text.split("\n", 1)[0].strip()


@dataclass
class Section:
    id: str
    title: str
    level: int
    depth: int
    parent_id: str | None
    first_block: int
    last_block: int
    start_line: int
    end_line: int
    start_offset: int
    end_offset: int
    est_tokens: int


@dataclass
class Doc:
    text: str
    line_starts: list[int]
    blocks: list[Block]
    sections: list[Section]

    @property
    def line_count(self) -> int:
        if not self.text:
            return 0
        return len(self.line_starts) - (1 if self.text.endswith("\n") else 0)

    def line_offset(self, line: int) -> int:
        return self.line_starts[line - 1]

    def line_end(self, line: int) -> int:
        if line < len(self.line_starts):
            return self.line_starts[line] - 1
        return len(self.text)

    def line_of(self, offset: int) -> int:
        lo, hi = 0, len(self.line_starts) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self.line_starts[mid] <= offset:
                lo = mid
            else:
                hi = mid - 1
        return lo + 1

    def block_at(self, offset: int) -> Block | None:
        for block in self.blocks:
            if block.start_offset <= offset <= block.end_offset:
                return block
            if block.start_offset > offset:
                return None
        return None

    def section(self, section_id: str) -> Section | None:
        for sec in self.sections:
            if sec.id == section_id:
                return sec
        return None

    def segments(self) -> tuple[list[tuple[str, str]], str]:
        """``[(gap_before, content)]`` per block plus the trailing suffix; joins back to ``text``."""
        out: list[tuple[str, str]] = []
        pos = 0
        for block in self.blocks:
            out.append((self.text[pos:block.start_offset], block.text))
            pos = block.end_offset
        return out, self.text[pos:]


def _heading_title(line: str) -> str:
    m = _HEADING_RE.match(line)
    if m:
        return (m.group(2) or "").strip()
    return _STRIP_TAGS_RE.sub("", line).strip()


@lru_cache(maxsize=64)
def _tag_res(name: str) -> tuple[re.Pattern, re.Pattern]:
    esc = re.escape(name)
    return (
        re.compile(r"(?<!\\)<" + esc + r"(?=[\s>/])[^>]*>"),
        re.compile(r"(?<!\\)</" + esc + r"\s*>"),
    )


def tag_balance(line: str, name: str) -> int:
    """Opens minus closes of ``name`` on one line, ignoring inline code, escapes and self-closing tags."""
    line = _INLINE_CODE_RE.sub("", line)
    open_re, close_re = _tag_res(name)
    opens = sum(1 for m in open_re.finditer(line) if not m.group(0).endswith("/>"))
    return opens - len(close_re.findall(line))


def _fence_open(line: str) -> tuple[str, int] | None:
    m = _FENCE_RE.match(line)
    if not m:
        return None
    fence = m.group(1)
    if fence[0] == "`" and "`" in m.group(2):
        return None
    return fence[0], len(fence)


def _fence_closes(line: str, fence: tuple[str, int]) -> bool:
    s = line.strip()
    return len(s) >= fence[1] and set(s) == {fence[0]}


def find_fence_end(lines: list[str], i: int) -> int | None:
    fence = _fence_open(lines[i])
    for k in range(i + 1, len(lines)):
        if _fence_closes(lines[k], fence):
            return k
    return None


def find_tag_end(lines: list[str], i: int, name: str) -> int | None:
    depth = 0
    fence = None
    for k in range(i, len(lines)):
        line = lines[k]
        if fence is not None:
            if _fence_closes(line, fence):
                fence = None
            continue
        if k > i and _fence_open(line):
            fence = _fence_open(line)
            continue
        depth += tag_balance(line, name)
        if depth <= 0:
            return k
    return None


def _tag_name(line: str) -> str | None:
    m = _TAG_START_RE.match(line.lstrip())
    return m.group(1).lower() if m else None


def _starts_block(line: str) -> bool:
    s = line.lstrip()
    if not s:
        return True
    if _HEADING_RE.match(line) or _fence_open(line) or _LIST_RE.match(line):
        return True
    if s.startswith("|") or s.startswith(">") or s.strip() == "$$":
        return True
    name = _tag_name(line)
    return name is not None and name not in INLINE_TAGS


def _container_depth(text: str) -> int:
    depth = best = 0
    for m in re.finditer(r"(?<!\\)<(/?)([A-Za-z][\w-]*)(?=[\s>/])[^>]*>", _INLINE_CODE_RE.sub("", text)):
        name = m.group(2).lower()
        if name not in CONTAINER_TAGS or m.group(0).endswith("/>"):
            continue
        depth += -1 if m.group(1) else 1
        best = max(best, depth)
    return best


def _scan(lines: list[str], i: int) -> tuple[str, int, dict]:
    """Classify the block starting at line ``i``; return (kind, end_line_idx, extra)."""
    n = len(lines)
    line = lines[i]
    s = line.lstrip()
    if _fence_open(line):
        end = find_fence_end(lines, i)
        return ("code", end, {}) if end is not None else ("code", n - 1, {"unclosed": True})
    m = _HEADING_RE.match(line)
    if m:
        return "heading", i, {"level": len(m.group(1))}
    if s.strip() == "$$":
        for k in range(i + 1, n):
            if lines[k].strip() == "$$":
                return "equation", k, {}
    name = _tag_name(line)
    if name is not None and name not in INLINE_TAGS:
        end = find_tag_end(lines, i, name)
        attrs = dict(_ATTR_RE.findall(s.split(">", 1)[0]))
        extra = {"tag": name, "attrs": attrs}
        if end is not None:
            if name in MEDIA_TAGS:
                kind = "media_atomic"
            elif name == TRANSCRIPT_TAG:
                kind = "transcript"
            elif name in ("toggle", "callout", "table", "page", "database"):
                kind = name
                if name == "toggle":
                    hm = re.fullmatch(r"h([1-6])", attrs.get("heading", ""), re.IGNORECASE)
                    if hm:
                        extra["level"] = int(hm.group(1))
            elif re.fullmatch(r"h[1-6]", name):
                kind = "heading"
                extra["level"] = int(name[1])
            else:
                kind = "block"
            return kind, end, extra
        extra["unclosed"] = True
        return "paragraph", _paragraph_end(lines, i), extra
    if s.startswith("|"):
        k = i
        while k + 1 < n and lines[k + 1].lstrip().startswith("|"):
            k += 1
        return "table", k, {}
    if s.startswith(">"):
        k = i
        while k + 1 < n and lines[k + 1].lstrip().startswith(">"):
            k += 1
        return "quote", k, {}
    if _DIVIDER_RE.match(line):
        return "divider", i, {}
    if _LIST_RE.match(line):
        k = i
        while k + 1 < n:
            nxt = lines[k + 1]
            if nxt.strip() and (_LIST_RE.match(nxt) or nxt[:1] in (" ", "\t")):
                k += 1
                continue
            break
        return "list", k, {}
    return "paragraph", _paragraph_end(lines, i), {}


def _paragraph_end(lines: list[str], i: int) -> int:
    k = i
    while k + 1 < len(lines) and lines[k + 1].strip() and not _starts_block(lines[k + 1]):
        k += 1
    return k


def _absorb_indented(lines: list[str], end: int) -> int:
    """Indented child lines (optionally after blank lines) belong to the preceding block."""
    k = end
    while True:
        j = k + 1
        while j < len(lines) and not lines[j].strip():
            j += 1
        if j < len(lines) and lines[j][:1] in (" ", "\t"):
            k = j
            fence = _fence_open(lines[j])
            if fence:
                close = find_fence_end(lines, j)
                k = close if close is not None else len(lines) - 1
            continue
        return k


def parse_markdown(text: str) -> Doc:
    lines = text.split("\n")
    line_starts = [0]
    for line in lines[:-1]:
        line_starts.append(line_starts[-1] + len(line) + 1)
    blocks: list[Block] = []
    i = 0
    while i < len(lines):
        if not lines[i].strip():
            i += 1
            continue
        kind, end, extra = _scan(lines, i)
        if kind in ("paragraph", "list") and not extra.get("tag"):
            end = _absorb_indented(lines, end)
        start_off = line_starts[i]
        end_off = line_starts[end] + len(lines[end])
        body = text[start_off:end_off]
        blocks.append(Block(
            idx=len(blocks), kind=kind, start_line=i + 1, end_line=end + 1,
            start_offset=start_off, end_offset=end_off, text=body,
            tag=extra.get("tag"), attrs=extra.get("attrs", {}), level=extra.get("level", 0),
            depth=_container_depth(body), readonly=("<" + TRANSCRIPT_TAG) in body,
            unclosed=extra.get("unclosed", False),
            file_handles=[m.group(0) for m in HANDLE_RE.finditer(body)],
            est_tokens=est_tokens(body),
        ))
        i = end + 1
    doc = Doc(text, line_starts, blocks, [])
    doc.sections = _build_sections(doc)
    return doc


def _build_sections(doc: Doc) -> list[Section]:
    blocks = doc.blocks
    heads: list[tuple[int, str, int, str | None, int, bool]] = []
    stack: list[list] = []
    top = 0
    current = "s0"
    for block in blocks:
        is_toggle_head = block.kind == "toggle" and block.level > 0
        if block.kind == "heading" or is_toggle_head:
            while stack and stack[-1][1] >= block.level:
                stack.pop()
            if stack:
                stack[-1][2] += 1
                sid = f"{stack[-1][0]}.{stack[-1][2]}"
                parent = stack[-1][0]
            else:
                top += 1
                sid, parent = f"s{top}", None
            heads.append((block.idx, sid, block.level, parent, len(stack), is_toggle_head))
            block.section_id = sid
            if is_toggle_head:
                # Toggle heading blocks contain their own body; following sibling blocks fall back to the parent.
                current = stack[-1][0] if stack else "s0"
            else:
                stack.append([sid, block.level, 0])
                current = sid
        else:
            block.section_id = current
    sections: list[Section] = []

    def make(sid, title, level, depth, parent, first, last):
        start_off, end_off = blocks[first].start_offset, blocks[last].end_offset
        return Section(
            sid, title, level, depth, parent, first, last,
            blocks[first].start_line, blocks[last].end_line, start_off, end_off,
            est_tokens(doc.text[start_off:end_off]),
        )

    first_head = heads[0][0] if heads else len(blocks)
    if first_head > 0:
        sections.append(make("s0", "(intro)", 0, 0, None, 0, first_head - 1))
    for n, (idx, sid, level, parent, depth, is_toggle_head) in enumerate(heads):
        if is_toggle_head:
            last = idx
        else:
            last = len(blocks) - 1
            for later_idx, _, later_level, _, _, _ in heads[n + 1:]:
                if later_level <= level:
                    last = later_idx - 1
                    break
        sections.append(make(sid, blocks[idx].summary, level, depth, parent, idx, last))
    return sections


# ---------------------------------------------------------------- outline


def _clip(text: str, width: int = 72) -> str:
    text = " ".join(text.split())
    return text if len(text) <= width else text[: width - 1] + "…"


def format_outline(
    doc: Doc,
    unknown_block_ids=(),
    max_entries: int = 120,
    preview_chars: int = 2000,
) -> str:
    entries: list[tuple[int, str]] = []
    if doc.sections and any(s.id != "s0" for s in doc.sections):
        sec_by_head = {s.first_block: s for s in doc.sections if s.id != "s0"}
        for sec in doc.sections:
            if sec.id == "s0":
                entries.append((0, f"s0  L{sec.start_line}-{sec.end_line}  ~{sec.est_tokens}t  (intro)"))
        for block in doc.blocks:
            sec = sec_by_head.get(block.idx)
            if sec is not None:
                if block.kind == "toggle":
                    label = f"toggle {block.attrs['heading']}: {_clip(sec.title)}"
                else:
                    label = f"{'#' * sec.level} {_clip(sec.title)}"
                entries.append((sec.depth, f"{'  ' * sec.depth}{sec.id}  L{sec.start_line}-{sec.end_line}"
                                f"  ~{sec.est_tokens}t  {label}"))
    else:
        for block in doc.blocks:
            entries.append((0, f"b{block.idx}  L{block.start_line}-{block.end_line}"
                            f"  ~{block.est_tokens}t  {block.kind}: {_clip(block.summary)}"))
    total = len(entries)
    while len(entries) > max_entries:
        deepest = max(d for d, _ in entries)
        if deepest == 0:
            break
        entries = [e for e in entries if e[0] < deepest]
    if len(entries) > max_entries:
        entries = entries[:max_entries]
    real_sections = [s for s in doc.sections if s.id != "s0"]
    out = [
        f"outline: {len(real_sections)} sections | {len(doc.blocks)} blocks | "
        f"{doc.line_count} lines | ~{est_tokens(doc.text)} tokens"
    ]
    out.extend(text for _, text in entries)
    if len(entries) < total:
        out.append(f"(+{total - len(entries)} entries folded; use at=<id> to read deeper)")
    unknown = list(unknown_block_ids)
    if unknown:
        out.append("unknown blocks (read with at=uN): " + ", ".join(f"u{n}={bid}" for n, bid in enumerate(unknown, 1)))
    if preview_chars > 0 and doc.text:
        out.append("--- preview ---")
        out.append(truncate_utf16(doc.text, preview_chars))
    return truncate_utf16("\n".join(out))


# ---------------------------------------------------------------- slicing


class AtError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code


@dataclass
class SliceResult:
    kind: str
    label: str
    text: str
    start_line: int
    end_line: int
    start_offset: int
    end_offset: int
    section_id: str | None = None
    unknown_index: int | None = None


_LINES_AT_RE = re.compile(r"^L?(\d+)\s*(?:[-:~]\s*L?(\d+))?$")
_SECTION_AT_RE = re.compile(r"^s\d+(?:\.\d+)*$")
_BLOCK_AT_RE = re.compile(r"^b(\d+)$")
_UNKNOWN_AT_RE = re.compile(r"^u(\d+)$")


def _norm_title(text: str) -> str:
    return " ".join(text.lstrip("#").split()).casefold()


def slice_at(doc: Doc, at: str) -> SliceResult:
    at = at.strip()
    if not at:
        raise AtError("AT_INVALID", "empty at")
    m = _UNKNOWN_AT_RE.match(at)
    if m:
        return SliceResult("unknown", at, "", 0, 0, 0, 0, unknown_index=int(m.group(1)))
    m = _LINES_AT_RE.match(at)
    if m:
        a = int(m.group(1))
        b = int(m.group(2) or a)
        total = doc.line_count
        if a < 1 or a > b or a > max(total, 1):
            raise AtError("AT_INVALID", f"line range {a}-{b} outside 1-{total}")
        b = min(b, max(total, 1))
        start, end = doc.line_offset(a), doc.line_end(b)
        return SliceResult("lines", f"{a}-{b}", doc.text[start:end], a, b, start, end)
    if _SECTION_AT_RE.match(at):
        sec = doc.section(at)
        if sec is None:
            raise AtError("AT_NOT_FOUND", f"no section {at}")
        return _section_slice(doc, sec)
    m = _BLOCK_AT_RE.match(at)
    if m:
        idx = int(m.group(1))
        if idx >= len(doc.blocks):
            raise AtError("AT_NOT_FOUND", f"no block {at} (blocks b0-b{len(doc.blocks) - 1})")
        blk = doc.blocks[idx]
        return SliceResult("block", at, blk.text, blk.start_line, blk.end_line,
                           blk.start_offset, blk.end_offset, section_id=blk.section_id)
    want = _norm_title(at)
    real = [s for s in doc.sections if s.id != "s0"]
    exact = [s for s in real if _norm_title(s.title) == want]
    if len(exact) == 1:
        return _section_slice(doc, exact[0])
    partial = exact or [s for s in real if want in _norm_title(s.title)]
    if len(partial) == 1:
        return _section_slice(doc, partial[0])
    if not partial:
        raise AtError("AT_NOT_FOUND", f"no section/heading matches {at!r}")
    raise AtError("AT_AMBIGUOUS", f"{at!r} matches " + ", ".join(f"{s.id} ({_clip(s.title, 40)})" for s in partial))


def _section_slice(doc: Doc, sec: Section) -> SliceResult:
    return SliceResult("section", sec.id, doc.text[sec.start_offset:sec.end_offset],
                       sec.start_line, sec.end_line, sec.start_offset, sec.end_offset, section_id=sec.id)


# ---------------------------------------------------------------- search & lines


def format_lines(text: str, start_line: int = 1) -> str:
    lines = text.split("\n")
    if text.endswith("\n"):
        lines.pop()
    return "\n".join(f"{n}\t{line}" for n, line in enumerate(lines, start_line))


def _section_for_line(doc: Doc, line: int) -> str:
    sid = "s0"
    for block in doc.blocks:
        if block.start_line > line:
            break
        sid = block.section_id
    return sid


def search_in_doc(doc: Doc, pattern: str, context_lines: int = 2) -> str:
    lines = doc.text.split("\n")
    if doc.text.endswith("\n"):
        lines.pop()
    try:
        rx = re.compile(pattern)
    except re.error:
        rx = re.compile(re.escape(pattern))
    note = ""
    hits = [n for n, line in enumerate(lines) if rx.search(line)]
    if not hits:
        rx = re.compile(rx.pattern, re.IGNORECASE)
        hits = [n for n, line in enumerate(lines) if rx.search(line)]
        note = " (case-insensitive)"
    if not hits:
        return f"find {pattern!r}: 0 matches"
    hunks: list[list[int]] = []
    for n in hits:
        lo, hi = max(0, n - context_lines), min(len(lines) - 1, n + context_lines)
        if hunks and lo <= hunks[-1][1] + 1:
            hunks[-1][1] = max(hunks[-1][1], hi)
        else:
            hunks.append([lo, hi])
    hit_set = set(hits)
    out = [f"find {pattern!r}: {len(hits)} matches in {len(hunks)} hunks{note}"]
    for lo, hi in hunks:
        out.append(f"@@ {_section_for_line(doc, lo + 1)} L{lo + 1}-{hi + 1}")
        for n in range(lo, hi + 1):
            out.append(f"{n + 1}{':' if n in hit_set else '-'}\t{lines[n]}")
    return truncate_utf16("\n".join(out))
