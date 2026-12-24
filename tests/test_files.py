import json
import re
import sys
import tempfile
import threading
import unittest
import uuid
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import quote, unquote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from server.auth import StaticTokenProvider  # noqa: E402
from server.client import (  # noqa: E402
    NotionAPIError,
    NotionAuthError,
    NotionClient,
    NotionNetworkError,
    NotionNotFoundError,
    PatchUncertainError,
    RateLimitedError,
    WriteUncertainError,
    encode_multipart_file,
)
from server.handles import canonicalize_markdown  # noqa: E402
from server.lint import MEDIA_MALFORMED, MEDIA_SPLIT, lint_markdown  # noqa: E402
from server.locks import LockTimeoutError, PageLock  # noqa: E402
from server.mcp_server import MCPServer  # noqa: E402
from server.tools import _content_type, _infer_block_type, _local_name  # noqa: E402
from test_client import FakeClock, _no_proxy_opener  # noqa: E402
from test_tools_mcp import PID, PID2, SPACE, FakeNotion, ToolsTestCase  # noqa: E402

TOKEN = "ntn_files_test_token_AAAA"
BLOCK = "a1b2c3d4e5f640008000000000000001"
B1 = "b1000000000040008000000000000001"
B2 = "b2000000000040008000000000000002"
B3 = "b3000000000040008000000000000003"
CAPTION = [{"type": "text", "text": {"content": "Keep me"}, "plain_text": "Keep me"}]


def dashed(block_id):
    return str(uuid.UUID(block_id))


# --------------------------------------------------------------------------- HTTP client


class RawServer:
    """Replays (status, headers, body) responses and records raw requests."""

    def __init__(self):
        self.requests = []
        self.responses = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _handle(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                owner.requests.append({"method": self.command, "path": self.path, "headers": dict(self.headers),
                                       "body": body})
                status, headers, payload = owner.responses.pop(0)
                if status is None:
                    self.connection.close()
                    return
                self.send_response_only(status)
                for key, value in {"Content-Length": str(len(payload)), **headers}.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_PATCH = do_POST = _handle

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request, client_address):
                pass

        self.httpd = Server(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class FileClientTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name) / "out"
        self.server = RawServer()
        self.addCleanup(self.server.close)
        self.clock = FakeClock(1_800_000_000.0)
        self.client = NotionClient(StaticTokenProvider(TOKEN), None, base_url=self.server.url, timeout_sec=5.0,
                                   opener=_no_proxy_opener(), clock=self.clock.time, sleep=self.clock.sleep)
        self.signed = f"{self.server.url}/s/f/a.html?X-Amz-Credential=AKIASECRET&X-Amz-Signature=sigsecret#notion_record=x"

    def queue(self, *responses):
        self.server.responses.extend((s, h, b if isinstance(b, bytes) else b.encode()) for s, h, b in responses)

    def assertRedacted(self, exc):
        for secret in ("AKIASECRET", "sigsecret", TOKEN):
            self.assertNotIn(secret, str(exc))

    def test_multipart_encoding(self):
        content = b"\x00\r\n--x\r\n<html>\xff"
        body, header = encode_multipart_file('a"b\r\n지도.html', content, "text/html")
        msg = BytesParser(policy=HTTP).parsebytes(b"Content-Type: " + header.encode() + b"\r\n\r\n" + body)
        parts = list(msg.iter_parts())
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0].get_content_type(), "text/html")
        self.assertIn('name="file"; filename="a%22b%0D%0A지도.html"\r\n'.encode(), body)
        boundary = header.split("boundary=")[1].encode()
        self.assertTrue(body.startswith(b"--" + boundary + b"\r\n"))
        self.assertTrue(body.endswith(content + b"\r\n--" + boundary + b"--\r\n"))

    def test_upload_and_block_requests(self):
        self.queue(*[(200, {}, '{"id": "up-1", "status": "uploaded"}')] * 5)
        self.client.create_file_upload(filename="a.html", content_type="text/html")
        self.client.send_file_upload("up-1", "a.html", b"<p>", "text/html")
        self.client.get_block(dashed(BLOCK))
        self.client.update_block(BLOCK, {"in_trash": True})
        self.client.append_block_children(BLOCK, [{"type": "embed"}], position={"type": "start"})
        create, send, get, update, append = self.server.requests
        self.assertEqual((create["method"], create["path"]), ("POST", "/v1/file_uploads"))
        self.assertEqual(create["body"], b'{"mode": "single_part", "filename": "a.html", "content_type": "text/html"}')
        self.assertEqual((send["method"], send["path"]), ("POST", "/v1/file_uploads/up-1/send"))
        self.assertTrue(send["headers"]["Content-Type"].startswith("multipart/form-data; boundary="))
        self.assertEqual(send["headers"]["Authorization"], f"Bearer {TOKEN}")
        self.assertIn(b"\r\n\r\n<p>\r\n--", send["body"])
        self.assertEqual((get["method"], get["path"]), ("GET", f"/v1/blocks/{BLOCK}"))
        self.assertEqual((update["method"], update["path"], update["body"]),
                         ("PATCH", f"/v1/blocks/{BLOCK}", b'{"in_trash": true}'))
        self.assertEqual((append["method"], append["path"]), ("PATCH", f"/v1/blocks/{BLOCK}/children"))
        self.assertEqual(append["body"], b'{"children": [{"type": "embed"}], "position": {"type": "start"}}')

    def test_send_upload_errors(self):
        send = lambda: self.client.send_file_upload("up-1", "a.html", b"x", "text/html")  # noqa: E731
        self.queue((429, {"Retry-After": "2"}, "{}"), (200, {}, '{"status": "uploaded"}'))
        self.assertEqual(send().data["status"], "uploaded")
        self.assertEqual(self.clock.sleeps, [2.0])
        self.assertEqual(self.server.requests[0]["body"], self.server.requests[1]["body"])
        self.queue((429, {"Retry-After": "60"}, "{}"))
        with self.assertRaises(RateLimitedError):
            send()
        self.clock.now += 61
        self.queue((401, {}, "{}"))
        with self.assertRaises(NotionAuthError):
            send()
        self.queue((400, {}, f'{{"code": "validation_error", "message": "bad {TOKEN}"}}'))
        with self.assertRaises(NotionAPIError) as ctx:
            send()
        self.assertRedacted(ctx.exception)
        before = len(self.server.requests)
        self.queue((None, {}, ""))
        with self.assertRaises(WriteUncertainError):
            send()
        self.assertEqual(len(self.server.requests), before + 1)

    def test_download_sends_no_credentials_and_is_atomic(self):
        payload = bytes(range(256)) * 1024
        self.queue((200, {}, payload))
        dest = self.dir / "a.html"
        self.assertEqual(self.client.download_file(self.signed, dest), len(payload))
        self.assertEqual(dest.read_bytes(), payload)
        self.assertEqual([p.name for p in self.dir.iterdir()], ["a.html"])
        headers = {k.lower() for k in self.server.requests[0]["headers"]}
        self.assertFalse(headers & {"authorization", "notion-version"})
        self.assertNotIn("#", self.server.requests[0]["path"])

    def test_download_errors_redacted_retried_and_cleaned_up(self):
        dest = self.dir / "a.html"
        self.dir.mkdir()
        dest.write_text("previous", encoding="utf-8")
        self.queue((403, {}, "<Error>sigsecret</Error>"))
        with self.assertRaises(NotionAPIError) as ctx:
            self.client.download_file(self.signed, dest)
        self.assertEqual(ctx.exception.status, 403)
        self.assertRedacted(ctx.exception)
        self.assertEqual(len(self.server.requests), 1)
        self.queue(*[(500, {}, "")] * 3)
        with self.assertRaises(NotionAPIError) as ctx:
            self.client.download_file(self.signed, dest)
        self.assertRedacted(ctx.exception)
        self.assertEqual(len(self.server.requests), 4)
        self.queue(*[(None, {}, "")] * 3)
        with self.assertRaises(NotionNetworkError) as ctx:
            self.client.download_bytes(self.signed)
        self.assertRedacted(ctx.exception)
        self.queue((200, {}, b"12345"))
        with self.assertRaises(NotionAPIError) as ctx:
            self.client.download_file(self.signed, dest, max_bytes=4)
        self.assertIn("DOWNLOAD_TOO_LARGE", str(ctx.exception))
        with self.assertRaises(NotionAPIError):
            self.client.download_bytes("file:///C:/Windows/win.ini")
        self.assertEqual(dest.read_text(encoding="utf-8"), "previous")
        self.assertEqual([p.name for p in self.dir.iterdir()], ["a.html"])

    def test_download_retries_truncated_body_and_quotes_path(self):
        self.queue((200, {"Content-Length": "10"}, b"trunc"), (503, {}, ""), (200, {}, b"0123456789"))
        self.assertEqual(self.client.download_bytes(f"{self.server.url}/지도 a%20b.html?X=1"), b"0123456789")
        self.assertEqual(len(self.server.requests), 3)
        self.assertEqual(self.server.requests[0]["path"], quote("/지도 a") + "%20b.html?X=1")

    def test_download_never_overwrites_other_content(self):
        big = b"x" * 300_000
        dest = self.dir / "a.html"
        self.queue(*[(200, {}, big)] * 2, (200, {}, big[:-1] + b"y"), (200, {}, b"short"), (200, {}, b"forced"))
        self.assertEqual(self.client.download_file(self.signed, dest), len(big))
        stamp = dest.stat().st_mtime_ns
        self.assertEqual(self.client.download_file(self.signed, dest), len(big))
        self.assertEqual(dest.stat().st_mtime_ns, stamp)
        for _ in range(2):
            with self.assertRaisesRegex(FileExistsError, "already exists with different content"):
                self.client.download_file(self.signed, dest)
            self.assertEqual(dest.read_bytes(), big)
        self.assertEqual(self.client.download_file(self.signed, dest, overwrite=True), 6)
        self.assertEqual(dest.read_bytes(), b"forced")
        self.assertEqual([p.name for p in self.dir.iterdir()], ["a.html"])

    def test_download_keeps_a_file_created_after_the_exists_check(self):
        self.dir.mkdir()
        dest = self.dir / "a.html"
        dest.write_bytes(b"late arrival")
        self.queue((200, {}, b"remote"))
        with mock.patch.object(Path, "exists", return_value=False), self.assertRaises(FileExistsError):
            self.client.download_file(self.signed, dest)
        self.assertEqual(dest.read_bytes(), b"late arrival")
        self.assertEqual([p.name for p in self.dir.iterdir()], ["a.html"])

    def test_upload_timeout_scales_with_size(self):
        ok = (200, {}, b"{}")
        with mock.patch.object(self.client, "_send", return_value=ok) as send:
            self.client.send_file_upload("up-1", "a.bin", b"x" * (20 * 1024 * 1024), "application/octet-stream")
            self.client.get_block(BLOCK)
        self.assertEqual([c.args[4] for c in send.call_args_list], [110.0, None])
        for limit, size, expected in ((5.0, 256 * 1024, 31.0), (600.0, 1, 600.0)):
            self.client.timeout_sec = limit
            with mock.patch.object(self.client._opener, "open", side_effect=TimeoutError) as opened, \
                    self.assertRaises(WriteUncertainError):
                self.client.send_file_upload("up-1", "a.bin", b"x" * size, "application/octet-stream")
            self.assertEqual(opened.call_args.kwargs["timeout"], expected)

    def test_cooldown_limit_per_call(self):
        self.queue((429, {"Retry-After": "30"}, "{}"), *[(200, {}, '{"id": "up-1"}')] * 3)
        with self.assertRaises(RateLimitedError):
            self.client.update_block(BLOCK, {"in_trash": True})
        with self.assertRaises(RateLimitedError):
            self.client.create_file_upload(filename="a.html")
        self.assertEqual(self.clock.sleeps, [])
        self.client.update_block(BLOCK, {"in_trash": True}, max_cooldown_wait_sec=65.0)
        self.assertEqual(self.clock.sleeps, [30.0])
        self.client._bump_blocked_until(self.clock.now + 40)
        self.client.create_file_upload(filename="a.html", max_cooldown_wait_sec=65.0)
        self.client._bump_blocked_until(self.clock.now + 50)
        self.client.send_file_upload("up-1", "a.html", b"x", "text/html", max_cooldown_wait_sec=65.0)
        self.assertEqual(self.clock.sleeps, [30.0, 40.0, 50.0])


