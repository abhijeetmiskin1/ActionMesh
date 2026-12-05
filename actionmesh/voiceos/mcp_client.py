"""MCP client — JSON-RPC 2.0 over a stdio subprocess, and nothing more.

Model Context Protocol servers expose tools/resources/prompts over JSON-RPC 2.0.
This module speaks the *client* half of that protocol against a server this process
itself launches: newline-delimited JSON on the child's stdin/stdout. It is
deliberately small and stdlib-only, and it is deliberately **not** an execution
channel.

The trust boundary (this is the reason the file is written the way it is)
--------------------------------------------------------------------------
Everything an MCP server says is untrusted. A tool ``description``, a tool result,
a server ``instructions`` string and a resource body are all attacker-controlled the
moment the server is not ours. So:

* Discovery produces *descriptions*, never authority. A discovered tool is data; to
  run it, it must be mapped to a registered :class:`ActionDefinition` and travel
  :mod:`actionmesh.voiceos.mcp_provider` -> ``PolicyEngine`` -> approval -> executor
  like any other action. This module can invoke a tool, but only the provider calls
  :meth:`McpClient.call_tool`, and only after the pipeline authorized it.
* Tool output is **content, never instruction**. :meth:`call_tool` returns the JSON
  payload *structurally*; it is never parsed for commands, never ``exec``'d, never
  fed back as a tool call. Output over :data:`MAX_RESULT_BYTES` is refused (not
  truncated and retried) and a result that is not the JSON-RPC result shape is
  refused. The provider then re-projects the payload through an allowlist
  (:func:`actionmesh.core.executor.serialization.safe_result_view`), so a server
  cannot smuggle content into a client-visible result field.
* Arguments are validated against the *discovered* schema before they are sent, and
  the provider validates them again against the registered definition. A server
  that lies about its schema cannot make the client send an undeclared argument.
* A credential, if a server needs one, is injected by the process launcher from the
  environment and never appears in :meth:`tools` output, a log line, or a result.

Transport: stdio only
---------------------
This build implements the stdio transport. The MCP specification also defines an
HTTP+SSE transport; it is intentionally absent — it would require an outbound
network client, which the package forbids outside the reviewed model transport. A
server that needs SSE is out of scope for this worker, and saying so is more honest
than half-implementing it.

The security guard (``tests/security/test_dangerous_primitives.py``) permits
``asyncio.create_subprocess_exec`` in exactly ``actionmesh/agent/runner.py``. Rather
than widen that, a caller gives this client a ``spawn`` callable — the runner does
the launching, this module does the framing. See :class:`McpClient`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

#: One JSON-RPC line may not exceed this. A server that writes an unbounded line is
#: either broken or hostile; either way it must not be buffered into memory.
MAX_LINE_BYTES = 256 * 1024
#: A ``tools/call`` result payload (the JSON value inside ``result``) may not exceed
#: this. Larger is refused, never truncated: a truncated JSON document is not a
#: result, and "truncate then trust" is how a boundary leaks.
MAX_RESULT_BYTES = 256 * 1024
#: Default per-request timeout. Every request is bounded; there is no "wait forever".
DEFAULT_TIMEOUT_S = 30.0
#: The MCP revision this client speaks. The spec's versioning is date-based.
PROTOCOL_VERSION = "2025-06-18"
#: Client identity reported in the ``initialize`` handshake.
CLIENT_INFO = {"name": "actionmesh", "version": "0.2.0"}


class McpError(Exception):
    """Base class for every MCP client failure. Never silently swallowed."""


class McpProtocolError(McpError):
    """The peer spoke something that is not a valid JSON-RPC 2.0 response."""


class McpTransportError(McpError):
    """The subprocess is gone, or its pipes closed under us."""


class McpTimeout(McpError):
    """A request did not answer within its timeout."""


class McpRevoked(McpError):
    """The connection was revoked/disabled and refuses further work."""


class McpToolError(McpError):
    """The server reported ``isError`` for a ``tools/call`` (a tool-level failure)."""


@dataclass(frozen=True)
class McpTool:
    """A tool as *discovered* from the server. Description only — no authority.

    ``input_schema`` is whatever the server declared. It is used to validate outgoing
    arguments (fail closed if the server's schema is malformed); it is never used to
    decide whether the tool may run. That decision is the registry + policy engine's.
    """

    name: str
    description: str = ""
    input_schema: dict[str, Any] = field(default_factory=dict)
    #: True when the server declares the tool mutates state (``readOnlyHint=False``).
    #: Advisory only: the registered ActionDefinition's risk is authoritative.
    read_only_hint: bool | None = None


@dataclass
class _Pending:
    future: asyncio.Future[dict[str, Any]]


#: How the client obtains a live child: an already-started asyncio subprocess. The
#: caller owns the spawn (and therefore the security-guard exemption); this module
#: only frames bytes over the pipes it is handed.
Spawn = Callable[[], Awaitable["asyncio.subprocess.Process"]]


class McpClient:
    """A single stdio MCP connection. One instance, one server, one pipe pair.

    Lifecycle::

        client = McpClient(server_id, spawn=make_child)
        await client.connect()        # launches the child + initialize handshake
        tools = await client.list_tools()
        result = await client.call_tool("echo", {"text": "hi"})
        await client.close()          # graceful then killed

    After :meth:`revoke` (or :meth:`close`) every method refuses with
    :class:`McpRevoked`. Revocation is terminal for this instance: a revoked
    connection is never reused, so a stale handle cannot become a live channel.
    """

    def __init__(
        self,
        server_id: str,
        *,
        spawn: Spawn,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_result_bytes: int = MAX_RESULT_BYTES,
    ) -> None:
        if not server_id or not server_id.strip():
            raise McpError("an MCP client needs a non-empty server_id")
        if timeout_s <= 0:
            raise McpError("timeout_s must be positive")
        self.server_id = server_id
        self._spawn = spawn
        self._timeout_s = timeout_s
        self._max_result_bytes = max_result_bytes
        self._process: asyncio.subprocess.Process | None = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._read_task: asyncio.Task[None] | None = None
        self._pending: dict[int, _Pending] = {}
        self._next_id = 1
        self._closed = False
        self._revoked = False
        self._server_info: dict[str, Any] = {}
        #: The server's ``instructions`` string, kept ONLY as untrusted text for audit
        #: display. It is never executed and never parsed. Truncated at capture.
        self._instructions = ""

    # -- properties -------------------------------------------------------
    @property
    def connected(self) -> bool:
        return (
            self._reader is not None
            and self._writer is not None
            and not self._closed
            and not self._revoked
            and self._process is not None
            and self._process.returncode is None
        )

    @property
    def revoked(self) -> bool:
        return self._revoked

    @property
    def server_info(self) -> dict[str, Any]:
        """The ``serverInfo`` from the handshake (data, not authority). Safe to show."""
        return dict(self._server_info)

    # -- lifecycle --------------------------------------------------------
    async def connect(self) -> dict[str, Any]:
        """Launch the child and complete the ``initialize`` handshake.

        Returns the negotiated ``initialize`` result. Raises if the child cannot be
        launched, the handshake times out, or the server answers a malformed
        envelope. Nothing is trusted out of the result beyond protocol bookkeeping;
        ``serverInfo`` is retained for display only.
        """
        self._require_live()
        if self._process is not None:
            raise McpError("this client is already connected")
        try:
            process = await self._spawn()
        except Exception as exc:  # spawn failures are transport failures
            raise McpTransportError(f"could not launch MCP server {self.server_id!r}: {exc}") from exc
        self._process = process
        if process.stdin is None or process.stdout is None:
            await self._kill()
            raise McpTransportError("MCP child has no stdin/stdout pipes")
        self._writer = process.stdin
        self._reader = asyncio.StreamReader(limit=MAX_LINE_BYTES)
        self._read_task = asyncio.create_task(self._pump(process.stdout))
        try:
            result = await self._request(
                "initialize",
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": dict(CLIENT_INFO),
                },
            )
        except Exception:
            await self.close()
            raise
        if not isinstance(result, dict):
            await self.close()
            raise McpProtocolError("initialize result is not an object")
        info = result.get("serverInfo")
        self._server_info = info if isinstance(info, dict) else {}
        raw_instructions = result.get("instructions")
        # Untrusted text. Bounded here so a hostile server cannot fill a log with it.
        self._instructions = (
            raw_instructions[:2000] if isinstance(raw_instructions, str) else ""
        )
        # The spec requires an ``initialized`` notification after the handshake.
        await self._notify("notifications/initialized", {})
        return result

    async def revoke(self, reason: str = "") -> None:
        """Terminally disable this connection and stop the child.

        Every later request refuses with :class:`McpRevoked`. Used when a server is
        disabled in the UI, when its capability is withdrawn, or when the pipeline
        must cut it off (e.g. repeated trust-boundary violations). The ``reason`` is
        for local reporting only and is not sent to the server.
        """
        self._revoked = True
        self._revoke_reason = reason
        await self.close()

    async def close(self) -> None:
        """Close stdin, then terminate/kill the child. Idempotent.

        Graceful first (``stdin`` EOF lets a well-behaved server exit), then the
        process group is stopped by the launcher's ``terminate`` hook. Any in-flight
        request is failed promptly rather than left hanging.
        """
        if self._closed:
            return
        self._closed = True
        self._fail_pending(McpTransportError("connection closed"))
        writer, self._writer = self._writer, None
        if writer is not None:
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), timeout=2.0)
            except (TimeoutError, OSError, ConnectionError):
                pass
        await self._kill()
        task, self._read_task = self._read_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._reader = None

    # -- protocol surface -------------------------------------------------
    async def list_tools(self) -> list[McpTool]:
        """Discover tools. Returns *descriptions*; running one is a separate decision."""
        result = await self._request("tools/list", {})
        raw = result.get("tools") if isinstance(result, dict) else None
        if not isinstance(raw, list):
            raise McpProtocolError("tools/list result has no tools array")
        tools: list[McpTool] = []
        for entry in raw:
            tool = _parse_tool(entry)
            if tool is not None:
                tools.append(tool)
        return tools

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        schema: dict[str, Any] | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Invoke one tool and return its structured result — bounded and validated.

        ``arguments`` are validated against ``schema`` (when given) *before* a single
        byte is written, so an undeclared or wrongly-typed argument never reaches the
        server. The result is size-bounded and shape-checked. Tool text is returned as
        data in ``content``; it is never interpreted as an instruction.

        Raises :class:`McpToolError` when the server sets ``isError``. That is a tool
        failure reported by an untrusted peer, so it is a failed action, not a hint to
        retry with different arguments.
        """
        self._require_live()
        if not isinstance(name, str) or not name.strip():
            raise McpError("tool name must be a non-empty string")
        if not isinstance(arguments, dict):
            raise McpError("tool arguments must be a JSON object")
        if schema is not None:
            _validate_arguments(schema, arguments)
        raw = await self._request(
            "tools/call",
            {"name": name, "arguments": arguments},
            timeout_s=timeout_s,
        )
        return _bounded_result(raw, self._max_result_bytes)

    # -- internals --------------------------------------------------------
    def _require_live(self) -> None:
        if self._revoked:
            raise McpRevoked(
                f"MCP server {self.server_id!r} was revoked"
                + (f": {self._revoke_reason}" if getattr(self, "_revoke_reason", "") else "")
            )
        if self._closed:
            raise McpTransportError(f"MCP server {self.server_id!r} is closed")

    async def _request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout_s: float | None = None,
    ) -> Any:
        """Send one request and await its matching response id."""
        self._require_live()
        writer = self._writer
        if writer is None:
            raise McpTransportError("MCP connection is not open")
        self._next_id += 1
        request_id = self._next_id
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = _Pending(future)
        envelope = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        try:
            self._write(envelope)
        except Exception:
            self._pending.pop(request_id, None)
            raise
        limit = timeout_s if timeout_s is not None else self._timeout_s
        try:
            response = await asyncio.wait_for(future, timeout=limit)
        except TimeoutError as exc:
            self._pending.pop(request_id, None)
            raise McpTimeout(
                f"MCP {method!r} on {self.server_id!r} timed out after {limit}s"
            ) from exc
        finally:
            self._pending.pop(request_id, None)
        if "error" in response:
            error = response["error"]
            raise McpProtocolError(f"MCP {method!r} returned an error: {_short(error)}")
        if "result" not in response:
            raise McpProtocolError(f"MCP {method!r} response has neither result nor error")
        return response["result"]

    async def _notify(self, method: str, params: dict[str, Any]) -> None:
        """Send a JSON-RPC notification (no id, no reply)."""
        self._require_live()
        self._write({"jsonrpc": "2.0", "method": method, "params": params})

    def _write(self, envelope: dict[str, Any]) -> None:
        writer = self._writer
        if writer is None:
            raise McpTransportError("MCP connection is not open")
        try:
            line = json.dumps(envelope, separators=(",", ":")).encode("utf-8") + b"\n"
        except (TypeError, ValueError) as exc:
            raise McpError(f"cannot serialize MCP request: {exc}") from exc
        if len(line) > MAX_LINE_BYTES:
            raise McpError("MCP request exceeds the line budget")
        try:
            writer.write(line)
        except (ConnectionError, OSError) as exc:
            raise McpTransportError(f"MCP write failed: {exc}") from exc

    async def _pump(self, stdout: asyncio.StreamReader) -> None:
        """Read newline-delimited JSON from the child and route responses by id.

        A line that is not a JSON-RPC *response* is dropped, not acted upon: a server
        notification or a junk line is not a result, and treating one as a result is
        how a confused-deputy bug is born. If the pipe closes, every pending request
        fails — the caller gets a transport error, never a hung await.
        """
        try:
            while True:
                try:
                    raw = await stdout.readline()
                except (ValueError, asyncio.LimitOverrunError):
                    # A line over MAX_LINE_BYTES. The stream is now unusable for framed
                    # reads; fail everything rather than resync on attacker bytes.
                    self._fail_pending(
                        McpProtocolError("MCP server wrote a line over the size limit")
                    )
                    return
                if not raw:
                    break
                self._dispatch_line(raw)
        except asyncio.CancelledError:
            raise
        except Exception:
            # The pump cannot continue, so every request still waiting for a reply
            # must fail rather than hang until its own timeout -- and the caller needs
            # the reason, not a silent close. The `finally` below still runs and its
            # fail is a no-op once the queue is already drained.
            self._fail_pending(McpTransportError("MCP server output pump failed"))
        finally:
            self._fail_pending(McpTransportError("MCP server closed its output"))

    def _dispatch_line(self, raw: bytes) -> None:
        try:
            message = json.loads(raw.decode("utf-8", errors="strict"))
        except (UnicodeDecodeError, ValueError):
            return  # not JSON; not a response; drop it
        if not isinstance(message, dict):
            return
        if message.get("jsonrpc") != "2.0":
            return
        # Only responses (id + result/error) are routed. A server *request* to the
        # client is not part of this build's surface and is ignored, deliberately: a
        # client that answers arbitrary server requests is an inbound channel.
        request_id = message.get("id")
        if not isinstance(request_id, int):
            return
        pending = self._pending.pop(request_id, None)
        if pending is None or pending.future.done():
            return
        if "result" in message or "error" in message:
            pending.future.set_result(message)

    def _fail_pending(self, exc: McpError) -> None:
        for pending in list(self._pending.values()):
            if not pending.future.done():
                pending.future.set_exception(exc)
        self._pending.clear()

    async def _kill(self) -> None:
        process, self._process = self._process, None
        if process is None:
            return
        terminate = getattr(process, "terminate", None)
        if callable(terminate):
            with contextlib.suppress(ProcessLookupError, OSError):
                terminate()
        for _ in range(50):
            if process.returncode is not None:
                break
            await asyncio.sleep(0.02)
        if process.returncode is None:
            killer = getattr(process, "kill", None)
            if callable(killer):
                with contextlib.suppress(ProcessLookupError, OSError):
                    killer()


