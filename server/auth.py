"""Token storage and loading for mixdog-notion.

DPAPI blobs are hex strings byte-compatible with PowerShell
``ConvertFrom-SecureString`` (no key): ``CryptProtectData`` over the UTF-16LE
token, hex-encoded. Token values never appear in reprs, errors, or logs.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping, Optional

PLUGIN_NAME = "mixdog-notion"
TOKEN_FILE_NAME = "token.dpapi"
TOKEN_PREFIXES = ("ntn_", "secret_")

SOURCE_NOTION_TOKEN_FILE = "NOTION_TOKEN_FILE"
SOURCE_PLUGIN_STORE = "plugin-store"
SOURCE_NOTION_TOKEN = "NOTION_TOKEN"

CRYPTPROTECT_UI_FORBIDDEN = 0x1

_HEX_RE = re.compile(r"[0-9a-fA-F]+")


class TokenError(Exception):
    """Token missing, unreadable, or undecryptable. Messages never contain the token."""


class DPAPIError(TokenError):
    pass


def _env_value(env: Mapping[str, str], key: str) -> Optional[str]:
    value = (env.get(key) or "").strip()
    # An unsubstituted manifest placeholder such as "${MIXDOG_PLUGIN_DATA}" means "unset".
    if not value or "${" in value:
        return None
    return value


def _registered_plugin_id(data_base: Path, plugin_root: Path) -> Optional[str]:
    registry = data_base / "plugins" / "registry.json"
    try:
        doc = json.loads(registry.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    entries = doc.get("plugins") if isinstance(doc, dict) else doc
    if not isinstance(entries, list):
        return None
    target = os.path.normcase(os.path.abspath(str(plugin_root)))
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        root = entry.get("root")
        pid = entry.get("id")
        if isinstance(root, str) and isinstance(pid, str) and pid.strip():
            if os.path.normcase(os.path.abspath(root)) == target:
                return pid.strip()
    return None


def resolve_plugin_data_dir(env: Optional[Mapping[str, str]] = None) -> Path:
    env = os.environ if env is None else env
    explicit = _env_value(env, "MIXDOG_PLUGIN_DATA")
    if explicit:
        return Path(explicit)
    data_dir = _env_value(env, "MIXDOG_DATA_DIR")
    if data_dir:
        base = Path(data_dir)
    else:
        home = _env_value(env, "MIXDOG_HOME")
        base = (Path(home) if home else Path.home() / ".mixdog") / "data"
    plugin_id = _registered_plugin_id(base, resolve_plugin_root(env)) or PLUGIN_NAME
    return base / "plugins" / "data" / plugin_id

def resolve_plugin_root(env: Optional[Mapping[str, str]] = None) -> Path:
    env = os.environ if env is None else env
    root = _env_value(env, "MIXDOG_PLUGIN_ROOT")
    return Path(root) if root else Path(__file__).resolve().parents[1]


# --- Windows DPAPI -----------------------------------------------------------


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


_dpapi_funcs = None


def _dpapi():
    global _dpapi_funcs
    if _dpapi_funcs is None:
        if sys.platform != "win32":
            raise DPAPIError("Windows DPAPI is only available on Windows")
        from ctypes import wintypes

        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        blob_p = ctypes.POINTER(_DataBlob)
        protect = crypt32.CryptProtectData
        protect.argtypes = [blob_p, wintypes.LPCWSTR, blob_p, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, blob_p]
        protect.restype = wintypes.BOOL
        unprotect = crypt32.CryptUnprotectData
        unprotect.argtypes = [blob_p, ctypes.c_void_p, blob_p, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, blob_p]
        unprotect.restype = wintypes.BOOL
        local_free = kernel32.LocalFree
        local_free.argtypes = [ctypes.c_void_p]
        local_free.restype = ctypes.c_void_p
        _dpapi_funcs = (protect, unprotect, local_free)
    return _dpapi_funcs


def _dpapi_call(protect: bool, data: bytes) -> bytes:
    fn_protect, fn_unprotect, local_free = _dpapi()
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = _DataBlob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _DataBlob()
    fn = fn_protect if protect else fn_unprotect
    ok = fn(ctypes.byref(blob_in), None, None, None, None, CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out))
    ctypes.memset(buf, 0, len(data))
    if not ok:
        name = "CryptProtectData" if protect else "CryptUnprotectData"
        raise DPAPIError(f"{name} failed (winerror={ctypes.get_last_error()})")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        if not protect:
            ctypes.memset(blob_out.pbData, 0, blob_out.cbData)
        local_free(ctypes.cast(blob_out.pbData, ctypes.c_void_p))


def dpapi_protect(data: bytes) -> bytes:
    return _dpapi_call(True, data)


def dpapi_unprotect(blob: bytes) -> bytes:
    return _dpapi_call(False, blob)


def encrypt_token_hex(token: str) -> str:
    """Same output format as PowerShell ``ConvertFrom-SecureString`` without a key."""
    return dpapi_protect(token.encode("utf-16-le")).hex()


def decrypt_token_hex(text: str) -> str:
    text = text.strip()
    if not text or not _HEX_RE.fullmatch(text) or len(text) % 2:
        raise DPAPIError("token data is not a DPAPI hex string")
    try:
        return dpapi_unprotect(bytes.fromhex(text)).decode("utf-16-le").strip()
    except UnicodeDecodeError:
        raise DPAPIError("decrypted token is not valid UTF-16LE") from None


def read_token_file(path: os.PathLike | str) -> str:
    """Read a DPAPI hex token file or a plaintext ``ntn_``/``secret_`` single-line file."""
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise TokenError(f"cannot read token file {path} ({exc.strerror or type(exc).__name__})") from None
    try:
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            text = raw.decode("utf-16")
        else:
            text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise TokenError(f"token file {path} has an unknown text encoding") from None
    text = text.strip()
    if not text:
        raise TokenError(f"token file {path} is empty")
    if text.startswith(TOKEN_PREFIXES):
        if len(text.split()) != 1:
            raise TokenError(f"plaintext token file {path} must contain a single token line")
        return text
    if _HEX_RE.fullmatch(text):
        try:
            return decrypt_token_hex(text)
        except DPAPIError as exc:
            raise DPAPIError(f"cannot decrypt token file {path}: {exc} (saved by another Windows user or PC?)") from None
    raise TokenError(f"token file {path} is neither DPAPI hex nor a plaintext ntn_/secret_ token")


# --- Token manager -------------------------------------------------------------


@dataclass(frozen=True)
class TokenSource:
    source: str
    path: Optional[str]
    mtime_ns: Optional[int]


def token_candidates(data_dir: Path, env: Mapping[str, str]) -> list[tuple[str, Optional[Path]]]:
    """Priority-ordered sources; ``None`` path means the ``NOTION_TOKEN`` value itself."""
    candidates: list[tuple[str, Optional[Path]]] = []
    explicit = _env_value(env, "NOTION_TOKEN_FILE")
    if explicit:
        candidates.append((SOURCE_NOTION_TOKEN_FILE, Path(explicit)))
    candidates.append((SOURCE_PLUGIN_STORE, Path(data_dir) / TOKEN_FILE_NAME))
    if _env_value(env, "NOTION_TOKEN"):
        candidates.append((SOURCE_NOTION_TOKEN, None))
    return candidates


def _mtime_ns(path: Path) -> Optional[int]:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


class TokenManager:
    """Lazily loads the active token and reloads it when any candidate file changes."""

    def __init__(self, data_dir: Optional[os.PathLike | str] = None, env: Optional[Mapping[str, str]] = None):
        self._env = os.environ if env is None else env
        self.data_dir = Path(data_dir) if data_dir is not None else resolve_plugin_data_dir(self._env)
        self._token: Optional[str] = None
        self._info: Optional[TokenSource] = None
        self._fingerprint: Optional[tuple] = None
        self._lock = threading.Lock()

    @property
    def store_path(self) -> Path:
        return self.data_dir / TOKEN_FILE_NAME

    @property
    def info(self) -> Optional[TokenSource]:
        """Source of the last successfully loaded token (no I/O)."""
        return self._info

    @property
    def source(self) -> str:
        return self._info.source if self._info else "none"

    def candidates(self) -> list[tuple[str, Optional[Path]]]:
        return token_candidates(self.data_dir, self._env)

    def _fingerprint_now(self, candidates) -> tuple:
        return tuple((src, str(p), _mtime_ns(p)) if p is not None else (src, None, None) for src, p in candidates)

    def get_token(self) -> str:
        with self._lock:
            candidates = self.candidates()
            fingerprint = self._fingerprint_now(candidates)
            if self._token is not None and fingerprint == self._fingerprint:
                return self._token
            self._token, self._info, self._fingerprint = None, None, None
            for src, path in candidates:
                if path is None:
                    value = _env_value(self._env, "NOTION_TOKEN")
                    if value:
                        self._token, self._info = value, TokenSource(src, None, None)
                        break
                    continue
                mtime = _mtime_ns(path)
                if mtime is None:
                    continue
                self._token = read_token_file(path)
                self._info = TokenSource(src, str(path), mtime)
                break
            if self._token is None:
                raise TokenError("no Notion token found in NOTION_TOKEN_FILE, plugin store, or NOTION_TOKEN")
            self._fingerprint = fingerprint
            return self._token
    def load(self) -> TokenSource:
        self.get_token()
        assert self._info is not None
        return self._info

    def invalidate(self) -> None:
        with self._lock:
            self._token, self._info, self._fingerprint = None, None, None

    def __repr__(self) -> str:
        info = self._info
        return f"TokenManager(source={info.source if info else None!r}, path={info.path if info else None!r})"


class StaticTokenProvider:
    """Token provider for a single in-memory token (e.g. verifying input in ``auth.py set``)."""

    def __init__(self, token: str, source: str = "input"):
        self._token = token
        self.source = source

    def get_token(self) -> str:
        return self._token

    def invalidate(self) -> None:
        pass

    def __repr__(self) -> str:
        return f"StaticTokenProvider(source={self.source!r})"


# --- Diagnostics -------------------------------------------------------------------


def format_auth_error(source: Optional[str] = None, plugin_root: Optional[os.PathLike | str] = None) -> str:
    root = Path(plugin_root) if plugin_root is not None else resolve_plugin_root()
    script = (root / "scripts" / "auth.py").as_posix()
    return (
        f"AUTH_ERROR: Notion API token missing or invalid (source={source or 'none'}). "
        f"Run 'python {script} set' in terminal."
    )


def format_not_found_error(page_id: str, bot_name: Optional[str] = None) -> str:
    if bot_name is not None:
        return (
            f'NOT_FOUND_OR_UNSHARED: Page {page_id} not accessible by bot "{bot_name}". '
            "Share the page with the integration, switch to a Notion PAT via auth.py set, "
            "or read via mcp__notion__notion-fetch."
        )
    return (
        f"NOT_FOUND_OR_UNSHARED: Page {page_id} not found or not accessible with the current token. "
        "Check the page ID or read via mcp__notion__notion-fetch."
    )


def summarize_identity(me: Mapping) -> dict:
    """Non-secret summary of a ``GET /v1/users/me`` response."""
    kind = me.get("type") or "unknown"
    workspace = None
    bot = me.get("bot")
    if isinstance(bot, Mapping):
        workspace = bot.get("workspace_name")
    return {"type": kind, "name": me.get("name"), "workspace": workspace}


_TOKEN_RE = re.compile(r"\b(?:ntn|secret)_[A-Za-z0-9_\-]{6,}")
_BEARER_RE = re.compile(r"(?i)(bearer\s+)[^\s\"',;]+")
_SIGNED_QUERY_RE = re.compile(
    r"(?i)\b(X-Amz-[A-Za-z\-]+|x-notion-signing-id|Signature|Key-Pair-Id|Policy)=([^&\s\"'<>#]*)"
)


def redact_secrets(text: str, secrets: Iterable[Optional[str]] = ()) -> str:
    """Strip tokens, bearer values and pre-signed URL credentials from text."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[REDACTED]")
    text = _TOKEN_RE.sub("[REDACTED_TOKEN]", text)
    text = _BEARER_RE.sub(r"\1[REDACTED]", text)
    return _SIGNED_QUERY_RE.sub(r"\1=[REDACTED]", text)