# --------------------------------------------------------------------------- tool orchestration


class FakeFiles(FakeNotion):
    """FakeNotion whose pages are lists of blocks and whose uploads, block writes and downloads are stateful."""

    def __init__(self):
        super().__init__()
        self.blocks = {}
        self.order = {}
        self.storage = {}
        self.uploads = {}
        self.new_ids = 0
        self.fail = {}
        self.hooks = {}

    def _next_id(self, prefix):
        self.new_ids += 1
        return f"{prefix}{self.new_ids:0{32 - len(prefix)}x}"

    def add_file_page(self, pid=PID, blocks=()):
        self.add_page(pid, "")
        self.order[pid] = []
        for block_id, btype, name, content in blocks:
            self.add_block(pid, block_id, btype, name, content)

    def add_block(self, pid, block_id, btype, name, content, *, caption=(), external=None, shown=True, at=None):
        path = None
        if external is None:
            path = f"/{SPACE}/{dashed(self._next_id('f'))}/{quote(name)}"
            self.storage[path] = content
        self.blocks[block_id] = {"type": btype, "path": path, "external": external, "caption": list(caption),
                                 "name": name, "in_trash": False, "shown": shown,
                                 "parent": {"type": "page_id", "page_id": dashed(pid)}}
        order = self.order[pid]
        order.insert(len(order) if at is None else at, block_id)

    def _signed(self, path):
        self.counter += 1
        return (f"https://prod-files-secure.s3.us-west-2.amazonaws.com{path}"
                f"?X-Amz-Credential=ASIA{self.counter}&X-Amz-Signature=sig{self.counter}")

    def swap_remotely(self, block_id, content):
        """Another writer replaces the file of a block."""
        path = f"/{SPACE}/{dashed(self._next_id('f'))}/theirs.bin"
        self.storage[path] = content
        self.blocks[block_id].update(path=path, external=None)

    def content(self, block_id):
        block = self.blocks[block_id]
        return block["external"] or self.storage[block["path"]]

    def _render(self, page):
        pid = next(k for k, v in self.pages.items() if v is page)
        if pid not in self.order:
            return super()._render(page)
        out = ["# Files"]
        for block_id in self.order[pid]:
            b = self.blocks[block_id]
            if b["in_trash"] or not b["shown"]:
                continue
            url = b["external"] or f"{self._signed(b['path'])}#notion_record=block.{dashed(block_id)}.{SPACE}"
            cap = "".join(c["plain_text"] for c in b["caption"])
            out.append(f'<{b["type"]} source="{url}">\n{cap}\n</{b["type"]}>' if cap
                       else f'<{b["type"]} source="{url}" />')
        return "\n\n".join(out) + page["raw"]

    def _maybe_fail(self, name):
        hook = self.hooks.pop(name, None)
        if hook:
            hook()
        script = self.fail.get(name)
        if not script:
            return None
        return script.pop(0)

    def get_block(self, block_id):
        block_id = block_id.replace("-", "")
        self.calls.append(("get_block", block_id))
        exc = self._maybe_fail("get_block")
        if exc:
            raise exc
        if block_id not in self.blocks:
            raise NotionNotFoundError("NOTION_API_ERROR: 404", status=404)
        b = self.blocks[block_id]
        if b["type"] == "embed":
            body = {"url": b["external"] or self._signed(b["path"])}
        elif b["type"] in ("paragraph", "toggle"):
            body = {}
        elif b["external"]:
            body = {"type": "external", "external": {"url": b["external"]}}
        else:
            body = {"type": "file", "file": {"url": self._signed(b["path"]), "expiry_time": "x"}}
        body["caption"] = list(b["caption"])
        if b["type"] == "file":
            body["name"] = b["name"]
        return self._resp({"object": "block", "id": dashed(block_id), "type": b["type"], "in_trash": b["in_trash"],
                           "parent": b["parent"], b["type"]: body})

    def _apply_body(self, block, body):
        if "file_upload" in body:
            upload = self.uploads[body["file_upload"]["id"]]
            assert upload["status"] == "uploaded"
            path = f"/{SPACE}/{dashed(self._next_id('f'))}/{quote(upload['filename'])}"
            self.storage[path] = upload["content"]
            block.update(path=path, external=None, name=body.get("name", upload["filename"]))
        else:
            block.update(path=None, external=body.get("url") or body["external"]["url"])
        if "caption" in body:
            block["caption"] = body["caption"]

    def update_block(self, block_id, payload, *, max_cooldown_wait_sec=None):
        block_id = block_id.replace("-", "")
        self.calls.append(("update_block", block_id, payload))
        exc = self._maybe_fail("update_block")
        if exc and not getattr(exc, "applied", False):
            raise exc
        block = self.blocks[block_id]
        if "in_trash" in payload:
            block["in_trash"] = payload["in_trash"]
        else:
            body = payload[block["type"]]
            # Notion 2026-12-01 PATCH /v1/blocks/{id} rejects an inner "type" key on file/embed/media updates.
            assert "type" not in body, f"body.{block['type']}.type should be not present"
            self._apply_body(block, body)
        if exc:
            raise exc
        return self._resp({"id": dashed(block_id)})

    def append_block_children(self, block_id, children, *, position=None):
        self.calls.append(("append_block_children", block_id, children, position))
        exc = self._maybe_fail("append_block_children")
        if exc and not getattr(exc, "applied", False):
            raise exc
        order = self.order[block_id]
        kind = position["type"]
        at = {"start": 0, "end": len(order)}.get(kind)
        if at is None:
            at = order.index(position["after_block"]["id"].replace("-", "")) + 1
        results = []
        for n, child in enumerate(children):
            new_id = self._next_id("c")
            self.add_block(block_id, new_id, child["type"], "x", b"", at=at + n)
            self._apply_body(self.blocks[new_id], child[child["type"]])
            results.append({"object": "block", "id": dashed(new_id), "type": child["type"]})
        if kind != "end":
            for sib in order[at + len(children):]:
                if not self.blocks[sib]["in_trash"]:
                    results.append({"object": "block", "id": dashed(sib), "type": self.blocks[sib]["type"]})
        if exc:
            raise exc
        return self._resp({"object": "list", "results": results})

    def create_file_upload(self, *, filename=None, content_type=None, mode="single_part",
                           max_cooldown_wait_sec=None):
        self.calls.append(("create_file_upload", filename, content_type, mode))
        upload_id = dashed(self._next_id("e"))
        self.uploads[upload_id] = {"filename": filename, "content_type": content_type, "status": "pending"}
        return self._resp({"id": upload_id, "status": "pending"})

    def send_file_upload(self, upload_id, filename, content, content_type, *, max_cooldown_wait_sec=None):
        self.calls.append(("send_file_upload", filename))
        failure = self._maybe_fail("send_file_upload")
        if isinstance(failure, Exception):
            raise failure
        upload = self.uploads[upload_id]
        assert (upload["filename"], upload["content_type"]) == (filename, content_type)
        upload.update(content=content, status=failure or "uploaded")
        return self._resp({"id": upload_id, "status": upload["status"]})

    def download_bytes(self, url, *, max_bytes=20 * 1024 * 1024):
        self.calls.append(("download_bytes", url))
        exc = self._maybe_fail("download_bytes")
        if exc:
            raise exc
        return self.storage[urlsplit(url).path]

    def _download(self, url, sink, max_bytes):
        return sink.write(self.storage[urlsplit(url).path])

    def download_file(self, url, dest_path, **kwargs):
        self.calls.append(("download_file", url))
        exc = self._maybe_fail("download_file")
        if exc:
            raise exc
        return NotionClient.download_file(self, url, dest_path, **kwargs)


