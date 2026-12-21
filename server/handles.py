"""Unified file handles for REST pre-signed S3 URLs and native notion-file-block URLs.

Both URL shapes of one Notion file block map to the same ``⟨file:<8hex>:<name>⟩`` handle,
so REST GET/PATCH responses and native ``notion-fetch`` output share one canonical text and rev.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit

HANDLE_OPEN = "\u27e8"
HANDLE_CLOSE = "\u27e9"
HANDLE_PREFIX = HANDLE_OPEN + "file:"
HANDLE_RE = re.compile(HANDLE_OPEN + r"file:([0-9a-f]{8}):([^" + HANDLE_CLOSE + r"\s]{1,40})" + HANDLE_CLOSE)

_URL_RE = re.compile(
    r"=\"((?:https://|notion-file-block://)[^\"\n]+)\"|((?:https://|notion-file-block://)[^\s\"'<>`]+)",
    re.IGNORECASE,
)
_RECORD_RE = re.compile(r"^notion_record=block\.([0-9A-Za-z-]+)\.([0-9A-Za-z-]+)$")
_SECRET_PARAM_RE = re.compile(
    r"((?:X-Amz-(?:Signature|Credential|Security-Token|Date))|x-notion-signing-id|Signature)=[^&\s\"'<>#]+",
    re.IGNORECASE,
)
_NAME_BAD_RE = re.compile(r"[\s\"'<>()\[\]{}`\\|" + HANDLE_OPEN + HANDLE_CLOSE + r"\x00-\x1f\x7f]+")
_TRAILING_PUNCT = ".,;:!?"


@dataclass
class CanonicalResult:
    canonical_md: str
    rev: str
    handles: dict[str, dict] = field(default_factory=dict)
    has_transcript: bool = False


@dataclass
class FileRef:
    handle: str
    raw_url: str
    block_id: str
    file_id: str
    space_id: str
    name: str
    source: str

    def to_dict(self) -> dict:
        return {
            "raw_url": self.raw_url,
            "block_id": self.block_id,
            "file_id": self.file_id,
            "space_id": self.space_id,
            "name": self.name,
            "source": self.source,
        }


class UnknownHandleError(KeyError):
    def __init__(self, handles: list[str]):
        super().__init__(", ".join(handles))
        self.handles = handles


def normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def compute_rev(canonical_md: str) -> str:
    return hashlib.sha256(canonical_md.encode("utf-8")).hexdigest()[:12]


def sanitize_name(name: str) -> str:
    cleaned = _NAME_BAD_RE.sub("_", name).strip("_")
    cleaned = re.sub(r"_+", "_", cleaned)
    return cleaned[:40] or "file"


def _norm_id(value: str) -> str:
    """Hyphenated lowercase UUID form, so hyphen-less IDs key the same as the observed hyphenated ones."""
    raw = value.replace("-", "").lower()
    if re.fullmatch(r"[0-9a-f]{32}", raw):
        return f"{raw[:8]}-{raw[8:12]}-{raw[12:16]}-{raw[16:20]}-{raw[20:]}"
    return value


def _key(*parts: str) -> str:
    return hashlib.sha256("/".join(parts).encode()).hexdigest()[:8]


def _query_params(query: str) -> dict[str, str]:
    params: dict[str, str] = {}
    for part in query.replace("&amp;", "&").split("&"):
        if not part:
            continue
        k, _, v = part.partition("=")
        params.setdefault(unquote(k), unquote(v))
    return params


def is_signed_url(url: str) -> bool:
    try:
        parts = urlsplit(url.replace("&amp;", "&"))
    except ValueError:
        return False
    if parts.scheme.lower() != "https" or not parts.query:
        return False
    keys = {k.lower() for k in _query_params(parts.query)}
    return (
        "x-amz-signature" in keys
        or "x-amz-credential" in keys
        or ("expires" in keys and "signature" in keys)
    )


def _trim_candidate(url: str) -> str:
    while url:
        last = url[-1]
        if last == ")" and url.count("(") < url.count(")"):
            url = url[:-1]
        elif last == "]" and url.count("[") < url.count("]"):
            url = url[:-1]
        elif last in _TRAILING_PUNCT:
            url = url[:-1]
        else:
            break
    return url


def parse_file_url(url: str) -> FileRef | None:
    """Return the file reference for a REST signed or native file-block URL; None for any other URL."""
    try:
        parts = urlsplit(url.replace("&amp;", "&"))
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme == "notion-file-block":
        block_id = parts.netloc
        file_id = parts.path.strip("/").split("/")[0] if parts.path.strip("/") else ""
        params = _query_params(parts.query)
        space_id = params.get("space_id", "")
        name = params.get("name", "") or file_id
        if block_id and file_id and space_id:
            key = _key(_norm_id(space_id), _norm_id(file_id), _norm_id(block_id))
        else:
            key = _key(parts.netloc + parts.path)
        handle = f"{HANDLE_PREFIX}{key}:{sanitize_name(name)}{HANDLE_CLOSE}"
        return FileRef(handle, url, block_id, file_id, space_id, name, "native")
    if not is_signed_url(url):
        return None
    segs = parts.path.lstrip("/").split("/")
    record = _RECORD_RE.match(parts.fragment or "")
    if record and len(segs) == 3 and all(segs):
        space_id, file_id, filename = segs
        block_id = record.group(1)
        name = unquote(filename)
        key = _key(_norm_id(space_id), _norm_id(file_id), _norm_id(block_id))
        return FileRef(
            f"{HANDLE_PREFIX}{key}:{sanitize_name(name)}{HANDLE_CLOSE}",
            url, block_id, file_id, space_id, name, "rest",
        )
    name = unquote(parts.path.rsplit("/", 1)[-1])
    key = _key(parts.path)
    return FileRef(
        f"{HANDLE_PREFIX}{key}:{sanitize_name(name)}{HANDLE_CLOSE}",
        url,
        record.group(1) if record else "",
        segs[1] if len(segs) >= 2 else "",
        segs[0] if segs else "",
        name,
        "rest-fallback",
    )


def _url_candidates(text: str):
    """(start, end, url) for quoted attribute URLs (may contain spaces) and bare URLs."""
    for m in _URL_RE.finditer(text):
        if m.group(1) is not None:
            yield m.start(1), m.end(1), m.group(1)
        else:
            url = _trim_candidate(m.group(2))
            yield m.start(2), m.start(2) + len(url), url


def _iter_file_urls(text: str):
    for start, end, url in _url_candidates(text):
        ref = parse_file_url(url)
        if ref is not None:
            yield start, end, ref


def replace_file_urls(text: str) -> tuple[str, dict[str, dict]]:
    handles: dict[str, dict] = {}
    out: list[str] = []
    pos = 0
    for start, end, ref in _iter_file_urls(text):
        out.append(text[pos:start])
        out.append(ref.handle)
        handles.setdefault(ref.handle, ref.to_dict())
        pos = end
    out.append(text[pos:])
    return "".join(out), handles


def canonicalize_markdown(raw_md: str) -> CanonicalResult:
    canonical, handles = replace_file_urls(normalize_newlines(raw_md))
    return CanonicalResult(
        canonical_md=canonical,
        rev=compute_rev(canonical),
        handles=handles,
        has_transcript="<meeting-notes-section-transcript" in canonical,
    )


def extract_handles(md: str) -> list[str]:
    """All well-formed handles in order of appearance (duplicates kept)."""
    return [m.group(0) for m in HANDLE_RE.finditer(md)]


def expand_handles(md: str, handles_map: dict[str, dict], *, strict: bool = False) -> str:
    """Replace handles with their raw URLs; unknown handles stay as-is unless ``strict``."""
    missing: list[str] = []

    def sub(m: re.Match) -> str:
        info = handles_map.get(m.group(0))
        if info is None:
            missing.append(m.group(0))
            return m.group(0)
        return info["raw_url"]

    out = HANDLE_RE.sub(sub, md)
    if strict and missing:
        raise UnknownHandleError(sorted(set(missing)))
    return out


def redact_signed_urls(text: str) -> str:
    """Strip signature-bearing query strings so logs and errors never echo S3 credentials."""
    out: list[str] = []
    pos = 0
    for start, end, url in _url_candidates(text):
        if not is_signed_url(url):
            continue
        parts = urlsplit(url.replace("&amp;", "&"))
        redacted = f"{parts.scheme}://{parts.netloc}{parts.path}?<redacted>"
        if parts.fragment:
            redacted += "#" + parts.fragment
        out.append(text[pos:start])
        out.append(redacted)
        pos = end
    out.append(text[pos:])
    return _SECRET_PARAM_RE.sub(lambda m: f"{m.group(1)}=<redacted>", "".join(out))