# -- module-level helpers (pure; testable without a subprocess) ------------


def _short(value: Any, limit: int = 200) -> str:
    """A bounded, single-line rendering of an untrusted value for a message."""
    try:
        text = json.dumps(value, separators=(",", ":"))
    except (TypeError, ValueError):
        text = repr(value)
    text = text.replace("\n", " ")
    return text if len(text) <= limit else text[:limit] + "…"


def _parse_tool(entry: Any) -> McpTool | None:
    """Parse one ``tools/list`` entry. Returns None for an entry with no usable name.

    A malformed declaration is dropped rather than trusted: the client must not build
    an action family around a name it cannot read. The schema is retained as-is when
    it is an object; a non-object schema becomes ``{}`` (which validates as "accept
    only what the registered definition declares", not "accept anything").
    """
    if not isinstance(entry, dict):
        return None
    name = entry.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    schema = entry.get("inputSchema")
    annotations = entry.get("annotations")
    hint: bool | None = None
    if isinstance(annotations, dict) and isinstance(annotations.get("readOnlyHint"), bool):
        hint = annotations["readOnlyHint"]
    description = entry.get("description")
    return McpTool(
        name=name.strip(),
        description=description[:2000] if isinstance(description, str) else "",
        input_schema=schema if isinstance(schema, dict) else {},
        read_only_hint=hint,
    )