class WireClient(NotionClient):
    """The real client (cooldown, retries, error mapping) with a FakeFiles page behind its transport."""

    def __init__(self, fake, clock):
        super().__init__(StaticTokenProvider(TOKEN), None, clock=clock.time, sleep=clock.sleep)
        self.fake = fake
        self.throttle = {}

    def download_bytes(self, url, *, max_bytes=20 * 1024 * 1024):
        return self.fake.download_bytes(url, max_bytes=max_bytes)

    def _send(self, method, url, headers, data, timeout_sec=None):
        path = urlsplit(url).path
        waits = self.throttle.get((method, path))
        if waits:
            wait = waits.pop(0)
            if wait is not None:
                return 429, {"retry-after": str(wait)}, b"{}"
        return 200, {}, json.dumps(self._route(method, path.split("/")[2:], headers, data).data).encode()

    def _route(self, method, parts, headers, data):
        if parts[-1] == "send":
            form = BytesParser(policy=HTTP).parsebytes(
                b"Content-Type: " + headers["Content-Type"].encode() + b"\r\n\r\n" + data)
            part, = form.iter_parts()
            return self.fake.send_file_upload(parts[1], part.get_filename(), part.get_payload(decode=True),
                                              part.get_content_type())
        body = json.loads(data) if data else {}
        if parts == ["file_uploads"]:
            return self.fake.create_file_upload(**body)
        if parts[-1] == "markdown":
            return self.fake.get_page_markdown(parts[1])
        if parts[-1] == "children":
            return self.fake.append_block_children(parts[1], body["children"], position=body["position"])
        assert parts[0] == "blocks", parts
        return self.fake.get_block(parts[1]) if method == "GET" else self.fake.update_block(parts[1], body)


def api_error(status=400):
    return NotionAPIError("NOTION_API_ERROR: PATCH -> HTTP boom", status=status)


def uncertain(applied):
    exc = PatchUncertainError("PATCH_UNCERTAIN: maybe", method="PATCH")
    exc.applied = applied
    return exc


class FileToolCase(ToolsTestCase):
    def setUp(self):
        super().setUp()
        self.fake = FakeFiles()
        self.tools.client = self.fake
        self.fake.add_file_page(PID, [(B1, "embed", "map.html", b"old one"), (B2, "file", "data.json", b"old two"),
                                      (B3, "image", "pic.png", b"old three")])
        self.local = Path(self._tmp.name) / "local"
        self.local.mkdir()

    def make(self, name, content=b"new"):
        path = self.local / name
        path.write_bytes(content)
        return str(path)

    def snapshot(self, pid=PID):
        snap = self.tools._fetch_remote(pid)
        return snap["rev"], {info["block_id"].replace("-", ""): h for h, info in snap["handles"].items()}

    def rows(self, text):
        return [line.split("\t") for line in text.split("\n---\n", 1)[1].split("\n")]

    def writes(self):
        return [c for c in self.fake.calls if c[0] in ("update_block", "append_block_children", "create_file_upload")]

    def assertPageLocked(self):
        with self.assertRaises(LockTimeoutError), PageLock(self.store.locks_dir, PID, timeout_sec=0):
            pass

    def edit_during_upload(self):
        self.fake.hooks["send_file_upload"] = lambda: self.fake.add_block(PID, "d" * 32, "embed", "other.html", b"x")

    def use_real_client(self):
        self.clock = FakeClock(1_800_000_000.0)
        self.tools.client = WireClient(self.fake, self.clock)
        return self.tools.client


