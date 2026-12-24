"""Notion REST ``2026-12-01`` HTTP client (stdlib ``urllib``).

Rate limiting is shared across processes through ``StateStore`` ``meta.blocked_until``.
Writes (PATCH/POST) are never resent once they may have reached the server.
"""

from __future__ import annotations

import filecmp
import http.client
import io
import json
import os
import socket
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, BinaryIO, Callable, Mapping, Optional

from .auth import StaticTokenProvider, TokenError, format_auth_error, redact_secrets
from .store import normalize_page_id

NOTION_VERSION = "2026-12-01"
DEFAULT_BASE_URL = "https://api.notion.com"
USER_AGENT = "mixdog-notion/0.2.0"
MAX_COOLDOWN_WAIT_SEC = 15.0
DEFAULT_RETRY_AFTER_SEC = 2.0
MAX_RETRIES = 2
DOWNLOAD_CHUNK_BYTES = 64 * 1024
UPLOAD_BASE_TIMEOUT_SEC = 30.0
UPLOAD_MIN_BYTES_PER_SEC = 256 * 1024


class NotionAPIError(Exception):
    def __init__(self, message: str, *, status: Optional[int] = None, code: Optional[str] = None,
                 method: Optional[str] = None, path: Optional[str] = None, request_id: Optional[str] = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.method = method
        self.path = path
        self.request_id = request_id


class NotionAuthError(NotionAPIError):
    """401 after one reload attempt, or no usable token."""


class NotionNotFoundError(NotionAPIError):
    """404: page missing or not shared with the integration."""


class RateLimitedError(NotionAPIError):
    def __init__(self, message: str, *, retry_after: float, **kwargs):
        super().__init__(message, **kwargs)
        self.retry_after = retry_after


class NotionNetworkError(NotionAPIError):
    """Transport failure after the allowed retries (request known not applied or idempotent)."""


class WriteUncertainError(NotionAPIError):
    """A write may have reached Notion before the connection failed; re-read before retrying."""


class PatchUncertainError(WriteUncertainError):
    pass


@dataclass
class NotionResponse:
    status: int
    data: Any
    headers: dict = field(default_factory=dict)
    date: Optional[datetime] = None


def parse_http_date(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def parse_retry_after(value: Optional[str], now: float) -> Optional[float]:
    if not value:
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    when = parse_http_date(value)
    return None if when is None else max(0.0, when.timestamp() - now)


class _TransportError(Exception):
    def __init__(self, detail: str, sent: bool):
        super().__init__(detail)
        self.sent = sent


# Failures that prove the request never left this machine.
_PRE_SEND_REASONS = (ConnectionRefusedError, socket.gaierror)


def encode_multipart_file(filename: str, content: bytes, content_type: str) -> tuple[bytes, str]:
    """One-part ``file`` form body; returns (body, Content-Type header value)."""
    boundary = f"mixdog-{uuid.uuid4().hex}"
    safe_name = filename.replace('"', "%22").replace("\r", "%0D").replace("\n", "%0A")
    head = (f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n")
    body = head.encode("utf-8") + content + f"\r\n--{boundary}--\r\n".encode("ascii")
    return body, f"multipart/form-data; boundary={boundary}"


class NotionClient:
    def __init__(self, token_manager, store=None, base_url: str = DEFAULT_BASE_URL, timeout_sec: float = 30.0, *,
                 opener: Optional[urllib.request.OpenerDirector] = None,
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep,
                 max_cooldown_wait_sec: float = MAX_COOLDOWN_WAIT_SEC, retry_backoff_sec: float = 0.5):
        self.token_manager = token_manager
        self.store = store
        self.base_url = base_url.rstrip("/")
        self.timeout_sec = timeout_sec
        self._opener = opener or urllib.request.build_opener()
        self._clock = clock
        self._sleep = sleep
        self.max_cooldown_wait_sec = max_cooldown_wait_sec
        self.retry_backoff_sec = retry_backoff_sec
        self._local_blocked_until = 0.0

    def __repr__(self) -> str:
        return f"NotionClient(base_url={self.base_url!r}, source={getattr(self.token_manager, 'source', None)!r})"

    # --- public API -----------------------------------------------------------

    def get_me(self) -> NotionResponse:
        return self._request("GET", "/v1/users/me")

    def get_page(self, page_id: str) -> NotionResponse:
        return self._request("GET", f"/v1/pages/{normalize_page_id(page_id)}")

    def get_page_markdown(self, page_id: str) -> NotionResponse:
        return self._request("GET", f"/v1/pages/{normalize_page_id(page_id)}/markdown",
                             query={"markdown_version": "v2"})

    def get_block_children(self, block_id: str, *, start_cursor: Optional[str] = None,
                           page_size: int = 100) -> NotionResponse:
        query = {"page_size": str(page_size)}
        if start_cursor:
            query["start_cursor"] = start_cursor
        return self._request("GET", f"/v1/blocks/{normalize_page_id(block_id)}/children", query=query)

    def patch_page_markdown(self, page_id: str, payload: Mapping[str, Any]) -> NotionResponse:
        if "allow_async" in payload:
            raise ValueError("allow_async is not allowed: markdown PATCH must stay synchronous")
        return self._request("PATCH", f"/v1/pages/{normalize_page_id(page_id)}/markdown", body=dict(payload))

    def patch_page_properties(self, page_id: str, properties: Mapping[str, Any]) -> NotionResponse:
        return self._request("PATCH", f"/v1/pages/{normalize_page_id(page_id)}", body={"properties": dict(properties)})

    def create_page(self, parent_page_id: str, title: str, markdown: Optional[str] = None) -> NotionResponse:
        body: dict[str, Any] = {
            "parent": {"page_id": normalize_page_id(parent_page_id)},
            "properties": {"title": {"title": [{"type": "text", "text": {"content": title}}]}},
        }
        if markdown is not None:
            body["markdown"] = markdown
        return self._request("POST", "/v1/pages", body=body)

    def get_block(self, block_id: str) -> NotionResponse:
        return self._request("GET", f"/v1/blocks/{normalize_page_id(block_id)}")

    def update_block(self, block_id: str, payload: Mapping[str, Any], *,
                     max_cooldown_wait_sec: Optional[float] = None) -> NotionResponse:
        return self._request("PATCH", f"/v1/blocks/{normalize_page_id(block_id)}", body=dict(payload),
                             max_cooldown_wait_sec=max_cooldown_wait_sec)

    def append_block_children(self, block_id: str, children: list[dict], *,
                              position: Optional[Mapping[str, Any]] = None) -> NotionResponse:
        body: dict[str, Any] = {"children": children}
        if position is not None:
            body["position"] = dict(position)
        return self._request("PATCH", f"/v1/blocks/{normalize_page_id(block_id)}/children", body=body)

    def create_file_upload(self, *, filename: Optional[str] = None, content_type: Optional[str] = None,
                           mode: str = "single_part",
                           max_cooldown_wait_sec: Optional[float] = None) -> NotionResponse:
        body = {"mode": mode}
        if filename is not None:
            body["filename"] = filename
        if content_type is not None:
            body["content_type"] = content_type
        return self._request("POST", "/v1/file_uploads", body=body, max_cooldown_wait_sec=max_cooldown_wait_sec)

    def send_file_upload(self, file_upload_id: str, filename: str, content: bytes, content_type: str, *,
                         max_cooldown_wait_sec: Optional[float] = None) -> NotionResponse:
        data, form_type = encode_multipart_file(filename, content, content_type)
        path = f"/v1/file_uploads/{urllib.parse.quote(file_upload_id, safe='')}/send"
        upload_timeout = max(self.timeout_sec, UPLOAD_BASE_TIMEOUT_SEC + len(content) / UPLOAD_MIN_BYTES_PER_SEC)
        return self._request("POST", path, data=data, content_type=form_type, timeout_sec=upload_timeout,
                             max_cooldown_wait_sec=max_cooldown_wait_sec)

    # --- signed-URL downloads (no Notion credentials) ---------------------------

    def download_file(self, url: str, dest_path: Path, *, max_bytes: int = 100 * 1024 * 1024,
                      overwrite: bool = False) -> int:
        """Stream a pre-signed URL into ``dest_path`` atomically; returns the byte count.

        Without ``overwrite`` an existing file with other content is kept and raises ``FileExistsError``.
        """
        dest_path = Path(dest_path)
        try:
            dest_path.parent.mkdir(parents=True, exist_ok=True)
        except FileExistsError:
            raise NotADirectoryError(f"{dest_path.parent} is not a directory") from None
        fd, tmp = tempfile.mkstemp(dir=dest_path.parent, prefix=".mixdog-", suffix=".part")
        try:
            with os.fdopen(fd, "wb") as sink:
                size = self._download(url, sink, max_bytes)
            if overwrite:
                os.replace(tmp, dest_path)
            elif not dest_path.exists():
                # Unlike os.replace, Windows rename also refuses a file that appeared after the check.
                os.rename(tmp, dest_path)
            elif dest_path.is_file() and filecmp.cmp(tmp, dest_path, shallow=False):
                os.unlink(tmp)
            else:
                raise FileExistsError(f"{dest_path} already exists with different content")
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return size

    def download_bytes(self, url: str, *, max_bytes: int = 20 * 1024 * 1024) -> bytes:
        sink = io.BytesIO()
        self._download(url, sink, max_bytes)
        return sink.getvalue()

    def _download(self, url: str, sink: BinaryIO, max_bytes: int) -> int:
        retries_left = MAX_RETRIES
        while True:
            try:
                return self._download_once(url, sink, max_bytes)
            except NotionAPIError as exc:
                transient = isinstance(exc, NotionNetworkError) or (exc.status or 0) >= 500
                if not transient or retries_left == 0:
                    raise
            self._sleep(self.retry_backoff_sec * 2 ** (MAX_RETRIES - retries_left))
            retries_left -= 1
            sink.seek(0)
            sink.truncate()

    def _download_once(self, url: str, sink: BinaryIO, max_bytes: int) -> int:
        parts = urllib.parse.urlsplit(url)
        # Errors name only host and path: the query string carries the signature.
        label = f"GET {parts.scheme}://{parts.hostname}{parts.path}"
        if parts.scheme.lower() not in ("https", "http"):
            raise NotionAPIError(f"DOWNLOAD_FAILED: {label}: unsupported URL scheme", method="GET")
        too_large = f"DOWNLOAD_TOO_LARGE: {label} exceeds {max_bytes} bytes"
        # File names in the path may be unescaped (spaces, non-ASCII).
        request = urllib.request.Request(urllib.parse.quote(url, safe="%/:=&?~#+!$,;'@()*[]"),
                                         headers={"User-Agent": USER_AGENT})
        try:
            resp = self._opener.open(request, timeout=self.timeout_sec)
        except urllib.error.HTTPError as exc:
            exc.close()
            raise NotionAPIError(f"DOWNLOAD_FAILED: {label} -> HTTP {exc.code}", status=exc.code,
                                 method="GET") from None
        except (OSError, http.client.HTTPException) as exc:
            reason = getattr(exc, "reason", None) or exc
            raise NotionNetworkError(f"DOWNLOAD_FAILED: {label} ({type(reason).__name__})", method="GET") from None
        with resp:
            declared = resp.headers.get("Content-Length")
            expected = int(declared) if declared and declared.isdigit() else None
            if expected is not None and expected > max_bytes:
                raise NotionAPIError(too_large, method="GET")
            total = 0
            while True:
                try:
                    chunk = resp.read(DOWNLOAD_CHUNK_BYTES)
                except (OSError, http.client.HTTPException) as exc:
                    raise NotionNetworkError(f"DOWNLOAD_FAILED: {label} ({type(exc).__name__})",
                                             method="GET") from None
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise NotionAPIError(too_large, method="GET")
                sink.write(chunk)
        # http.client reports a dropped connection as plain EOF for sized reads.
        if expected is not None and total != expected:
            raise NotionNetworkError(f"DOWNLOAD_FAILED: {label} (got {total} of {expected} bytes)", method="GET")
        return total

    # --- cooldown ---------------------------------------------------------------

    def _get_blocked_until(self) -> float:
        if self.store is not None:
            return self.store.get_blocked_until()
        return self._local_blocked_until

    def _bump_blocked_until(self, until: float) -> float:
        if self.store is not None:
            return self.store.bump_blocked_until(until)
        self._local_blocked_until = max(self._local_blocked_until, until)
        return self._local_blocked_until

    def _await_cooldown(self, method: str, path: str, max_cooldown_wait_sec: Optional[float] = None) -> None:
        max_wait = self.max_cooldown_wait_sec if max_cooldown_wait_sec is None else max_cooldown_wait_sec
        while True:
            remaining = self._get_blocked_until() - self._clock()
            if remaining <= 0:
                return
            if remaining > max_wait:
                raise RateLimitedError(
                    f"RATE_LIMITED(retry_after={remaining:.1f}s): Notion API cooldown active; retry later.",
                    retry_after=remaining, status=429, code="rate_limited", method=method, path=path)
            self._sleep(remaining)

    # --- transport ----------------------------------------------------------------

    def _send(self, method: str, url: str, headers: dict, data: Optional[bytes],
              timeout_sec: Optional[float] = None) -> tuple[int, dict, bytes]:
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with self._opener.open(req, timeout=self.timeout_sec if timeout_sec is None else timeout_sec) as resp:
                return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read()
            except (OSError, http.client.HTTPException):
                raw = b""
            return exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}, raw
        except urllib.error.URLError as exc:
            reason = exc.reason
            raise _TransportError(type(reason).__name__ if isinstance(reason, BaseException) else str(reason),
                                  sent=not isinstance(reason, _PRE_SEND_REASONS)) from None
        except (OSError, http.client.HTTPException) as exc:
            raise _TransportError(type(exc).__name__, sent=True) from None

    def _token(self, method: str, path: str) -> str:
        try:
            return self.token_manager.get_token()
        except TokenError as exc:
            raise NotionAuthError(f"{format_auth_error(getattr(self.token_manager, 'source', None))} Detail: {exc}",
                                  status=401, code="unauthorized", method=method, path=path) from None

    def _request(self, method: str, path: str, *, query: Optional[Mapping[str, str]] = None,
                 body: Optional[Any] = None, data: Optional[bytes] = None,
                 content_type: str = "application/json; charset=utf-8", timeout_sec: Optional[float] = None,
                 max_cooldown_wait_sec: Optional[float] = None) -> NotionResponse:
        url = self.base_url + path + ("?" + urllib.parse.urlencode(query) if query else "")
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        retries_left = MAX_RETRIES
        rate_limit_hits = 0
        auth_retried = False
        while True:
            self._await_cooldown(method, path, max_cooldown_wait_sec)
            token = self._token(method, path)
            headers = {
                "Authorization": f"Bearer {token}",
                "Notion-Version": NOTION_VERSION,
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            }
            if data is not None:
                headers["Content-Type"] = content_type
            try:
                status, resp_headers, raw = self._send(method, url, headers, data, timeout_sec)
            except _TransportError as exc:
                if (method == "GET" or not exc.sent) and retries_left > 0:
                    self._sleep(self.retry_backoff_sec * 2 ** (MAX_RETRIES - retries_left))
                    retries_left -= 1
                    continue
                if exc.sent and method != "GET":
                    cls, label = ((PatchUncertainError, "PATCH_UNCERTAIN") if method == "PATCH"
                                  else (WriteUncertainError, "WRITE_UNCERTAIN"))
                    raise cls(f"{label}: {method} {path} may or may not have been "
                              f"applied ({exc}); re-read the page before retrying.", method=method, path=path) from None
                raise NotionNetworkError(f"NETWORK_ERROR: {method} {path} failed ({exc})",
                                         method=method, path=path) from None

            if status == 429:
                now = self._clock()
                wait = parse_retry_after(resp_headers.get("retry-after"), now)
                if wait is None:
                    wait = DEFAULT_RETRY_AFTER_SEC * 2 ** rate_limit_hits
                rate_limit_hits += 1
                until = self._bump_blocked_until(now + wait)
                if retries_left > 0:
                    retries_left -= 1
                    continue
                remaining = max(0.0, until - now)
                raise RateLimitedError(f"RATE_LIMITED(retry_after={remaining:.1f}s): Notion API returned 429.",
                                       retry_after=remaining, status=429, code="rate_limited",
                                       method=method, path=path)

            if status == 401:
                source = getattr(self.token_manager, "source", None)
                if not auth_retried:
                    auth_retried = True
                    self.token_manager.invalidate()
                    try:
                        if self.token_manager.get_token() != token:
                            continue
                    except TokenError:
                        pass
                raise NotionAuthError(format_auth_error(source), status=401, code="unauthorized",
                                      method=method, path=path)

            if status >= 500 and method == "GET" and retries_left > 0:
                self._sleep(self.retry_backoff_sec * 2 ** (MAX_RETRIES - retries_left))
                retries_left -= 1
                continue

            return self._build_response(method, path, status, resp_headers, raw, token)

    def _build_response(self, method: str, path: str, status: int, headers: dict, raw: bytes,
                        token: str) -> NotionResponse:
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = None
        if status >= 400:
            info = payload if isinstance(payload, dict) else {}
            code = info.get("code")
            detail = info.get("message") or (raw[:300].decode("utf-8", "replace") if payload is None else "")
            message = redact_secrets(f"NOTION_API_ERROR: {method} {path} -> HTTP {status} {code or ''}: {detail}",
                                     secrets=[token])
            cls = NotionNotFoundError if status == 404 else NotionAPIError
            raise cls(" ".join(message.split()), status=status, code=code, method=method, path=path,
                      request_id=info.get("request_id"))
        if payload is None:
            raise NotionAPIError(f"NOTION_API_ERROR: {method} {path} returned invalid JSON (HTTP {status})",
                                 status=status, method=method, path=path)
        return NotionResponse(status=status, data=payload, headers=headers, date=parse_http_date(headers.get("date")))


def verify_token(token: str, *, base_url: str = DEFAULT_BASE_URL, timeout_sec: float = 30.0,
                 opener: Optional[urllib.request.OpenerDirector] = None) -> dict:
    """``GET /v1/users/me`` with an explicit token (no shared store)."""
    client = NotionClient(StaticTokenProvider(token), None, base_url=base_url, timeout_sec=timeout_sec, opener=opener)
    return client.get_me().data
