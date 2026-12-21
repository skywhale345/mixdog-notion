import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from server.auth import TOKEN_FILE_NAME, TokenManager  # noqa: E402
from server.client import (  # noqa: E402
    NOTION_VERSION,
    NotionAPIError,
    NotionAuthError,
    NotionClient,
    NotionNetworkError,
    NotionNotFoundError,
    PatchUncertainError,
    RateLimitedError,
    parse_http_date,
    verify_token,
)
from server.store import StateStore  # noqa: E402

PAGE = "a1b2c3d4e5f640008000000000000001"
TOKEN_A = "ntn_client_test_token_AAAA"
TOKEN_B = "ntn_client_test_token_BBBB"
FIXED_DATE = "Sat, 19 Dec 2026 16:48:10 GMT"


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass  # client-side timeouts abort connections on purpose


class ScriptedServer:
    """Local HTTP server replaying queued responses and recording requests."""

    def __init__(self):
        self.requests = []
        self.responses = []
        self._lock = threading.Lock()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _handle(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                request = {"method": self.command, "path": self.path, "headers": dict(self.headers),
                           "body": json.loads(body) if body else None}
                with owner._lock:
                    owner.requests.append(request)
                    spec = owner.responses.pop(0) if owner.responses else {"status": 500}
                if spec.get("action"):
                    spec["action"](request)
                if spec.get("delay"):
                    time.sleep(spec["delay"])
                payload = json.dumps(spec.get("body", {"object": "ok"})).encode("utf-8")
                try:
                    self.send_response_only(spec.get("status", 200))
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Date", spec.get("date", FIXED_DATE))
                    for key, value in spec.get("headers", {}).items():
                        self.send_header(key, value)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                except OSError:
                    pass

            do_GET = do_PATCH = do_POST = _handle

        self.httpd = _Server(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def queue(self, *specs):
        with self._lock:
            self.responses.extend(specs)

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class FakeClock:
    def __init__(self, start: float):
        self.now = start
        self.sleeps = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _no_proxy_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


class ClientTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.token_file = self.data_dir / TOKEN_FILE_NAME
        self.token_file.write_text(TOKEN_A, encoding="utf-8")
        self.server = ScriptedServer()
        self.store = StateStore(self.data_dir)
        self.clock = FakeClock(1_800_000_000.0)
        self.tokens = TokenManager(self.data_dir, {})
        self.client = self._client()

    def tearDown(self):
        self.server.close()
        self.store.close()
        self._tmp.cleanup()

    def _client(self, store=None, timeout_sec=5.0, base_url=None):
        return NotionClient(self.tokens, store or self.store, base_url=base_url or self.server.url,
                            timeout_sec=timeout_sec, opener=_no_proxy_opener(),
                            clock=self.clock.time, sleep=self.clock.sleep)

    def assertNoSecrets(self, text):
        self.assertNotIn(TOKEN_A, text)
        self.assertNotIn(TOKEN_B, text)

    def test_headers_query_and_date(self):
        self.server.queue({"body": {"object": "page_markdown", "markdown": "# hi"}})
        resp = self.client.get_page_markdown(f"https://www.notion.so/Doc-{PAGE}")
        self.assertEqual(resp.data["markdown"], "# hi")
        self.assertEqual(resp.date, datetime(2026, 12, 19, 16, 48, 10, tzinfo=timezone.utc))
        req = self.server.requests[0]
        self.assertEqual(req["path"], f"/v1/pages/{PAGE}/markdown?markdown_version=v2")
        self.assertEqual(req["headers"]["Notion-Version"], NOTION_VERSION)
        self.assertEqual(req["headers"]["Authorization"], f"Bearer {TOKEN_A}")
        self.assertEqual(parse_http_date("Sat, 19 Dec 2026 17:48:10 +0100"),
                         datetime(2026, 12, 19, 16, 48, 10, tzinfo=timezone.utc))
        self.assertIsNone(parse_http_date("garbage"))

    def test_429_short_retry_after_waits_and_updates_shared_cooldown(self):
        start = self.clock.now
        self.server.queue({"status": 429, "headers": {"Retry-After": "3"}, "body": {"code": "rate_limited"}},
                          {"body": {"object": "user"}})
        resp = self.client.get_me()
        self.assertEqual(resp.data["object"], "user")
        self.assertEqual(len(self.server.requests), 2)
        self.assertEqual(self.clock.sleeps, [3.0])
        self.assertEqual(self.store.get_blocked_until(), start + 3.0)

    def test_429_long_retry_after_fails_fast_and_other_process_obeys(self):
        start = self.clock.now
        self.server.queue({"status": 429, "headers": {"Retry-After": "60"}})
        with self.assertRaises(RateLimitedError) as ctx:
            self.client.get_me()
        self.assertAlmostEqual(ctx.exception.retry_after, 60.0)
        self.assertIn("RATE_LIMITED", str(ctx.exception))
        self.assertEqual(len(self.server.requests), 1)
        self.assertEqual(self.store.get_blocked_until(), start + 60.0)
        other_store = StateStore(self.data_dir)
        try:
            with self.assertRaises(RateLimitedError):
                self._client(store=other_store).get_page(PAGE)
        finally:
            other_store.close()
        self.assertEqual(len(self.server.requests), 1)

    def test_existing_short_cooldown_waits_then_sends(self):
        self.store.bump_blocked_until(self.clock.now + 10.0)
        self.server.queue({"body": {"object": "user"}})
        self.client.get_me()
        self.assertEqual(self.clock.sleeps, [10.0])
        self.assertEqual(len(self.server.requests), 1)

    def test_429_without_retry_after_uses_exponential_default(self):
        self.server.queue({"status": 429}, {"status": 429}, {"status": 429})
        with self.assertRaises(RateLimitedError) as ctx:
            self.client.get_me()
        self.assertEqual(self.clock.sleeps, [2.0, 4.0])
        self.assertAlmostEqual(ctx.exception.retry_after, 8.0)
        self.assertEqual(len(self.server.requests), 3)

    def test_401_reloads_changed_token_and_retries_once(self):
        def rotate(_request):
            self.token_file.write_text(TOKEN_B, encoding="utf-8")
            st = self.token_file.stat()
            os.utime(self.token_file, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))

        self.server.queue({"status": 401, "action": rotate, "body": {"code": "unauthorized"}},
                          {"body": {"object": "user"}})
        self.client.get_me()
        auth_headers = [r["headers"]["Authorization"] for r in self.server.requests]
        self.assertEqual(auth_headers, [f"Bearer {TOKEN_A}", f"Bearer {TOKEN_B}"])

    def test_401_with_unchanged_token_raises_actionable_error(self):
        self.server.queue({"status": 401, "body": {"code": "unauthorized", "message": f"bad {TOKEN_A}"}})
        with self.assertRaises(NotionAuthError) as ctx:
            self.client.get_me()
        message = str(ctx.exception)
        self.assertTrue(message.startswith("AUTH_ERROR: Notion API token missing or invalid (source=plugin-store)."))
        self.assertIn("scripts/auth.py set", message)
        self.assertNoSecrets(message)
        self.assertEqual(len(self.server.requests), 1)

    def test_missing_token_raises_auth_error_without_request(self):
        self.token_file.unlink()
        with self.assertRaises(NotionAuthError) as ctx:
            self.client.get_me()
        self.assertIn("source=none", str(ctx.exception))
        self.assertEqual(self.server.requests, [])

    def test_get_5xx_retried_up_to_twice(self):
        self.server.queue({"status": 503}, {"status": 502}, {"body": {"object": "page"}})
        self.assertEqual(self.client.get_page(PAGE).data["object"], "page")
        self.assertEqual(len(self.server.requests), 3)
        self.server.requests.clear()
        self.server.queue({"status": 500}, {"status": 500}, {"status": 500}, {"body": {}})
        with self.assertRaises(NotionAPIError) as ctx:
            self.client.get_page(PAGE)
        self.assertEqual(ctx.exception.status, 500)
        self.assertEqual(len(self.server.requests), 3)

    def test_patch_5xx_is_not_retried(self):
        self.server.queue({"status": 503}, {"body": {}})
        with self.assertRaises(NotionAPIError):
            self.client.patch_page_markdown(PAGE, {"type": "update_content", "update_content": {}})
        self.assertEqual(len(self.server.requests), 1)

    def test_patch_timeout_raises_uncertain_and_sends_once(self):
        payload = {"type": "update_content",
                   "update_content": {"content_updates": [{"old_str": "a", "new_str": "b"}]}}
        self.server.queue({"delay": 1.5, "body": {"markdown": "b"}}, {"body": {"markdown": "b"}})
        client = self._client(timeout_sec=0.4)
        with self.assertRaises(PatchUncertainError) as ctx:
            client.patch_page_markdown(PAGE, payload)
        self.assertIn("PATCH_UNCERTAIN", str(ctx.exception))
        time.sleep(1.5)
        self.assertEqual([r["method"] for r in self.server.requests], ["PATCH"])
        self.assertEqual(self.server.requests[0]["body"], payload)
        self.assertNotIn("allow_async", self.server.requests[0]["body"])

    def test_get_timeout_is_retried(self):
        self.server.queue({"delay": 1.5}, {"body": {"object": "page"}})
        client = self._client(timeout_sec=0.4)
        self.assertEqual(client.get_page(PAGE).data["object"], "page")
        self.assertEqual(len(self.server.requests), 2)

    def test_patch_rejects_allow_async(self):
        with self.assertRaises(ValueError):
            self.client.patch_page_markdown(PAGE, {"type": "replace_content", "allow_async": True})
        self.assertEqual(self.server.requests, [])

    def test_patch_pre_send_failure_is_retried(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            closed_port = sock.getsockname()[1]
        client = self._client(base_url=f"http://127.0.0.1:{closed_port}")
        with self.assertRaises(NotionNetworkError) as ctx:
            client.patch_page_markdown(PAGE, {"type": "update_content", "update_content": {}})
        self.assertEqual(len(self.clock.sleeps), 2)
        self.assertNoSecrets(str(ctx.exception))

    def test_error_messages_redact_token_and_signed_query(self):
        leaked = ("bad image https://prod-files-secure.s3.us-west-2.amazonaws.com/s/f/a.png"
                  "?X-Amz-Credential=AKIASECRET123&X-Amz-Signature=sigvalue123&x-notion-signing-id=sid99"
                  f"#notion_record=block.b.s token {TOKEN_A}")
        self.server.queue({"status": 400, "body": {"object": "error", "code": "validation_error",
                                                   "message": leaked, "request_id": "req-1"}})
        with self.assertRaises(NotionAPIError) as ctx:
            self.client.patch_page_markdown(PAGE, {"type": "update_content", "update_content": {}})
        message = str(ctx.exception)
        self.assertEqual((ctx.exception.status, ctx.exception.code, ctx.exception.request_id),
                         (400, "validation_error", "req-1"))
        self.assertIn("validation_error", message)
        for secret in ("AKIASECRET123", "sigvalue123", "sid99"):
            self.assertNotIn(secret, message)
        self.assertNoSecrets(message)
        self.assertNotIn("\n", message)

    def test_404_raises_not_found(self):
        self.server.queue({"status": 404, "body": {"code": "object_not_found", "message": "Could not find page"}})
        with self.assertRaises(NotionNotFoundError) as ctx:
            self.client.get_page_markdown(PAGE)
        self.assertEqual(ctx.exception.code, "object_not_found")

    def test_create_page_and_properties_bodies(self):
        self.server.queue({"body": {"object": "page", "id": PAGE}}, {"body": {"object": "page"}})
        self.client.create_page(PAGE, "새 페이지", markdown="# body")
        self.client.patch_page_properties(PAGE, {"title": {"title": [{"text": {"content": "t"}}]}})
        create, props = self.server.requests
        self.assertEqual((create["method"], create["path"]), ("POST", "/v1/pages"))
        self.assertEqual(create["body"]["parent"], {"page_id": PAGE})
        self.assertEqual(create["body"]["properties"]["title"]["title"][0]["text"]["content"], "새 페이지")
        self.assertEqual(create["body"]["markdown"], "# body")
        self.assertEqual((props["method"], props["path"]), ("PATCH", f"/v1/pages/{PAGE}"))
        self.assertIn("title", props["body"]["properties"])

    def test_verify_token_helper(self):
        self.server.queue({"body": {"object": "user", "type": "bot", "name": "B"}})
        me = verify_token(TOKEN_B, base_url=self.server.url, opener=_no_proxy_opener())
        self.assertEqual(me["name"], "B")
        self.assertEqual(self.server.requests[0]["headers"]["Authorization"], f"Bearer {TOKEN_B}")
        self.assertNoSecrets(repr(self.client))

    def test_get_block_children_query_pagination_and_errors(self):
        dashed = "a1b2c3d4-e5f6-4000-8000-000000000001"
        self.server.queue(
            {"body": {"object": "list", "results": [{"id": "b1"}], "has_more": True, "next_cursor": "cur-2"}},
            {"body": {"object": "list", "results": [{"id": "b2"}], "has_more": False, "next_cursor": None}},
        )
        r1 = self.client.get_block_children(dashed)
        r2 = self.client.get_block_children(PAGE, start_cursor="cur-2", page_size=50)
        self.assertEqual(r1.data["next_cursor"], "cur-2")
        self.assertEqual(r2.data["results"], [{"id": "b2"}])
        self.assertEqual(self.server.requests[0]["method"], "GET")
        self.assertEqual(self.server.requests[0]["path"], f"/v1/blocks/{PAGE}/children?page_size=100")
        self.assertEqual(self.server.requests[1]["path"],
                         f"/v1/blocks/{PAGE}/children?page_size=50&start_cursor=cur-2")

        self.server.queue({"status": 404, "body": {"code": "object_not_found", "message": "Missing block"}})
        with self.assertRaises(NotionNotFoundError) as ctx:
            self.client.get_block_children(PAGE)
        self.assertEqual(ctx.exception.code, "object_not_found")

        start = self.clock.now
        self.server.queue({"status": 429, "headers": {"Retry-After": "2"}, "body": {"code": "rate_limited"}},
                          {"body": {"object": "list", "results": [], "has_more": False}})
        r3 = self.client.get_block_children(PAGE)
        self.assertEqual(r3.data["results"], [])
        self.assertEqual(self.clock.sleeps, [2.0])
        self.assertEqual(self.store.get_blocked_until(), start + 2.0)


if __name__ == "__main__":
    unittest.main()