class MediaTypeTests(FileToolCase):
    def test_registry_never_decides_the_content_type(self):
        with mock.patch("mimetypes.guess_type", return_value=("application/haansoftdocx", None)):
            for name in ("a.docx", "a.xlsx", "a.pptx", "a.7z", "a.rar", "a.tar.gz", "a.mkv", "a.unknown", "a"):
                self.assertEqual(_content_type(name), "application/octet-stream", name)
        self.assertEqual([_infer_block_type(n) for n in ("a.docx", "a.tar.gz", "a.MKV", "a")],
                         ["file", "file", "video", "file"])

    def test_known_types(self):
        for ext, mime, block_type in (
                ("flac", "audio/x-flac", "audio"), ("opus", "audio/ogg", "audio"), ("weba", "audio/webm", "audio"),
                ("midi", "audio/midi", "audio"), ("wma", "audio/x-ms-wma", "audio"), ("m4b", "audio/mp4", "audio"),
                ("avif", "image/avif", "image"), ("ico", "image/vnd.microsoft.icon", "image"),
                ("apng", "image/apng", "image"), ("m4v", "video/mp4", "video"), ("wmv", "video/x-ms-wmv", "video"),
                ("webm", "video/webm", "video"), ("HTM", "text/html", "embed"), ("pdf", "application/pdf", "pdf"),
                ("yml", "text/yaml", "file"), ("markdown", "text/markdown", "file")):
            self.assertEqual((_content_type(f"a.{ext}"), _infer_block_type(f"a.{ext}")), (mime, block_type), ext)

    def test_dots_in_display_names(self):
        rev, _ = self.snapshot()
        for filename, name, expected in (("map.html", "Map v1.2", ("embed", "text/html")),
                                         ("map2.html", "Map", ("embed", "text/html")),
                                         ("raw.bin", "pic.PNG", ("image", "image/png")),
                                         ("noext", "pic.png", ("image", "image/png")),
                                         ("noext2", "v1.2", ("file", "application/octet-stream"))):
            text = self.ok("notion_file", page=PID, action="insert", rev=rev, preview=True,
                           files=[{"path": self.make(filename), "name": name}])
            row, = self.rows(text)
            self.assertEqual((row[0], row[4]), expected, name)


class DownloadTests(FileToolCase):
    def test_download_all_always_fetches_fresh_urls(self):
        rev, handles = self.snapshot()
        gets = self.fake.count("get_page_markdown")
        text = self.ok("notion_file", page=PID, action="download")
        self.assertEqual(self.fake.count("get_page_markdown"), gets + 1)
        self.assertTrue(text.startswith(f"DOWNLOADED page: {PID} | title: Test Page | rev: {rev} | count: 3\n---\n"))
        rows = self.rows(text)
        self.assertEqual([r[:3] for r in rows], [[handles[B1], B1, "7"], [handles[B2], B2, "7"], [handles[B3], B3, "9"]])
        root = (self.store.downloads_dir / PID / rev).resolve()
        self.assertEqual([Path(r[3]) for r in rows], [root / "map.html", root / "data.json", root / "pic.png"])
        self.assertEqual(Path(rows[0][3]).read_bytes(), b"old one")
        self.assertNotIn("old one", text)
        self.assertNotIn("X-Amz", text)

    def test_targets_and_dest(self):
        _, handles = self.snapshot()
        dest = self.local / "sub" / "dir"
        key = re.search(r"file:([0-9a-f]{8})", handles[B2]).group(1).upper()
        for target, block_id in ((handles[B1], B1), (key, B2), (B3, B3), (dashed(B3).upper(), B3), ("map.html", B1),
                                 ("PIC.PNG", B3)):
            rows = self.rows(self.ok("notion_file", page=PID, action="download", targets=[target], dest=str(dest)))
            self.assertEqual([r[1] for r in rows], [block_id], target)
            self.assertEqual(Path(rows[0][3]).parent, dest.resolve())
        rows = self.rows(self.ok("notion_file", page=PID, action="download", targets=["pic.png", B1, handles[B3]]))
        self.assertEqual([r[1] for r in rows], [B3, B1])
        text = self.err("notion_file", page=PID, action="download", targets=["nope.html"])
        self.assertTrue(text.startswith("TARGET_NOT_FOUND"))
        self.assertIn(handles[B1], text)

    def test_duplicate_filenames(self):
        self.fake.add_block(PID, "d" * 32, "embed", "MAP.html", b"dup")
        text = self.err("notion_file", page=PID, action="download", targets=["Map.html"])
        self.assertTrue(text.startswith("AMBIGUOUS_TARGET"))
        rows = self.rows(self.ok("notion_file", page=PID, action="download"))
        names = [Path(r[3]).name for r in rows]
        self.assertEqual(len(set(names)), 4)
        self.assertRegex(names[0], r"^map_[0-9a-f]{8}\.html$")
        self.assertRegex(names[3], r"^MAP_[0-9a-f]{8}\.html$")
        self.assertEqual(Path(rows[3][3]).read_bytes(), b"dup")

    def test_block_id_fallback(self):
        hidden, link, para = "d" * 32, "ab" * 16, "cd" * 16
        self.fake.add_block(PID, hidden, "image", "숨김 a.png", b"hidden", shown=False)
        self.fake.add_block(PID, link, "embed", "x", b"", external="https://example.com/watch?v=1", shown=False)
        self.fake.add_block(PID, para, "paragraph", "x", b"", external="x", shown=False)
        rows = self.rows(self.ok("notion_file", page=PID, action="download", targets=[hidden]))
        self.assertEqual(rows[0][1:3], [hidden, "6"])
        self.assertEqual(Path(rows[0][3]).name, "숨김 a.png")
        self.fake.blocks[hidden]["shown"] = True
        _, handles = self.snapshot()
        self.assertEqual(rows[0][0], handles[hidden])
        for target, code in ((link, "NOT_DOWNLOADABLE"), (para, "UNSUPPORTED_BLOCK_TYPE"),
                             ("ef" * 16, "TARGET_NOT_FOUND")):
            self.assertTrue(self.err("notion_file", page=PID, action="download", targets=[target]).startswith(code))

    def test_empty_page_and_args(self):
        self.fake.add_file_page(PID2)
        text = self.ok("notion_file", page=PID2, action="download")
        self.assertTrue(text.endswith("| count: 0\n---\n(no attachments)"))
        for bad in ({"rev": "x"}, {"files": [{"path": "x"}]}, {"preview": True}, {"targets": []}, {"targets": [""]},
                    {"targets": "x"}, {"dest": " "}):
            self.assertTrue(self.err("notion_file", page=PID, action="download", **bad).startswith("INVALID_ARGS"), bad)
        self.assertTrue(self.err("notion_file", page=PID, action="delete").startswith("INVALID_ARGS"))

    def test_download_failure_reports_progress(self):
        self.fake.fail["download_file"] = [None, NotionAPIError("DOWNLOAD_FAILED: GET x -> HTTP 403", status=403)]
        text = self.err("notion_file", page=PID, action="download")
        self.assertTrue(text.startswith("DOWNLOAD_FAILED"))
        self.assertIn("1 of 3 files were saved", text)
        saved = self.store.downloads_dir.resolve() / PID / self.snapshot()[0] / "map.html"
        self.assertIn(str(saved), text)
        self.assertEqual(saved.read_bytes(), b"old one")
        self.assertNotIn(str(saved.with_name("data.json")), text)
        blocker = self.make("not_a_dir")
        self.assertTrue(self.err("notion_file", page=PID, action="download", dest=blocker)
                        .startswith("FILE_WRITE_ERROR"))

    def test_repeated_download_and_existing_local_files(self):
        dest = self.local / "out"
        args = {"page": PID, "action": "download", "dest": str(dest)}
        self.assertEqual(self.ok("notion_file", **args), self.ok("notion_file", **args))
        edited = dest / "data.json"
        edited.write_bytes(b"my edits")
        text = self.err("notion_file", **args)
        self.assertTrue(text.startswith(f"FILE_EXISTS: {edited.resolve()} already exists with different content; pass"),
                        text)
        self.assertIn(f"[1 of 3 files were saved:\n{(dest / 'map.html').resolve()}]", text)
        self.assertEqual(edited.read_bytes(), b"my edits")

    def test_truncated_page_note(self):
        real = self.fake.get_page_markdown

        def truncated(pid):
            resp = real(pid)
            resp.data["truncated"] = True
            return resp

        with mock.patch.object(self.fake, "get_page_markdown", side_effect=truncated):
            text = self.ok("notion_file", page=PID, action="download")
            self.assertIn("\nnote: page markdown was truncated; pass explicit block IDs in targets", text)
            self.assertEqual(len(self.rows(text)), 3)
            self.assertNotIn("note:", self.ok("notion_file", page=PID, action="download", targets=[B1]))

    def test_long_lists_are_marked_as_truncated(self):
        for n in range(400):
            self.fake.add_block(PID, f"{n:032x}", "embed", f"{n:03d}-{'n' * 90}.html", b"x")
        marker = "\n[truncated: attachment list exceeded the 45,000-char output ceiling]"
        with mock.patch.object(self.fake, "download_file", return_value=1):
            text = self.ok("notion_file", page=PID, action="download")
        self.assertIn("| count: 403\n", text)
        self.assertTrue(text.endswith(marker), text[-200:])
        with mock.patch.object(self.fake, "download_file", side_effect=[1] * 402 + [api_error(500)]):
            text = self.err("notion_file", page=PID, action="download")
        self.assertIn("402 of 403 files were saved", text)
        self.assertTrue(text.endswith(marker + "]"), text[-200:])

    def test_local_names_are_safe(self):
        for raw, safe in (("../../evil.html", ".._.._evil.html"), ("..", "file"), ("nul.txt", "_nul.txt"),
                          ('a<b>:"c".md', "a_b_c_.md"), ("end. ", "end"), ("x" * 300 + ".html", "x" * 115 + ".html")):
            self.assertEqual(_local_name(raw), safe)


