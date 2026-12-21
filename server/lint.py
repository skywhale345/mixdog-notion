"""Local pre-write linter for Notion-flavored Markdown v2, file handles and delete safety."""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from typing import Iterable

from .handles import HANDLE_OPEN, HANDLE_RE
from .parser import MEDIA_TAGS, TRANSCRIPT_TAG, _fence_closes, _fence_open

UNCLOSED_FENCE = "UNCLOSED_FENCE"
UNCLOSED_TAG = "UNCLOSED_TAG"
UNEXPECTED_CLOSE_TAG = "UNEXPECTED_CLOSE_TAG"
MEDIA_SPLIT = "MEDIA_SPLIT"
MEDIA_MALFORMED = "MEDIA_MALFORMED"
DUPLICATE_HANDLE = "DUPLICATE_HANDLE"
CORRUPT_HANDLE = "CORRUPT_HANDLE"
UNKNOWN_HANDLE = "UNKNOWN_HANDLE"
TRANSCRIPT_READONLY = "TRANSCRIPT_READONLY"
DELETE_GUARD = "DELETE_GUARD"

DELETE_RATIO_LIMIT = 0.30
LINT_TAGS = frozenset({
    "toggle", "callout", "table", "columns", "column", "meeting-notes", TRANSCRIPT_TAG,
    "synced-block", "page", "database",
}) | MEDIA_TAGS

_TAG_TOKEN_RE = re.compile(r"(?<!\\)<(/?)([A-Za-z][\w-]*)(?=[\s>/])[^>]*>")
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
_TRANSCRIPT_RE = re.compile(
    r"<" + TRANSCRIPT_TAG + r"(?=[\s>/])[\s\S]*?(?:</" + TRANSCRIPT_TAG + r"\s*>|/>)"
)
_CHILD_REF_RE = re.compile(r"(?<!\\)<(page|database)(?=[\s>/])[^>]*?\burl=\"([^\"]+)\"")


@dataclass
class LintIssue:
    code: str
    message: str
    line: int | None = None

    def __str__(self) -> str:
        where = f" (line {self.line})" if self.line else ""
        return f"{self.code}{where}: {self.message}"


class LintError(ValueError):
    def __init__(self, issues: list[LintIssue]):
        super().__init__(format_issues(issues))
        self.issues = issues

    @property
    def code(self) -> str:
        return self.issues[0].code if self.issues else "LINT_ERROR"


def format_issues(issues: list[LintIssue]) -> str:
    return "\n".join(str(i) for i in issues)


def _check_structure(md: str) -> list[LintIssue]:
    issues: list[LintIssue] = []
    stack: list[tuple[str, int]] = []
    fence = None
    fence_line = 0
    for ln, line in enumerate(md.split("\n"), 1):
        if fence is not None:
            if _fence_closes(line, fence):
                fence = None
            continue
        opened = _fence_open(line)
        if opened:
            fence, fence_line = opened, ln
            continue
        for m in _TAG_TOKEN_RE.finditer(_INLINE_CODE_RE.sub("", line)):
            closing, name = m.group(1), m.group(2).lower()
            if name not in LINT_TAGS or m.group(0).endswith("/>"):
                continue
            if not closing:
                if name in MEDIA_TAGS and any(s[0] in MEDIA_TAGS for s in stack):
                    issues.append(LintIssue(MEDIA_MALFORMED, f"<{name}> nested inside another media block", ln))
                stack.append((name, ln))
                continue
            if stack and stack[-1][0] == name:
                stack.pop()
            elif any(s[0] == name for s in stack):
                while stack[-1][0] != name:
                    inner, inner_ln = stack.pop()
                    issues.append(_unclosed(inner, inner_ln))
                stack.pop()
            else:
                code = MEDIA_SPLIT if name in MEDIA_TAGS else UNEXPECTED_CLOSE_TAG
                issues.append(LintIssue(code, f"</{name}> without matching opening tag", ln))
    if fence is not None:
        issues.append(LintIssue(UNCLOSED_FENCE, "code fence is never closed", fence_line))
    issues.extend(_unclosed(name, ln) for name, ln in stack)
    return issues


