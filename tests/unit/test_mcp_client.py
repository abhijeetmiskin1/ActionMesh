"""G09 — MCP interoperability: the client, the bridge, and the trust boundary.

These drive a *real* stdio subprocess (the controlled server in
``scripts/acceptance/mcp_controlled_server.py``) over real pipes. Nothing here stubs
JSON-RPC: the point of the worker is that framing, handshake, validation, bounding
and refusal are exercised against bytes a server actually wrote.

Every test runs its whole scenario inside **one** ``asyncio.run``. That is not a
test convenience — it is how the client is used. An :class:`McpClient` owns a
background read task bound to the loop it was started on; connecting in one loop and
calling in another would leave the pump dead and the call hanging, so the tests are
written the way a caller must write them.

The bridge tests at the end prove the property the architecture cares about most: a
discovered tool that no operator approved is **not** invocable — it is an unknown
action, and the pipeline denies it before any provider is consulted.
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from actionmesh.core.executor import ExecutionEngine
from actionmesh.core.graph import GraphBuilder
from actionmesh.core.permissions import (
    PermissionGrant,
    PolicyContext,
    PolicyEngine,
    default_policy,
    policy_from_rules,
)
from actionmesh.core.registry import ActionRegistry
from actionmesh.core.verification import VerificationEngine
from actionmesh.protocol.models import Action, ActionState, Identity, RiskLevel
from actionmesh.providers import default_mock_providers
from actionmesh.providers.base import ProviderError
from actionmesh.voiceos.mcp_client import (
    McpClient,
    McpError,
    McpRevoked,
    McpTimeout,
    McpTransportError,
)
from actionmesh.voiceos.mcp_provider import (
    PROVIDER,
    McpBinding,
    McpProvider,
    McpToolApproval,
    build_definitions,
)

REPO = Path(__file__).resolve().parents[2]
SERVER = REPO / "scripts" / "acceptance" / "mcp_controlled_server.py"


def server_spawn(state_dir: str):
    """A spawn callable that launches the controlled server as a child."""

    async def spawn() -> asyncio.subprocess.Process:
        return await asyncio.create_subprocess_exec(
            sys.executable,
            str(SERVER),
            "--state-dir",
            state_dir,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={**os.environ, "ACTIONMESH_MCP_STATE_DIR": state_dir},
        )

    return spawn


def run(coro: Awaitable[Any]) -> Any:
    return asyncio.run(coro)


async def with_client(state_dir: str, body: Callable[[McpClient], Awaitable[Any]], **kwargs: Any):
    """Open one client in this loop, run ``body``, then always close it."""
    client = McpClient("controlled", spawn=server_spawn(state_dir), **kwargs)
    await client.connect()
    try:
        return await body(client)
    finally:
        await client.close()


class ClientCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="am-mcp-")
        self.state_dir = self._tmp.name

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def scenario(self, body: Callable[[McpClient], Awaitable[Any]], **kwargs: Any) -> Any:
        return run(with_client(self.state_dir, body, **kwargs))


class TestHandshake(ClientCase):
    def test_initialize_negotiates_and_cleans_up(self) -> None:
        async def body(client: McpClient) -> None:
            self.assertTrue(client.connected)
            self.assertEqual(client.server_info.get("name"), "actionmesh-controlled-mcp")

        self.scenario(body)

    def test_connect_twice_is_refused(self) -> None:
        async def body(client: McpClient) -> None:
            with self.assertRaises(McpError):
                await client.connect()

        self.scenario(body)


class TestToolsList(ClientCase):
    def test_discovers_tools_with_schemas(self) -> None:
        async def body(client: McpClient) -> None:
            tools = await client.list_tools()
            by_name = {t.name: t for t in tools}
            self.assertIn("echo", by_name)
            self.assertIn("append_line", by_name)
            echo = by_name["echo"]
            self.assertEqual(echo.input_schema["properties"]["text"]["type"], "string")
            self.assertEqual(echo.input_schema["required"], ["text"])
            self.assertTrue(echo.read_only_hint)
            self.assertFalse(by_name["append_line"].read_only_hint)

        self.scenario(body)


class TestCallTool(ClientCase):
    def test_happy_path_returns_structured_result(self) -> None:
        async def body(client: McpClient) -> None:
            result = await client.call_tool("echo", {"text": "hello"})
            self.assertEqual(result["content"][0]["text"], "hello")

        self.scenario(body)

    def test_invalid_arguments_rejected_before_send(self) -> None:
        schema = {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
            "additionalProperties": False,
        }

        async def body(client: McpClient) -> None:
            with self.assertRaises(McpError):
                await client.call_tool("echo", {}, schema=schema)
            with self.assertRaises(McpError):
                await client.call_tool("echo", {"text": "x", "smuggled": "y"}, schema=schema)
            with self.assertRaises(McpError):
                await client.call_tool("echo", {"text": 5}, schema=schema)
            # Nothing bad was sent, so the server is still healthy.
            self.assertTrue(client.connected)
            self.assertEqual((await client.call_tool("echo", {"text": "ok"}))["content"][0]["text"], "ok")

        self.scenario(body)

    def test_state_changing_tool_writes_through(self) -> None:
        async def body(client: McpClient) -> None:
            await client.call_tool("append_line", {"line": "first"})
            await client.call_tool("append_line", {"line": "second"})

        self.scenario(body)
        written = (Path(self.state_dir) / "log.txt").read_text(encoding="utf-8")
        self.assertEqual(written, "first\nsecond\n")

    def test_malformed_result_is_refused_not_interpreted(self) -> None:
        # The server returns content as a string; a correct client refuses it. Crucially
        # it is never coerced into a "result" and never treated as an instruction.
        async def body(client: McpClient) -> None:
            with self.assertRaises(McpError):
                await client.call_tool("malformed", {})

        self.scenario(body)

    def test_oversized_result_is_refused(self) -> None:
        async def body(client: McpClient) -> None:
            with self.assertRaises(McpError):
                await client.call_tool("echo", {"text": "x" * 200})

        self.scenario(body, max_result_bytes=16)


class TestTimeoutAndDisconnect(ClientCase):
    def test_timeout_is_reported_as_timeout(self) -> None:
        async def body(client: McpClient) -> None:
            # `slow` really sleeps, so the timeout fires against a live-but-slow server.
            with self.assertRaises(McpTimeout):
                await client.call_tool("slow", {"seconds": 1.5}, timeout_s=0.2)
            # The server is still alive; only the request was abandoned.
            self.assertTrue(client.connected)

        self.scenario(body)

    def test_disconnect_refuses_after_close(self) -> None:
        async def body(client: McpClient) -> None:
            await client.close()
            self.assertFalse(client.connected)
            with self.assertRaises(McpTransportError):
                await client.call_tool("echo", {"text": "hi"})

        self.scenario(body)

    def test_a_dead_server_is_a_transport_error_not_a_hang(self) -> None:
        async def scenario() -> None:
            async def spawn() -> asyncio.subprocess.Process:
                return await asyncio.create_subprocess_exec(
                    sys.executable, "-c", "pass",
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                )

            client = McpClient("dead", spawn=spawn, timeout_s=2.0)
            with self.assertRaises(McpTransportError):
                await client.connect()

        run(scenario())

    def test_pump_crash_surfaces_a_transport_error_to_a_waiting_call(self) -> None:
        # S9: an exception escaping the pump used to be swallowed, so a call in
        # flight could hang until its own timeout instead of failing at once.

        class _ExplodingReader:
            async def readline(self) -> bytes:
                raise RuntimeError("pipe exploded")

        async def scenario() -> None:
            from actionmesh.voiceos.mcp_client import _Pending

            async def _never() -> asyncio.subprocess.Process:
                raise AssertionError("spawn is never reached in this test")

            client = McpClient("exploding", spawn=_never)
            loop = asyncio.get_running_loop()
            waiter: asyncio.Future[dict[str, Any]] = loop.create_future()
            client._pending = {1: _Pending(waiter)}  # type: ignore[attr-defined]
            await client._pump(_ExplodingReader())  # type: ignore[arg-type]
            self.assertTrue(waiter.done(), "a waiting call must fail, not stay pending")
            with self.assertRaises(McpTransportError):
                waiter.result()

        run(scenario())


class TestRevocation(ClientCase):
    def test_revoke_is_terminal(self) -> None:
        async def body(client: McpClient) -> None:
            self.assertTrue(await client.list_tools())
            await client.revoke("operator disabled the server")
            self.assertTrue(client.revoked)
            self.assertFalse(client.connected)
            with self.assertRaises(McpRevoked):
                await client.call_tool("echo", {"text": "hi"})
            with self.assertRaises(McpRevoked):
                await client.list_tools()

        self.scenario(body)


def _execute(engine: ExecutionEngine, action: Action, grants: list[str], policy=None):
    builder = GraphBuilder("mcp")
    builder.action(action, node_id="a1")
    builder.end(depends_on=["a1"])
    context = PolicyContext(
        actor=Identity(id="user_1"),
        policy=policy or default_policy(),
        grants=[PermissionGrant(scope=s, max_risk=RiskLevel.HIGH) for s in grants],
    )
    return engine.execute(builder.build(), context)


class TestBridgeInsideThePipeline(unittest.TestCase):
    """A bridged tool runs only through registry -> policy -> executor -> provider."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="am-mcp-pipe-")
        self.state_dir = self._tmp.name

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def scenario(self, body: Callable[..., Awaitable[Any]]) -> Any:
        async def wrapped() -> Any:
            async def inner(client: McpClient) -> Any:
                tools = await client.list_tools()
                return await body(client, tools)

            return await with_client(self.state_dir, inner)

        return run(wrapped())

    def _install(
        self,
        client: McpClient,
        tools: list[Any],
        approvals: dict[str, McpToolApproval],
        *,
        observer=None,
    ) -> McpProvider:
        for definition in build_definitions(tools, approvals):
            self.registry.register(definition)
        index = {t.name: t for t in tools}
        bindings = {
            approval.action_name: McpBinding(
                action_name=approval.action_name, tool=index[approval.tool_name]
            )
            for approval in approvals.values()
        }
        return McpProvider(
            server_id="controlled", client=client, bindings=bindings, observer=observer
        )

    def _engine(self, provider: McpProvider) -> ExecutionEngine:
        # Real provider first, generic mock fallback last — the application's own
        # ordering, so a bridged action is never secretly simulated.
        return ExecutionEngine(
            self.registry,
            self.policy,
            [provider, *default_mock_providers()],
            verifier=VerificationEngine(),
        )

    def test_approved_tool_runs_through_the_pipeline(self) -> None:
        async def body(client: McpClient, tools: list[Any]) -> None:
            provider = self._install(
                client, tools,
                {"echo": McpToolApproval(
                    tool_name="echo", action_name="mcp.echo",
                    risk=RiskLevel.LOW, permissions=("device.project.read",),
                )},
            )
            engine = self._engine(provider)
            policy = policy_from_rules([{"action": "mcp.echo", "decision": "allow"}])
            result = await _execute(
                engine, Action(type="mcp.echo", provider=PROVIDER, parameters={"text": "hi"}),
                ["device.project.read"], policy=policy,
            )
            # LOW + allowed, but no observer -> executed, unconfirmed (REQUIRES_USER),
            # never reported as success. That is the honest C6 outcome.
            self.assertIs(result.state, ActionState.REQUIRES_USER)
            node = result.nodes["a1"]
            self.assertEqual(node.provider, PROVIDER)
            self.assertFalse(node.simulated)
            self.assertEqual(node.result.get("mcp_tool"), "echo")

        self._fresh_registry()
        self.scenario(body)

    def test_verified_tool_with_observer_reaches_success(self) -> None:
        state_dir = self.state_dir

        def observer(action: Action) -> dict | None:
            # Independent re-read of the log the server wrote, not its claim.
            target = Path(state_dir) / "log.txt"
            if not target.exists():
                return None
            return {
                "action_type": action.type,
                "idempotency_key": action.idempotency_key,
                "parameters": {"line": action.parameters.get("line")},
                "state": {"appended": True},
            }

        async def body(client: McpClient, tools: list[Any]) -> None:
            provider = self._install(
                client, tools,
                {"append_line": McpToolApproval(
                    tool_name="append_line", action_name="mcp.append",
                    risk=RiskLevel.LOW, permissions=("file.write",),
                )},
                observer=observer,
            )
            engine = self._engine(provider)
            engine.verifier.register("mcp.append", "observed_state")
            policy = policy_from_rules([{"action": "mcp.append", "decision": "allow"}])
            result = await _execute(
                engine, Action(type="mcp.append", provider=PROVIDER, parameters={"line": "hi"}),
                ["file.write"], policy=policy,
            )
            self.assertIs(result.state, ActionState.SUCCESS)
            self.assertTrue(result.nodes["a1"].verified)

        self._fresh_registry()
        self.scenario(body)
        self.assertEqual((Path(self.state_dir) / "log.txt").read_text(encoding="utf-8"), "hi\n")

    def test_discovered_but_unapproved_tool_is_denied(self) -> None:
        # `append_line` was discovered but is NOT approved, so it was never registered.
        async def body(client: McpClient, tools: list[Any]) -> None:
            provider = self._install(client, tools, {})  # register nothing
            engine = self._engine(provider)
            policy = policy_from_rules([{"action": "*", "decision": "allow"}])
            result = await _execute(
                engine, Action(type="mcp.append", provider=PROVIDER, parameters={"line": "x"}),
                ["file.write"], policy=policy,
            )
            self.assertIs(result.state, ActionState.DENIED)

        self._fresh_registry()
        self.scenario(body)
        self.assertFalse((Path(self.state_dir) / "log.txt").exists())

    def test_unapproved_tool_is_not_supported_by_the_provider(self) -> None:
        async def body(client: McpClient, tools: list[Any]) -> None:
            provider = self._install(client, tools, {})
            self.assertFalse(provider.supports(Action(type="mcp.append", parameters={})))
            with self.assertRaises(ProviderError):
                await provider.execute(Action(type="mcp.append", parameters={}))

        self._fresh_registry()
        self.scenario(body)

    def test_high_risk_tool_requires_approval(self) -> None:
        async def body(client: McpClient, tools: list[Any]) -> None:
            provider = self._install(
                client, tools,
                {"append_line": McpToolApproval(
                    tool_name="append_line", action_name="mcp.append",
                    risk=RiskLevel.HIGH, permissions=("file.write",),
                )},
            )
            engine = self._engine(provider)
            policy = policy_from_rules([{"action": "mcp.append", "decision": "allow"}])
            result = await _execute(
                engine, Action(type="mcp.append", provider=PROVIDER, parameters={"line": "x"}),
                ["file.write"], policy=policy,
            )
            self.assertIs(result.state, ActionState.WAITING_PERMISSION)

        self._fresh_registry()
        self.scenario(body)
        self.assertFalse((Path(self.state_dir) / "log.txt").exists())

    def test_missing_consent_denies_before_the_provider(self) -> None:
        async def body(client: McpClient, tools: list[Any]) -> None:
            provider = self._install(
                client, tools,
                {"echo": McpToolApproval(
                    tool_name="echo", action_name="mcp.echo",
                    risk=RiskLevel.LOW, permissions=("device.project.read",),
                )},
            )
            engine = self._engine(provider)
            policy = policy_from_rules([{"action": "mcp.echo", "decision": "allow"}])
            result = await _execute(
                engine, Action(type="mcp.echo", provider=PROVIDER, parameters={"text": "hi"}),
                [], policy=policy,
            )
            self.assertIs(result.state, ActionState.DENIED)

        self._fresh_registry()
        self.scenario(body)

    def _fresh_registry(self) -> None:
        self.registry = ActionRegistry.with_seeds()
        self.policy = PolicyEngine()