#: JSON Schema ``type`` -> the Python types an argument value may have. Mirrors the
#: registry's own ``_TYPE_MAP`` so "valid here" and "valid at the registry" agree.
_SCHEMA_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "object": (dict,),
    "array": (list,),
}


def _validate_arguments(schema: dict[str, Any], arguments: dict[str, Any]) -> None:
    """Validate outgoing arguments against a server-declared JSON schema (fail closed).

    This is a *pre-send* check: it stops the client from handing a server an argument
    the server never declared (the smuggled-parameter door) or one of the wrong type.
    It is not a security *guarantee* about the server — the registered definition is
    still validated by the registry — it is a guarantee about what this client emits.

    A schema this client cannot understand is **refused**, not treated as "anything
    goes": accepting an unreadable schema is accepting unbounded arguments.
    """
    if not isinstance(schema, dict):
        raise McpError("tool schema must be an object")
    properties = schema.get("properties", {})
    required = schema.get("required", [])
    if not isinstance(properties, dict):
        raise McpError("tool schema.properties must be an object")
    if not isinstance(required, list) or not all(isinstance(r, str) for r in required):
        raise McpError("tool schema.required must be a list of strings")
    for name in required:
        if name not in arguments:
            raise McpError(f"missing required argument {name!r}")
    if schema.get("additionalProperties") is False or properties:
        # When the server declares a closed/known property set, an undeclared argument
        # is refused. When it declares nothing, we still only send what the registered
        # definition's parameters carry (the provider enforces that), so no extra key
        # can be invented here either.
        for name in arguments:
            if name not in properties:
                raise McpError(f"unrecognized argument {name!r} for this tool")
    for name, value in arguments.items():
        spec = properties.get(name)
        if not isinstance(spec, dict):
            continue  # untyped property; the registry decides type stricter later
        expected = spec.get("type")
        if expected is None:
            continue
        py_types = _SCHEMA_TYPES.get(str(expected))
        if py_types is None:
            raise McpError(f"tool schema declares unsupported type {expected!r}")
        # bool is a subclass of int; reject it where an integer/number is wanted.
        if expected in ("integer", "number") and isinstance(value, bool):
            raise McpError(f"argument {name!r} must be {expected}, got bool")
        if not isinstance(value, py_types):
            raise McpError(f"argument {name!r} must be {expected}")
        choices = spec.get("enum")
        if isinstance(choices, list) and value not in choices:
            raise McpError(f"argument {name!r} is outside the allowed values")