class ReplaceTests(FileToolCase):
    def replace(self, rev, files, ok=True, **kwargs):
        return (self.ok if ok else self.err)("notion_file", page=PID, action="replace", rev=rev, files=files, **kwargs)

    def test_single_replace_preserves_caption(self):
        self.fake.blocks[B1]["caption"] = CAPTION
        rev, handles = self.snapshot()
        text = self.replace(rev, [{"target": handles[B1], "path": self.make("v2.html", b"<b>")}])
        new_rev, new_handles = self.snapshot()
        receipt = re.search(r"receipt: (\w+)", text).group(1)
        self.assertEqual(text, f"REPLACED page: {PID} | rev: {rev} -> {new_rev} | count: 1 | receipt: {receipt}\n---\n"
                               f"{B1}\tembed\t{handles[B1]} -> {new_handles[B1]}\tv2.html\t3")
        self.assertEqual(self.fake.count("download_bytes"), 0)
        upload_id = next(iter(self.fake.uploads))
        self.assertEqual([c for c in self.fake.calls if c[0] == "update_block"], [
            ("update_block", B1, {"embed": {"file_upload": {"id": upload_id}}})])
        self.assertEqual(self.fake.blocks[B1]["caption"], CAPTION)
        self.assertEqual(self.fake.uploads[upload_id]["content_type"], "text/html")
        self.assertEqual(self.store.get_receipt(receipt)["after_rev"], new_rev)
        self.assertEqual(self.store.get_page(PID)["rest_access"], "write")

    def test_two_block_batch(self):
        rev, handles = self.snapshot()
        text = self.replace(rev, [{"target": B2, "path": self.make("n.json", b"{}"), "name": "renamed.json"},
                                  {"target": "pic.png", "path": self.make("n.webp", b"img")}])
        self.assertEqual([r[0:2] + r[3:] for r in self.rows(text)],
                         [[B2, "file", "renamed.json", "2"], [B3, "image", "n.webp", "3"]])
        updates = [c[2] for c in self.fake.calls if c[0] == "update_block"]
        ids = list(self.fake.uploads)
        self.assertEqual(updates, [
            {"file": {"file_upload": {"id": ids[0]}, "name": "renamed.json"}},
            {"image": {"file_upload": {"id": ids[1]}}}])
        order = [c[0] for c in self.fake.calls]
        self.assertLess(order.index("download_bytes"), order.index("update_block"))
        self.assertEqual(self.fake.count("download_bytes"), 1)
        self.assertLess(len(order) - 1 - order[::-1].index("send_file_upload"), order.index("update_block"))
        self.assertEqual((self.fake.content(B2), self.fake.content(B3)), (b"{}", b"img"))

    def test_stale_rev_aborts_before_upload(self):
        rev, _ = self.snapshot()
        self.fake.add_block(PID, "d" * 32, "embed", "other.html", b"x")
        for preview in (False, True):
            text = self.replace(rev, [{"target": B1, "path": self.make("a.html")}], ok=False, preview=preview)
            self.assertTrue(text.startswith("STALE_REV:"))
            self.assertIn("other.html", text)
        new_rev, _ = self.snapshot()
        self.assertIn(new_rev, text)
        self.assertEqual(self.writes(), [])

    def test_upload_failure_changes_nothing(self):
        rev, _ = self.snapshot()
        files = [{"target": B1, "path": self.make("a.html")}, {"target": B2, "path": self.make("b.json")}]
        for failure in ("failed", api_error(500), WriteUncertainError("WRITE_UNCERTAIN: x")):
            self.fake.fail["send_file_upload"] = [None, failure]
            text = self.replace(rev, files, ok=False)
            self.assertTrue(text.startswith("UPLOAD_FAILED: b.json"), text)
        self.assertEqual(self.fake.count("update_block"), 0)
        self.assertEqual(self.snapshot()[0], rev)

    def test_backup_failure_changes_nothing(self):
        rev, _ = self.snapshot()
        self.fake.fail["download_bytes"] = [NotionAPIError("DOWNLOAD_TOO_LARGE: x")]
        text = self.replace(rev, [{"target": B1, "path": self.make("a.html")},
                                  {"target": B2, "path": self.make("b.json")}], ok=False)
        self.assertTrue(text.startswith("BACKUP_FAILED"))
        self.assertEqual(self.writes(), [])

    def test_second_block_failure_rolls_back(self):
        self.fake.blocks[B2].update(name="Shown label.json", caption=CAPTION)
        rev, _ = self.snapshot()
        self.fake.fail["update_block"] = [None, api_error()]
        text = self.replace(rev, [{"target": B2, "path": self.make("b.json")},
                                  {"target": B1, "path": self.make("a.html")},
                                  {"target": B3, "path": self.make("c.png")}], ok=False)
        self.assertTrue(text.startswith("PARTIAL_REPLACE_ROLLED_BACK:"), text)
        states = {r[0]: r[2] for r in self.rows(text)}
        self.assertIn("rolled back", states[B2])
        self.assertIn("failed, unchanged", states[B1])
        self.assertIn("not attempted", states[B3])
        self.assertEqual([self.fake.content(b) for b in (B1, B2, B3)], [b"old one", b"old two", b"old three"])
        self.assertEqual((self.fake.blocks[B2]["name"], self.fake.blocks[B2]["caption"]), ("Shown label.json", CAPTION))
        self.assertIn(f"rev: {self.snapshot()[0]}", text)

    def test_failed_rollback_is_reported(self):
        rev, _ = self.snapshot()
        self.fake.fail["update_block"] = [None, api_error(), api_error()]
        text = self.replace(rev, [{"target": B1, "path": self.make("a.html")},
                                  {"target": B2, "path": self.make("b.json")}], ok=False)
        self.assertTrue(text.startswith("PARTIAL_REPLACE_FAILED:"), text)
        self.assertIn(f"{B1}\ta.html\tROLLBACK FAILED", text)
        self.assertEqual(self.fake.content(B1), b"new")
        self.assertIn(f"rev: {self.snapshot()[0]}", text)

    def test_external_block_rolls_back_to_its_url(self):
        ext, ext_img = "d" * 32, "ab" * 16
        self.fake.add_block(PID, ext, "embed", "x", b"", external="https://example.com/watch?v=1")
        self.fake.add_block(PID, ext_img, "image", "x", b"", external="https://example.com/a.png")
        rev, _ = self.snapshot()
        self.fake.fail["update_block"] = [None, None, api_error()]
        text = self.replace(rev, [{"target": ext, "path": self.make("a.html")},
                                  {"target": ext_img, "path": self.make("a.png")},
                                  {"target": B1, "path": self.make("b.html")}], ok=False)
        self.assertTrue(text.startswith("PARTIAL_REPLACE_ROLLED_BACK:"), text)
        self.assertEqual(self.fake.count("download_bytes"), 0)
        self.assertEqual(self.snapshot()[0], rev)

    def test_uncertain_write_is_checked_by_reading_the_block(self):
        rev, _ = self.snapshot()
        files = [{"target": B1, "path": self.make("a.html")}, {"target": B2, "path": self.make("b.json")}]
        self.fake.fail["update_block"] = [None, uncertain(applied=False)]
        text = self.replace(rev, files, ok=False)
        self.assertTrue(text.startswith("PARTIAL_REPLACE_FAILED:"), text)
        self.assertIn(f"{B1}\ta.html\trolled back", text)
        self.assertIn(f"{B2}\tb.json\tUNKNOWN", text)
        self.fake.fail["update_block"] = [uncertain(applied=False)]
        text = self.replace(self.snapshot()[0], files[:1], ok=False)
        self.assertTrue(text.startswith("PATCH_UNCERTAIN:"), text)
        self.assertIn("UNKNOWN", text)
        self.assertNotIn("was not replaced", text)
        rev, _ = self.snapshot()
        self.fake.fail["update_block"] = [None, uncertain(applied=True)]
        self.assertTrue(self.replace(rev, files).startswith("REPLACED"))
        self.assertEqual(self.fake.count("append_block_children"), 0)
        rev, _ = self.snapshot()
        self.fake.fail.update(update_block=[uncertain(applied=True)], get_block=[None, api_error(500), api_error(500)])
        text = self.replace(rev, files[:1], ok=False)
        self.assertTrue(text.startswith("PATCH_UNCERTAIN:"), text)
        self.assertIn("UNKNOWN", text)

    def test_reread_failure_after_success_says_do_not_repeat(self):
        rev, _ = self.snapshot()
        real = self.fake.get_page_markdown
        with mock.patch.object(self.fake, "get_page_markdown", side_effect=[real(PID), real(PID), api_error(500)]):
            text = self.replace(rev, [{"target": B1, "path": self.make("a.html")}], ok=False)
        self.assertTrue(text.startswith("REREAD_FAILED: all 1 blocks were replaced"), text)

    def test_preview_skips_lock_and_writes(self):
        rev, handles = self.snapshot()
        with PageLock(self.store.locks_dir, PID):
            text = self.replace(rev, [{"target": B1, "path": self.make("a.html")}], preview=True)
        self.assertEqual(text, f"PREVIEW_REPLACE page: {PID} | rev: {rev} | count: 1\n---\n"
                               f"{B1}\tembed\t{handles[B1]}\ta.html\t3\ttext/html")
        self.assertEqual(self.writes(), [])

    def test_writes_wait_for_and_hold_the_page_lock(self):
        rev, _ = self.snapshot()
        files = [{"target": B1, "path": self.make("a.html")}]
        with mock.patch("server.tools.LOCK_TIMEOUT_SEC", 0.1), PageLock(self.store.locks_dir, PID):
            self.assertTrue(self.replace(rev, files, ok=False).startswith("LOCK_TIMEOUT"))
        self.assertEqual(self.writes(), [])
        self.fake.hooks.update(send_file_upload=self.assertPageLocked, update_block=self.assertPageLocked)
        self.replace(rev, files)
        self.assertEqual(self.fake.hooks, {})
        with PageLock(self.store.locks_dir, PID, timeout_sec=0):
            pass

    def test_page_change_during_upload_aborts_before_any_write(self):
        rev, _ = self.snapshot()
        self.edit_during_upload()
        text = self.replace(rev, [{"target": B1, "path": self.make("a.html")},
                                  {"target": B2, "path": self.make("b.json")}], ok=False)
        self.assertTrue(text.startswith("STALE_REV:"), text)
        self.assertIn("files were uploaded but no block was changed", text)
        self.assertIn("other.html", text)
        self.assertIn(self.snapshot()[0], text)
        self.assertEqual(self.fake.count("update_block"), 0)

    def test_concurrent_change_inside_a_batch_rolls_back(self):
        ext = "d" * 32
        self.fake.add_block(PID, ext, "embed", "x", b"", external="https://example.com/watch?v=1")
        files = [{"target": B1, "path": self.make("a.html")}, {"target": B2, "path": self.make("b.json")}]
        rev, _ = self.snapshot()
        self.fake.hooks["update_block"] = lambda: self.fake.swap_remotely(B2, b"theirs")
        text = self.replace(rev, files, ok=False)
        self.assertTrue(text.startswith("PARTIAL_REPLACE_ROLLED_BACK:"), text)
        self.assertIn(f"{B2}\tb.json\tnot written (CONCURRENT_MODIFICATION", text)
        self.assertEqual((self.fake.content(B1), self.fake.content(B2)), (b"old one", b"theirs"))
        # Only the query tells these external links apart.
        files[1] = {"target": ext, "path": files[0]["path"]}
        self.fake.hooks["update_block"] = lambda: self.fake.blocks[ext].update(external="https://example.com/watch?v=2")
        self.assertIn("CONCURRENT_MODIFICATION", self.replace(self.snapshot()[0], files, ok=False))
        self.assertEqual(self.fake.content(ext), "https://example.com/watch?v=2")

    def test_unreadable_block_inside_a_batch_rolls_back(self):
        rev, _ = self.snapshot()
        self.fake.fail["get_block"] = [None, None, api_error(500)]
        text = self.replace(rev, [{"target": B1, "path": self.make("a.html")},
                                  {"target": B2, "path": self.make("b.json")}], ok=False)
        self.assertTrue(text.startswith("PARTIAL_REPLACE_ROLLED_BACK:"), text)
        self.assertIn("CONCURRENCY_CHECK_FAILED", text)
        self.assertEqual((self.fake.content(B1), self.fake.content(B2)), (b"old one", b"old two"))

    def test_rollback_waits_out_the_rate_limit(self):
        rev, _ = self.snapshot()
        client = self.use_real_client()
        client.throttle = {("PATCH", f"/v1/blocks/{B2}"): [30], ("PATCH", f"/v1/blocks/{B1}"): [None, 60]}
        text = self.replace(rev, [{"target": B1, "path": self.make("a.html")},
                                  {"target": B2, "path": self.make("b.json")}], ok=False)
        self.assertTrue(text.startswith("PARTIAL_REPLACE_ROLLED_BACK:"), text)
        self.assertIn("RATE_LIMITED", text)
        self.assertEqual(self.clock.sleeps, [30.0, 60.0])
        self.assertEqual((self.fake.content(B1), self.fake.content(B2)), (b"old one", b"old two"))
        self.assertIn(f"rev: {self.snapshot()[0]}", text)

    def test_incompatible_media(self):
        others = {"pdf": "d" * 32, "audio": "ab" * 16, "video": "cd" * 16}
        for btype, block_id in others.items():
            self.fake.add_block(PID, block_id, btype, f"x.{btype}", b"x")
        rev, _ = self.snapshot()
        html = self.make("a.html")
        for preview in (True, False):
            for btype, block_id in {"image": B3, **others}.items():
                text = self.replace(rev, [{"target": block_id, "path": html}], ok=False, preview=preview)
                self.assertEqual(text, f"INVALID_ARGS: a.html (text/html) is not compatible with block type {btype}")
        self.assertEqual(self.writes(), [])
        for block_id, name in ((B1, "a.docx"), (B2, "a.png"), (B3, "a.avif"), (others["pdf"], "a.pdf"),
                               (others["audio"], "a.flac"), (others["video"], "a.mkv")):
            self.replace(rev, [{"target": block_id, "path": self.make(name)}], preview=True)

    def test_target_errors(self):
        other, para = "d" * 32, "cd" * 16
        self.fake.add_file_page(PID2, [(other, "embed", "o.html", b"other page")])
        self.fake.add_block(PID, para, "paragraph", "x", b"", external="x", shown=False)
        nested, toggle = "ab" * 16, "ac" * 16
        self.fake.add_block(PID, toggle, "toggle", "x", b"", external="x", shown=False)
        self.fake.add_block(PID, nested, "embed", "n.html", b"n", shown=False)
        self.fake.blocks[nested]["parent"] = {"type": "block_id", "block_id": dashed(toggle)}
        rev, _ = self.snapshot()
        path = self.make("a.html")
        for target, code in (("nope", "TARGET_NOT_FOUND"), (other, "TARGET_NOT_FOUND"),
                             (para, "UNSUPPORTED_BLOCK_TYPE")):
            self.assertTrue(self.replace(rev, [{"target": target, "path": path}], ok=False).startswith(code), target)
        text = self.replace(rev, [{"target": B1, "path": path}, {"target": "map.html", "path": path}], ok=False)
        self.assertTrue(text.startswith("DUPLICATE_TARGET"))
        self.replace(rev, [{"target": nested, "path": path}], preview=True)
        self.fake.blocks[nested]["in_trash"] = True
        self.assertTrue(self.replace(rev, [{"target": nested, "path": path}], ok=False).startswith("BLOCK_IN_TRASH"))
        self.assertEqual(self.writes(), [])

    def test_argument_and_local_file_errors(self):
        rev, _ = self.snapshot()
        path = self.make("a.html")
        good = {"target": B1, "path": path}
        self.assertTrue(self.replace(None, [good], ok=False).startswith("REV_REQUIRED"))
        self.assertTrue(self.replace("f" * 12, [good], ok=False).startswith("REV_NOT_FOUND"))
        for files in (None, [], ["x"], [{"path": path}], [{"target": B1}], [{**good, "type": "embed"}],
                      [{**good, "after": "end"}], [{**good, "name": "a/b.html"}], [{**good, "name": "x" * 901}]):
            self.assertTrue(self.replace(rev, files, ok=False).startswith("INVALID_ARGS"), files)
        for extra in ({"targets": [B1]}, {"dest": "x"}):
            self.assertTrue(self.replace(rev, [good], ok=False, **extra).startswith("INVALID_ARGS"))
        for bad in (str(self.local / "missing"), str(self.local), self.make("empty.html", b"")):
            text = self.replace(rev, [good, {"target": B2, "path": bad}], ok=False)
            self.assertTrue(text.startswith("FILE_READ_ERROR"), text)
        with mock.patch("server.tools.UPLOAD_MAX_BYTES", 2):
            self.assertTrue(self.replace(rev, [good], ok=False).startswith("FILE_TOO_LARGE"))
        self.assertEqual(self.writes(), [])