class TestApprovalValidation(unittest.TestCase):
    def test_wildcard_or_empty_permission_is_refused(self) -> None:
        for bad in (("*",), ("file.*",), ("",)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                McpToolApproval(
                    tool_name="t", action_name="mcp.t", risk=RiskLevel.LOW, permissions=bad
                ).validate()

    def test_unknown_tool_in_approval_is_ignored(self) -> None:
        approval = McpToolApproval(
            tool_name="nope", action_name="mcp.nope", risk=RiskLevel.LOW,
            permissions=("file.read",),
        )
        self.assertEqual(build_definitions([], {"nope": approval}), [])

    def test_schema_built_from_discovery(self) -> None:
        async def body(client: McpClient) -> None:
            listed = await client.list_tools()
            defs = build_definitions(
                listed,
                {"echo": McpToolApproval(
                    tool_name="echo", action_name="mcp.echo",
                    risk=RiskLevel.LOW, permissions=("file.read",),
                )},
            )
            self.assertEqual(len(defs), 1)
            self.assertEqual(defs[0].name, "mcp.echo")
            self.assertEqual(defs[0].input_schema["required"], ["text"])
            self.assertEqual(defs[0].provider, PROVIDER)

        with tempfile.TemporaryDirectory(prefix="am-mcp-s2-") as state_dir:
            run(with_client(state_dir, body))


if __name__ == "__main__":
    unittest.main()