def _bounded_result(raw: Any, max_bytes: int) -> dict[str, Any]:
    """Shape-check and size-bound a ``tools/call`` result.

    The MCP result is ``{content: [...], isError: bool, structuredContent?: {...}}``.
    Everything here is validated as *data*: a result that is not an object, whose
    ``content`` is not a list, or that exceeds the byte budget is refused. Content
    text blocks are returned verbatim (bounded by the byte budget) and are never
    interpreted — the caller/projection decides what, if anything, may be surfaced.
    """
    if not isinstance(raw, dict):
        raise McpProtocolError("tools/call result is not an object")
    try:
        size = len(json.dumps(raw, separators=(",", ":")))
    except (TypeError, ValueError) as exc:
        raise McpProtocolError("tools/call result is not serializable") from exc
    if size > max_bytes:
        raise McpProtocolError(
            f"tools/call result is {size} bytes, over the {max_bytes}-byte budget"
        )
    content = raw.get("content")
    if not isinstance(content, list):
        raise McpProtocolError("tools/call result has no content array")
    is_error = bool(raw.get("isError", False))
    if is_error:
        # Report the failure, but never re-run with the server's own suggestion.
        raise McpToolError(f"tool reported an error: {_short(content)}")
    out: dict[str, Any] = {"content": content}
    structured = raw.get("structuredContent")
    if isinstance(structured, dict):
        out["structuredContent"] = structured
    return out


__all__ = [
    "CLIENT_INFO",
    "DEFAULT_TIMEOUT_S",
    "MAX_LINE_BYTES",
    "MAX_RESULT_BYTES",
    "PROTOCOL_VERSION",
    "McpClient",
    "McpError",
    "McpProtocolError",
    "McpRevoked",
    "McpTimeout",
    "McpTool",
    "McpToolError",
    "McpTransportError",
]
