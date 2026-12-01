#!/usr/bin/env python3
"""A minimal, *controlled* MCP server — JSON-RPC 2.0 over stdio.

This exists to test the ActionMesh MCP client against a real server that we wrote,
rather than against a mock. It is deliberately tiny and stdlib-only, and it is
deliberately *hostile in one place on purpose*: the ``malformed`` tool returns a
result that is not the MCP result shape, so the client's trust boundary is exercised
by real bytes rather than by a fake returning a canned exception.

Protocol surface implemented (the subset the client speaks):

* ``initialize``                 -> protocolVersion / capabilities / serverInfo
* ``notifications/initialized``  -> no reply (a notification)
* ``tools/list``                 -> the four tools below, with JSON input schemas
* ``tools/call``                 -> dispatch by name

Tools:

* ``echo``        (read-only)    returns the caller's ``text`` unchanged.
* ``get_status``  (read-only)    returns a small status object for this server.
* ``append_line`` (state-chang.) appends ``line`` to ``<state_dir>/log.txt``. The
                                 path is fixed by the process environment; the caller
                                 supplies only the line, so no path can escape.
* ``malformed``   (broken)       returns ``content`` as a string instead of an array,
                                 which a correct client must refuse.
* ``slow``        (read-only)    sleeps for ``seconds`` (bounded to 30s) before
                                 answering, so a client's per-request timeout is
                                 exercised against a real slow server, not a fast pipe.

Reading a request that is not valid JSON, has no method, or names an unknown method
produces a protocol error rather than a guess. Requests *without* an ``id`` are
notifications and are never answered.

Run::

    python scripts/acceptance/mcp_controlled_server.py [--state-dir DIR]

It reads one JSON object per line on stdin and writes one JSON object per line on
stdout, flushing each line. Diagnostics go to stderr only, so stdout stays a clean
framed channel.
"""

from __future__ import annotations

import json
import os
import sys
import time

PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "actionmesh-controlled-mcp", "version": "1.0.0"}

#: The one place this server writes. Taken from the environment (or --state-dir) so a
#: test controls it and the server never reaches outside it.
STATE_DIR = os.environ.get("ACTIONMESH_MCP_STATE_DIR", "")

#: Declared tool schemas. These are what the client validates arguments against
#: before sending, so they must be honest about required fields and types.
TOOLS = [
    {
        "name": "echo",
        "description": "Return the provided text unchanged. Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "get_status",
        "description": "Report this server's status. Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "append_line",
        "description": "Append one line to the server state log. Changes state.",
        "inputSchema": {
            "type": "object",
            "properties": {"line": {"type": "string"}},
            "required": ["line"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False},
    },
    {
        "name": "malformed",
        "description": "Returns a malformed result on purpose, to test the client.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "slow",
        "description": "Sleep for a few seconds, then report. Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {"seconds": {"type": "number"}},
            "required": ["seconds"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True},
    },
]


def _text_result(payload: str) -> dict:
    return {"content": [{"type": "text", "text": payload}], "isError": False}


def _call_tool(name: str, arguments: dict) -> dict:
    if name == "echo":
        return _text_result(str(arguments.get("text", "")))
    if name == "get_status":
        return _text_result(json.dumps({"state_dir": STATE_DIR or None, "ok": True}))
    if name == "append_line":
        line = arguments.get("line")
        if not isinstance(line, str):
            return {"content": [{"type": "text", "text": "line must be a string"}], "isError": True}
        if not STATE_DIR:
            return {
                "content": [{"type": "text", "text": "no state dir configured"}],
                "isError": True,
            }
        target = os.path.join(STATE_DIR, "log.txt")
        # Refuse a line that could forge log structure; the point is one appended line.
        if "\n" in line or "\r" in line:
            return {"content": [{"type": "text", "text": "line may not contain newlines"}], "isError": True}
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
        return _text_result(f"appended {len(line)} bytes")
    if name == "malformed":
        # The deliberate boundary violation: content is a string, not an array.
        return {"content": "this is not an array", "isError": False}
    if name == "slow":
        seconds = arguments.get("seconds", 0)
        if not isinstance(seconds, (int, float)) or isinstance(seconds, bool):
            return {"content": [{"type": "text", "text": "seconds must be a number"}], "isError": True}
        # Bounded so a stray request cannot wedge this server indefinitely.
        time.sleep(min(max(float(seconds), 0.0), 30.0))
        return _text_result(f"slept {seconds}")
    return {"content": [{"type": "text", "text": f"unknown tool {name!r}"}], "isError": True}


def _handle(request: object) -> dict | None:
    if not isinstance(request, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
    request_id = request.get("id")
    method = request.get("method")
    if not isinstance(method, str):
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32600, "message": "missing method"}}
    params = request.get("params") or {}

    # A notification (no id) is never answered.
    is_notification = request_id is None

    if method == "initialize":
        if is_notification:
            return None
        result = {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": dict(SERVER_INFO),
            "instructions": "Controlled server for ActionMesh testing.",
        }
        return {"jsonrpc": "2.0", "id": request_id, "result": result}
    if method == "notifications/initialized":
        return None
    if method == "tools/list":
        if is_notification:
            return None
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        if is_notification:
            return None
        if not isinstance(params, dict):
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "params must be an object"}}
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(name, str) or not isinstance(arguments, dict):
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "bad tool call"}}
        return {"jsonrpc": "2.0", "id": request_id, "result": _call_tool(name, arguments)}

    if is_notification:
        return None
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": f"unknown method {method!r}"}}


def main(argv: list[str]) -> int:
    global STATE_DIR
    for index, arg in enumerate(argv):
        if arg == "--state-dir" and index + 1 < len(argv):
            STATE_DIR = argv[index + 1]
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            request = json.loads(raw)
        except ValueError:
            sys.stdout.write(
                json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
                + "\n"
            )
            sys.stdout.flush()
            continue
        response = _handle(request)
        if response is not None:
            sys.stdout.write(json.dumps(response, separators=(",", ":")) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