class InsertTests(FileToolCase):
    def insert(self, rev, files, ok=True, **kwargs):
        return (self.ok if ok else self.err)("notion_file", page=PID, action="insert", rev=rev, files=files, **kwargs)

    def appends(self):
        return [c for c in self.fake.calls if c[0] == "append_block_children"]

    def names(self):
        return [self.fake.blocks[b]["name"] for b in self.fake.order[PID] if not self.fake.blocks[b]["in_trash"]]

    def test_infers_types_and_groups_end(self):
        rev, _ = self.snapshot()
        names = ["a.html", "b.HTM", "c.png", "d.pdf", "e.mp3", "f.mp4", "g.md", "h.unknown"]
        types = ["embed", "embed", "image", "pdf", "audio", "video", "file", "file"]
        text = self.insert(rev, [{"path": self.make(n)} for n in names] + [{"path": self.make("i.html"), "type": "file"}])
        new_rev, _ = self.snapshot()
        self.assertRegex(text, rf"^INSERTED page: {PID} \| rev: {rev} -> {new_rev} \| count: 9 \| receipt: \w+\n---\n")
        self.assertEqual([r[1:] for r in self.rows(text)],
                         [[t, n, "3"] for t, n in zip(types + ["file"], names + ["i.html"])])
        self.assertEqual([r[0] for r in self.rows(text)], self.fake.order[PID][3:])
        (_, parent, children, position), = self.appends()
        self.assertEqual((parent, position), (PID, {"type": "end"}))
        ids = list(self.fake.uploads)
        self.assertEqual(children[0], {"object": "block", "type": "embed",
                                       "embed": {"type": "file_upload", "file_upload": {"id": ids[0]}}})
        self.assertEqual(children[6]["file"]["name"], "g.md")
        self.assertEqual(self.fake.uploads[ids[6]]["content_type"], "text/markdown")

    def test_positions_and_chaining_keep_order(self):
        rev, _ = self.snapshot()
        spec = [("s1", "start"), ("s2", "start"), ("m1", B1), ("m2", dashed(B1)), ("e1", "end"), ("m3", B1),
                ("s3", "start"), ("e2", None)]
        self.insert(rev, [{"path": self.make(n + ".html"), "after": a} for n, a in spec])
        self.assertEqual(self.names(), ["s1.html", "s2.html", "s3.html", "map.html", "m1.html", "m2.html", "m3.html",
                                        "data.json", "pic.png", "e1.html", "e2.html"])
        positions = [c[3] for c in self.appends()]
        self.assertEqual(positions[:3], [{"type": "start"}, {"type": "after_block", "after_block": {"id": dashed(B1)}},
                                         {"type": "end"}])
        order = self.fake.order[PID]
        self.assertEqual(positions[3]["after_block"]["id"], dashed(order[5]))
        self.assertEqual(positions[4]["after_block"]["id"], dashed(order[1]))

    def test_more_than_100_children_are_split_in_order(self):
        rev, _ = self.snapshot()
        path = self.make("a.html")
        self.insert(rev, [{"path": path, "name": f"n{i}.html", "after": "start"} for i in range(150)])
        self.assertEqual([len(c[2]) for c in self.appends()], [100, 50])
        self.assertEqual(self.names()[:150], [f"n{i}.html" for i in range(150)])

    def test_stale_rev_and_upload_failure(self):
        rev, _ = self.snapshot()
        path = self.make("a.html")
        self.fake.fail["send_file_upload"] = [None, "pending"]
        text = self.insert(rev, [{"path": path}, {"path": path}], ok=False)
        self.assertTrue(text.startswith("UPLOAD_FAILED"))
        self.assertEqual(self.appends(), [])
        self.fake.calls.clear()
        self.fake.add_block(PID, "d" * 32, "embed", "other.html", b"x")
        text = self.insert(rev, [{"path": path}], ok=False)
        self.assertTrue(text.startswith("STALE_REV:"))
        self.assertIn("other.html", text)
        self.assertEqual(self.writes(), [])

    def test_later_failure_trashes_created_blocks(self):
        rev, _ = self.snapshot()
        files = [{"path": self.make("a.html"), "after": "start"}, {"path": self.make("b.html")}]
        self.fake.fail["append_block_children"] = [api_error()]
        self.assertTrue(self.insert(rev, files, ok=False).startswith("INSERT_FAILED:"))
        self.fake.fail["append_block_children"] = [None, api_error()]
        text = self.insert(rev, files, ok=False)
        self.assertTrue(text.startswith("PARTIAL_INSERT_ROLLED_BACK:"), text)
        self.assertEqual(self.snapshot()[0], rev)
        self.assertIn(f"rev: {rev}", text)
        self.fake.fail.update(append_block_children=[None, api_error()], update_block=[api_error()])
        text = self.insert(rev, files, ok=False)
        self.assertTrue(text.startswith("PARTIAL_INSERT_FAILED:"), text)
        self.assertIn("ROLLBACK FAILED", text)
        self.assertRegex(text, r"not in the base rev:\n\u27e8file:[0-9a-f]{8}:a\.html\u27e9")

    def test_uncertain_and_unidentified_appends(self):
        rev, _ = self.snapshot()
        files = [{"path": self.make("a.html")}]
        self.fake.fail["append_block_children"] = [uncertain(applied=False)]
        text = self.insert(rev, files, ok=False)
        self.assertTrue(text.startswith("PATCH_UNCERTAIN:"), text)
        self.assertIn("may have been applied", text)
        with mock.patch.object(self.fake, "append_block_children",
                               return_value=self.fake._resp({"results": [{"id": dashed(B1), "type": "embed"},
                                                                         {"id": dashed(B2), "type": "file"}]})):
            text = self.insert(rev, files, ok=False)
        self.assertIn("UNEXPECTED_RESPONSE", text)
        self.assertEqual(self.fake.count("update_block"), 0)
        self.fake.fail["append_block_children"] = [uncertain(applied=True)]
        text = self.insert(rev, files, ok=False)
        self.assertTrue(text.startswith("PATCH_UNCERTAIN:"), text)
        self.assertIn(":a.html\u27e9", text)

    def test_uncertain_later_append_is_not_reported_as_rolled_back(self):
        rev, _ = self.snapshot()
        self.fake.fail["append_block_children"] = [None, uncertain(applied=False)]
        text = self.insert(rev, [{"path": self.make("a.html"), "after": "start"}, {"path": self.make("b.html")}],
                           ok=False)
        self.assertTrue(text.startswith("PARTIAL_INSERT_FAILED:"), text)
        self.assertIn("moved to trash", text)
        self.assertEqual(self.snapshot()[0], rev)

    def test_writes_wait_for_and_hold_the_page_lock(self):
        rev, _ = self.snapshot()
        files = [{"path": self.make("a.html")}]
        with mock.patch("server.tools.LOCK_TIMEOUT_SEC", 0.1), PageLock(self.store.locks_dir, PID):
            self.assertTrue(self.insert(rev, files, ok=False).startswith("LOCK_TIMEOUT"))
        self.assertEqual(self.writes(), [])
        self.fake.hooks.update(send_file_upload=self.assertPageLocked, append_block_children=self.assertPageLocked)
        self.insert(rev, files)
        self.assertEqual(self.fake.hooks, {})

    def test_page_change_during_upload_aborts_before_any_write(self):
        rev, _ = self.snapshot()
        self.edit_during_upload()
        text = self.insert(rev, [{"path": self.make("a.html")}], ok=False)
        self.assertTrue(text.startswith("STALE_REV:"), text)
        self.assertIn("files were uploaded but no block was changed", text)
        self.assertIn("other.html", text)
        self.assertEqual(self.appends(), [])

    def test_rollback_waits_out_the_rate_limit(self):
        rev, _ = self.snapshot()
        client = self.use_real_client()
        client.throttle = {("PATCH", f"/v1/blocks/{PID}/children"): [None, 30]}
        text = self.insert(rev, [{"path": self.make("a.html"), "after": "start"}, {"path": self.make("b.html")}],
                           ok=False)
        self.assertTrue(text.startswith("PARTIAL_INSERT_ROLLED_BACK:"), text)
        self.assertIn("RATE_LIMITED", text)
        self.assertEqual(self.clock.sleeps, [30.0])
        self.assertEqual(self.snapshot()[0], rev)

    def test_after_block_must_be_a_live_direct_child(self):
        nested, toggle, trashed, other = "ab" * 16, "ac" * 16, "ad" * 16, "ae" * 16
        self.fake.add_block(PID, toggle, "toggle", "x", b"", external="x", shown=False)
        self.fake.add_block(PID, nested, "embed", "n.html", b"n", shown=False)
        self.fake.blocks[nested]["parent"] = {"type": "block_id", "block_id": dashed(toggle)}
        self.fake.add_block(PID, trashed, "embed", "t.html", b"t")
        self.fake.blocks[trashed]["in_trash"] = True
        self.fake.add_file_page(PID2, [(other, "embed", "o.html", b"o")])
        rev, _ = self.snapshot()
        path = self.make("a.html")
        for preview in (True, False):
            for after, code in (("ef" * 16, "TARGET_NOT_FOUND"), (trashed, "BLOCK_IN_TRASH"),
                                (nested, "INVALID_ARGS"), (other, "INVALID_ARGS")):
                text = self.insert(rev, [{"path": path, "after": B1}, {"path": path, "after": after}], ok=False,
                                   preview=preview)
                self.assertTrue(text.startswith(f"{code}: after block {dashed(after)}"), text)
        self.assertIn(f"is not a direct child of page {PID}", text)
        self.assertEqual(self.writes(), [])
        self.insert(rev, [{"path": path, "after": toggle}], preview=True)

    def test_incompatible_media(self):
        rev, _ = self.snapshot()
        for name, btype in (("a.html", "image"), ("a.png", "pdf"), ("a.mp4", "audio"), ("a.mp3", "video"),
                            ("a.docx", "pdf")):
            for preview in (True, False):
                text = self.insert(rev, [{"path": self.make(name), "type": btype}], ok=False, preview=preview)
                self.assertRegex(text, rf"^INVALID_ARGS: {name} \(.+\) is not compatible with block type {btype}$")
        self.assertEqual(self.writes(), [])
        for name, btype in (("a.png", "file"), ("a.docx", "embed"), ("a.mkv", "video")):
            self.insert(rev, [{"path": self.make(name), "type": btype}], preview=True)

    def test_preview_and_args(self):
        rev, _ = self.snapshot()
        path = self.make("a.html")
        with PageLock(self.store.locks_dir, PID):
            text = self.insert(rev, [{"path": path, "after": B1}], preview=True)
        self.assertEqual(text, f"PREVIEW_INSERT page: {PID} | rev: {rev} | count: 1\n---\n"
                               f"embed\t{dashed(B1)}\ta.html\t3\ttext/html")
        for item in ({"target": B1}, {"type": "table"}, {"after": "middle"}, {"after": ""}):
            self.assertTrue(self.insert(rev, [{"path": path, **item}], ok=False).startswith("INVALID_ARGS"), item)
        self.assertTrue(self.insert(None, [{"path": path}], ok=False).startswith("REV_REQUIRED"))
        self.assertEqual(self.writes(), [])

    def test_mcp_dispatch(self):
        server = MCPServer(lambda: self.tools)
        res = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                             "params": {"name": "notion_file", "arguments": {"page": PID, "action": "download"}}})
        self.assertFalse(res["result"]["isError"])
        self.assertTrue(res["result"]["content"][0]["text"].startswith("DOWNLOADED"))