def _unclosed(name: str, line: int) -> LintIssue:
    if name in MEDIA_TAGS:
        return LintIssue(MEDIA_SPLIT, f"<{name}> block is split or missing </{name}>", line)
    return LintIssue(UNCLOSED_TAG, f"<{name}> is never closed", line)


def _line_of(md: str, offset: int) -> int:
    return md.count("\n", 0, offset) + 1


def _check_handles(md: str, known_handles: Iterable[str] | None) -> list[LintIssue]:
    issues: list[LintIssue] = []
    seen: dict[str, int] = {}
    valid_starts = set()
    for m in HANDLE_RE.finditer(md):
        valid_starts.add(m.start())
        handle, ln = m.group(0), _line_of(md, m.start())
        if handle in seen:
            issues.append(LintIssue(DUPLICATE_HANDLE, f"{handle} already placed on line {seen[handle]}", ln))
        else:
            seen[handle] = ln
    known = set(known_handles) if known_handles is not None else None
    if known is not None:
        for handle, ln in seen.items():
            if handle not in known:
                issues.append(LintIssue(UNKNOWN_HANDLE, f"{handle} is not a file of this page", ln))
    pos = md.find(HANDLE_OPEN + "file")
    while pos != -1:
        if pos not in valid_starts:
            snippet = md[pos:pos + 60].split("\n", 1)[0]
            issues.append(LintIssue(CORRUPT_HANDLE, f"malformed file handle {snippet!r}", _line_of(md, pos)))
        pos = md.find(HANDLE_OPEN + "file", pos + 1)
    return issues


def _check_transcript(md: str, base_md: str) -> list[LintIssue]:
    if _TRANSCRIPT_RE.findall(base_md) != _TRANSCRIPT_RE.findall(md):
        m = _TRANSCRIPT_RE.search(md) or _TRANSCRIPT_RE.search(base_md)
        line = _line_of(md, m.start()) if m and m.string is md else None
        return [LintIssue(TRANSCRIPT_READONLY, "meeting-notes transcript is read-only and must stay unchanged", line)]
    return []


def deleted_ratio(base_md: str, md: str) -> float:
    if not base_md:
        return 0.0
    a = base_md.splitlines(keepends=True)
    b = md.splitlines(keepends=True)
    deleted = 0
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        old = sum(len(x) for x in a[i1:i2])
        if tag == "delete":
            deleted += old
        elif tag == "replace":
            deleted += max(0, old - sum(len(x) for x in b[j1:j2]))
    return deleted / len(base_md)


def _check_delete(md: str, base_md: str) -> list[LintIssue]:
    issues: list[LintIssue] = []
    remaining = {(t, u) for t, u in _CHILD_REF_RE.findall(md)}
    for m in _CHILD_REF_RE.finditer(base_md):
        if (m.group(1), m.group(2)) not in remaining:
            issues.append(LintIssue(
                DELETE_GUARD,
                f"edit removes child <{m.group(1)}> {m.group(2)}; pass allow_delete=true to permit",
                _line_of(base_md, m.start()),
            ))
    ratio = deleted_ratio(base_md, md)
    if ratio > DELETE_RATIO_LIMIT:
        issues.append(LintIssue(
            DELETE_GUARD,
            f"edit deletes {ratio:.0%} of the page (limit {DELETE_RATIO_LIMIT:.0%}); pass allow_delete=true to permit",
        ))
    return issues


def lint_markdown(
    md: str,
    *,
    base_md: str | None = None,
    known_handles: Iterable[str] | None = None,
    allow_delete: bool = False,
) -> list[LintIssue]:
    """Return every issue blocking a write of ``md`` (empty list when clean).

    ``base_md`` enables the transcript and delete guards; ``known_handles`` enables UNKNOWN_HANDLE.
    """
    issues = _check_structure(md) + _check_handles(md, known_handles)
    if base_md is not None:
        issues += _check_transcript(md, base_md)
        if not allow_delete:
            issues += _check_delete(md, base_md)
    return issues


def ensure_clean(md: str, **kwargs) -> None:
    issues = lint_markdown(md, **kwargs)
    if issues:
        raise LintError(issues)
