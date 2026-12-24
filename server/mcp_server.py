"""mixdog-notion stdio MCP server: JSON-RPC 2.0 over newline-delimited JSON.

stdout carries protocol messages only; diagnostics go to stderr.
"""

from __future__ import annotations

import json
import sys
import traceback
from pathlib import Path
from typing import BinaryIO, Callable, Optional

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from server.auth import TokenManager, resolve_plugin_data_dir, resolve_plugin_root  # noqa: E402
from server.client import NotionClient  # noqa: E402
from server.store import StateStore  # noqa: E402
from server.tools import NotionTools, finalize_output  # noqa: E402

SERVER_NAME = "mixdog-notion"
SERVER_VERSION = "0.2.0"
DEFAULT_PROTOCOL_VERSION = "2025-06-18"
INSTRUCTIONS = "Use first for Notion pages & files (read/edit/create/attach); search/DB -> mcp__notion."

_S = {"type": "string"}
_B = {"type": "boolean"}


def _s(description: str) -> dict:
    return {"type": "string", "description": description}


def _b(description: str) -> dict:
    return {"type": "boolean", "description": description}


TOOLS = [
    {
        "name": "notion_read",
        "description": "Read Notion page(s): small inline, large outline+preview, or at/find/since/full/file/headings.",
        "annotations": {"readOnlyHint": True},
        "inputSchema": {
            "type": "object",
            "required": ["page"],
            "properties": {
                "page": {"description": "ID, URL, title:<text>, or list<=5",
                         "oneOf": [_S, {"type": "array", "items": _S}]},
                "rev": _s("Cached rev (offline)"),
                "at": _s("Section s2, heading, lines 40-120, block b3, or u1"),
                "find": _s("Text/regex with context"),
                "since": _s("Older rev; diff to now"),
                "full": _b("Whole body in chunks"),
                "cursor": _s("Next-chunk token"),
                "lines": _b("Prefix N<TAB>"),
                "file": _b("Write checkout file; returns path"),
                "headings": _b("Heading block IDs (TSV: 32hex, type, text)"),
            },
        },
    },
    {
        "name": "notion_edit",
        "description": "Edit Notion page from rev via ops or checkout file: lint, 3-way merge, minimal PATCH.",
        "inputSchema": {
            "type": "object",
            "required": ["page"],
            "properties": {
                "page": _S,
                "rev": _s("Base rev (file: in header)"),
                "ops": {
                    "type": "array",
                    "description": "Non-overlapping on rev: {find,text,at?,all?} {from,to,text} "
                                   "{at,text|append|prepend|delete} {after|before,text} {lines:[a,b],text}",
                    "items": {
                        "type": "object",
                        "properties": {
                            "find": _S, "from": _S, "to": _S, "at": _S, "after": _S, "before": _S,
                            "lines": {"type": "array", "items": {"type": "integer"}},
                            "text": _S, "append": _S, "prepend": _S, "delete": _B, "all": _B,
                        },
                    },
                },
                "file": _s("Checkout file path"),
                "title": _s("New page title"),
                "allow_delete": _b("Allow removing child pages/DBs or >30%"),
                "preview": _b("Dry run: merge, lint, diff"),
            },
        },
    },
    {
        "name": "notion_create",
        "description": "Create child page under parent page with linted Markdown.",
        "inputSchema": {
            "type": "object",
            "required": ["parent", "title"],
            "properties": {
                "parent": _s("Parent page ID or URL"),
                "title": _S,
                "markdown": _S,
                "file": _s("Local Markdown file"),
            },
        },
    },
    {
        "name": "notion_file",
        "description": "Download, replace, or insert page files (HTML embeds, images, PDFs).",
        "inputSchema": {
            "type": "object",
            "required": ["page", "action"],
            "properties": {
                "page": _S,
                "action": {"type": "string", "enum": ["download", "replace", "insert"]},
                "rev": _s("Base rev (required for replace/insert)"),
                "targets": {"type": "array", "items": _S,
                            "description": "download: handles, 8hex keys, block IDs, or filenames (omit=all)"},
                "dest": _s("download: destination dir (default plugin downloads dir)"),
                "files": {
                    "type": "array",
                    "description": "replace: [{target,path,name?}]; insert: [{path,type?,after?,name?}]",
                    "items": {
                        "type": "object",
                        "required": ["path"],
                        "properties": {
                            "target": _S, "path": _S,
                            "type": {"type": "string", "enum": ["embed", "file", "image", "pdf", "audio", "video"]},
                            "after": _S, "name": _S,
                        },
                    },
                },
                "preview": _b("replace/insert: dry run (validate files, rev, targets)"),
            },
        },
    },
]


def build_tools() -> NotionTools:
    data_dir = resolve_plugin_data_dir()
    store = StateStore(data_dir)
    token_manager = TokenManager(data_dir)
    return NotionTools(NotionClient(token_manager, store=store), store, token_manager, resolve_plugin_root())


def _log(message: str) -> None:
    print(f"[mixdog-notion] {message}", file=sys.stderr, flush=True)


def _error(msg_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


class MCPServer:
    def __init__(self, tools_factory: Callable[[], NotionTools] = build_tools):
        self._factory = tools_factory
        self._tools: Optional[NotionTools] = None

    @property
    def tools(self) -> NotionTools:
        if self._tools is None:
            self._tools = self._factory()
        return self._tools

    def close(self) -> None:
        if self._tools is not None:
            self._tools.store.close()

    def handle(self, msg) -> Optional[dict]:
        """One JSON-RPC message in, one response (or None for notifications) out."""
        if not isinstance(msg, dict):
            return _error(None, -32600, "Invalid Request")
        if "id" not in msg or "method" not in msg:
            return None  # notification, or a response to a request we never send
        if msg.get("jsonrpc") != "2.0" or not isinstance(msg["method"], str):
            return _error(msg["id"], -32600, "Invalid Request")
        method = msg["method"]
        msg_id = msg["id"]
        params = msg.get("params") or {}
        if method == "initialize":
            version = params.get("protocolVersion") if isinstance(params, dict) else None
            result = {
                "protocolVersion": version if isinstance(version, str) else DEFAULT_PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": INSTRUCTIONS,
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            if not isinstance(params, dict) or not isinstance(params.get("name"), str):
                return _error(msg_id, -32602, "tools/call needs params.name")
            try:
                text, is_error = self.tools.call(params["name"], params.get("arguments"))
            except Exception as exc:  # a tool bug must not kill the stdio loop
                _log(traceback.format_exc())
                text, is_error = finalize_output(f"INTERNAL_ERROR: {type(exc).__name__}: {exc}"), True
            result = {"content": [{"type": "text", "text": text}], "isError": is_error}
        else:
            return _error(msg_id, -32601, f"Method not found: {method}")
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def serve(stdin: BinaryIO, stdout: BinaryIO, server: Optional[MCPServer] = None) -> None:
    server = server or MCPServer()
    try:
        for raw in stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                msg = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                response = _error(None, -32700, "Parse error")
            else:
                response = server.handle(msg)
            if response is not None:
                stdout.write((json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
                stdout.flush()
    finally:
        server.close()


def main() -> int:
    try:
        serve(sys.stdin.buffer, sys.stdout.buffer)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