class EmbedLintTests(FileToolCase):
    def test_lint(self):
        handle = "\u27e8file:0123abcd:map.html\u27e9"
        for md in (f'<embed source="{handle}" />', f'<embed source="{handle}">\ncap\n</embed>'):
            self.assertEqual(lint_markdown(md, known_handles=[handle]), [])
        self.assertEqual([i.code for i in lint_markdown(f'<embed source="{handle}">\ncap')], [MEDIA_SPLIT])
        self.assertEqual([i.code for i in lint_markdown("cap\n</embed>")], [MEDIA_SPLIT])
        nested = f'<embed source="{handle}">\n<image source="https://x.y/a.png">\n</image>\n</embed>'
        self.assertEqual([i.code for i in lint_markdown(nested)], [MEDIA_MALFORMED])

    def test_edit_around_embed(self):
        self.fake.add_page(PID2, "")
        md = self.fake._render(self.fake.page(PID)) + "\n\nTail text"
        self.fake.page(PID2)["raw"] = md
        rev, _ = self.read_rev(PID2)
        self.ok("notion_edit", page=PID2, rev=rev, ops=[{"find": "Tail text", "text": "Tail edited"}])
        self.assertEqual(canonicalize_markdown(self.fake.page(PID2)["raw"]).canonical_md,
                         canonicalize_markdown(md).canonical_md.replace("Tail text", "Tail edited"))


if __name__ == "__main__":
    unittest.main()
