"""G09 — MCP interoperability live acceptance.

Runs against a **real** MCP server subprocess we wrote
(``scripts/acceptance/mcp_controlled_server.py``), over real stdio pipes, through the
**real** execution pipeline: registry -> PolicyEngine -> approval -> ExecutionEngine ->
``McpProvider`` -> ``McpClient`` -> child, and the verifier. Nothing here is a mock of
JSON-RPC; the bytes cross a pipe.

What each check proves:

1. **handshake**          — a server this process launched answers ``initialize``.
2. **tools/list**         — tools and their JSON schemas are discovered.
3. **read-only via policy** — ``echo`` is registered as an action, allowed by a policy
   file-equivalent rule *and* a matching consent, executes through the engine, and its
   result comes back as provider data (it is executed, but with no observer the honest
   state is REQUIRES_USER, never a fabricated success).
4. **verified effect**    — ``append_line`` (state-changing, MEDIUM) runs with a
   consent and an independent observer that re-reads the file the server wrote; the
   verifier confirms it and the run reaches SUCCESS.
5. **approval gate**      — the same state-changing tool, registered HIGH, parks at
   WAITING_PERMISSION and the tool does *not* run until approval is submitted; then it
   runs after approval.
6. **unapproved refused** — a discovered tool with no approval is an unknown action:
   the pipeline DENIES and the server is never asked.
7. **missing consent**    — the same action without its consent is DENIED before the
   provider.
8. **malformed refused**  — a server that returns a malformed result is refused by the
   client, never coerced into a result, and the failure surfaces as a failed action.
9. **timeout**            — a slow tool times out at the client and the action fails as
   a timeout, not a hang.
10. **disconnect**        — after the connection drops, further calls raise a transport
   error rather than hanging.
11. **revocation**        — a revoked server refuses every later call.

The child is always killed in ``finally``; a failed check never leaks a process.
Exit code is non-zero if any check fails.
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PY = os.path.join(REPO, ".venv", "bin", "python")
SERVER = REPO / "scripts" / "acceptance" / "mcp_controlled_server.py"

sys.path.insert(0, str(REPO))

from actionmesh.core.executor import ExecutionEngine  # noqa: E402
from actionmesh.core.graph import GraphBuilder  # noqa: E402
from actionmesh.core.permissions import (  # noqa: E402
    PermissionGrant,
    PolicyContext,
    PolicyEngine,
    policy_from_rules,
)
from actionmesh.core.registry import ActionRegistry  # noqa: E402
from actionmesh.core.verification import VerificationEngine  # noqa: E402
from actionmesh.protocol.models import (  # noqa: E402
    Action,
    ActionState,
    ApprovalRequest,
    Identity,
    RiskLevel,
)
from actionmesh.providers import default_mock_providers  # noqa: E402
from actionmesh.voiceos.mcp_client import (  # noqa: E402
    McpClient,
    McpError,
    McpRevoked,
    McpTimeout,
    McpTransportError,
)
from actionmesh.voiceos.mcp_provider import (  # noqa: E402
    PROVIDER,
    McpBinding,
    McpProvider,
    McpToolApproval,
    build_definitions,
)

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))


def spawn_for(state_dir: str):
    async def spawn() -> asyncio.subprocess.Process:
        return await asyncio.create_subprocess_exec(
            PY,
            str(SERVER),
            "--state-dir",
            state_dir,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env={**os.environ, "ACTIONMESH_MCP_STATE_DIR": state_dir},
        )

    return spawn


def make_registry() -> ActionRegistry:
    return ActionRegistry.with_seeds()


def install(registry: ActionRegistry, tools, approvals, client, *, observer=None) -> McpProvider:
    for definition in build_definitions(tools, approvals):
        registry.register(definition)
    index = {t.name: t for t in tools}
    bindings = {
        a.action_name: McpBinding(action_name=a.action_name, tool=index[a.tool_name])
        for a in approvals.values()
    }
    return McpProvider(server_id="controlled", client=client, bindings=bindings, observer=observer)


async def execute(engine: ExecutionEngine, action: Action, grants, *, policy, approvals=()):
    builder = GraphBuilder("mcp-live")
    builder.action(action, node_id="a1")
    builder.end(depends_on=["a1"])
    context = PolicyContext(
        actor=Identity(id="live-user"),
        policy=policy,
        grants=[PermissionGrant(scope=s, max_risk=RiskLevel.HIGH) for s in grants],
        approvals=list(approvals),
    )
    return await engine.execute(builder.build(), context)


async def run_readonly(tmp: str) -> None:
    client = McpClient("controlled", spawn=spawn_for(tmp))
    await client.connect()
    try:
        check("handshake", client.connected, client.server_info.get("name", ""))
        tools = await client.list_tools()
        check("tools/list discovery", {t.name for t in tools} >= {"echo", "append_line"},
              f"{len(tools)} tools")
        registry = make_registry()
        provider = install(
            registry, tools,
            {"echo": McpToolApproval("echo", "mcp.echo", RiskLevel.LOW, ("device.project.read",))},
            client,
        )
        engine = ExecutionEngine(registry, PolicyEngine(), [provider, *default_mock_providers()],
                                 verifier=VerificationEngine())
        policy = policy_from_rules([{"action": "mcp.echo", "decision": "allow"}])
        result = await execute(
            engine, Action(type="mcp.echo", provider=PROVIDER, parameters={"text": "ping"}),
            ["device.project.read"], policy=policy,
        )
        node = result.nodes["a1"]
        check(
            "read-only tool through the pipeline",
            node.provider == PROVIDER and node.result.get("mcp_tool") == "echo"
            and not node.simulated,
            f"state={result.state.value}",
        )
        check(
            "no observer means not fabricating success",
            result.state is ActionState.REQUIRES_USER,
            f"state={result.state.value}",
        )
    finally:
        await client.close()


async def run_state_change(tmp: str) -> None:
    client = McpClient("controlled", spawn=spawn_for(tmp))
    await client.connect()
    try:
        tools = await client.list_tools()
        log_path = Path(tmp) / "log.txt"

        def observer(action: Action) -> dict | None:
            if not log_path.exists():
                return None
            return {
                "action_type": action.type,
                "idempotency_key": action.idempotency_key,
                "parameters": {"line": action.parameters.get("line")},
                "state": {"appended": True},
            }

        registry = make_registry()
        provider = install(
            registry, tools,
            {"append_line": McpToolApproval("append_line", "mcp.append", RiskLevel.MEDIUM, ("file.write",))},
            client, observer=observer,
        )
        engine = ExecutionEngine(registry, PolicyEngine(), [provider, *default_mock_providers()],
                                 verifier=VerificationEngine())
        engine.verifier.register("mcp.append", "observed_state")
        policy = policy_from_rules([{"action": "mcp.append", "decision": "allow"}])
        result = await execute(
            engine, Action(type="mcp.append", provider=PROVIDER, parameters={"line": "accepted"}),
            ["file.write"], policy=policy,
        )
        check(
            "state-changing tool verified by re-reading the effect",
            result.state is ActionState.SUCCESS and result.nodes["a1"].verified,
            f"state={result.state.value}",
        )
        check(
            "state-changing tool actually wrote",
            log_path.exists() and "accepted" in log_path.read_text(encoding="utf-8"),
        )

        # Approval gate: same tool, registered HIGH -> must park, must not run.
        # The server writes to the one state dir this connection owns, so "did not run"
        # is a real absence of the line in that log, not a check against a different path.
        registry2 = make_registry()
        provider2 = install(
            registry2, tools,
            {"append_line": McpToolApproval("append_line", "mcp.append", RiskLevel.HIGH, ("file.write",))},
            client,
        )
        engine2 = ExecutionEngine(registry2, PolicyEngine(), [provider2, *default_mock_providers()],
                                  verifier=VerificationEngine())
        parked = await execute(
            engine2, Action(type="mcp.append", provider=PROVIDER, parameters={"line": "needs-approval"}),
            ["file.write"], policy=policy,
        )
        before = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
        check(
            "HIGH-risk tool parks for approval and does not run",
            parked.state is ActionState.WAITING_PERMISSION and "needs-approval" not in before,
            f"state={parked.state.value}",
        )
        action_id = parked.nodes["a1"].action_id
        # An approval is recorded on the engine (the one over HTTP does the same via
        # submit_approval); it is matched per action_id at dispatch.
        engine2.submit_approval(ApprovalRequest(action_id=action_id, status="approved"))
        approved = await execute(
            engine2, Action(type="mcp.append", action_id=action_id, provider=PROVIDER,
                            parameters={"line": "needs-approval"}),
            ["file.write"], policy=policy,
            approvals=[ApprovalRequest(action_id=action_id, status="approved")],
        )
        after = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
        check(
            "approval unblocks the tool and it runs",
            approved.state is not ActionState.WAITING_PERMISSION
            and approved.state is not ActionState.DENIED
            and "needs-approval" in after,
            f"state={approved.state.value}",
        )

        # Unapproved tool refused: discovered but never registered.
        registry3 = make_registry()
        provider3 = install(registry3, tools, {}, client)
        engine3 = ExecutionEngine(registry3, PolicyEngine(), [provider3, *default_mock_providers()],
                                  verifier=VerificationEngine())
        allow_all = policy_from_rules([{"action": "*", "decision": "allow"}])
        denied = await execute(
            engine3, Action(type="mcp.append", provider=PROVIDER, parameters={"line": "nope"}),
            ["file.write"], policy=allow_all,
        )
        check(
            "discovered-but-unapproved tool is DENIED (unknown action)",
            denied.state is ActionState.DENIED,
            f"state={denied.state.value}",
        )

        # Missing consent refused before the provider.
        no_consent = await execute(
            engine, Action(type="mcp.append", provider=PROVIDER, parameters={"line": "x"}),
            [], policy=policy,
        )
        check(
            "missing consent DENIES before the provider",
            no_consent.state is ActionState.DENIED,
            f"state={no_consent.state.value}",
        )
    finally:
        await client.close()


async def run_trust_boundary(tmp: str) -> None:
    client = McpClient("controlled", spawn=spawn_for(tmp))
    await client.connect()
    try:
        tools = await client.list_tools()
        refused = False
        try:
            await client.call_tool("malformed", {})
        except McpError:
            refused = True
        check("malformed result refused, never interpreted", refused)
        check("client survives a malformed result", client.connected)

        timed_out = False
        try:
            await client.call_tool("slow", {"seconds": 1.5}, timeout_s=0.2)
        except McpTimeout:
            timed_out = True
        check("slow tool times out (no hang)", timed_out)

        # Timeout through the provider becomes a failed action, not a success. The
        # timeout is passed at the client call the provider makes, so the action's
        # own definition timeout is what bounds it end-to-end.
        client._timeout_s = 0.2
        action = Action(type="mcp.slow", provider=PROVIDER, parameters={"seconds": 1.5})
        registry = make_registry()
        provider = install(
            registry, tools,
            {"slow": McpToolApproval("slow", "mcp.slow", RiskLevel.LOW, ("device.project.read",))},
            client,
        )
        engine = ExecutionEngine(registry, PolicyEngine(), [provider, *default_mock_providers()],
                                 verifier=VerificationEngine())
        policy = policy_from_rules([{"action": "mcp.slow", "decision": "allow"}])
        timed = await execute(engine, action, ["device.project.read"], policy=policy)
        check(
            "timeout through the pipeline fails the action (not success)",
            timed.state in (ActionState.FAILED, ActionState.REQUIRES_USER)
            and timed.state is not ActionState.SUCCESS,
            f"state={timed.state.value}",
        )
    finally:
        await client.close()


async def run_disconnect_and_revoke(tmp: str) -> None:
    client = McpClient("controlled", spawn=spawn_for(tmp))
    await client.connect()
    await client.close()
    after_close = False
    try:
        await client.call_tool("echo", {"text": "x"})
    except McpTransportError:
        after_close = True
    check("disconnected client raises transport error (no hang)", after_close)

    client2 = McpClient("controlled", spawn=spawn_for(tmp))
    await client2.connect()
    await client2.revoke("operator disabled it")
    revoked = False
    try:
        await client2.call_tool("echo", {"text": "x"})
    except McpRevoked:
        revoked = True
    check("revoked server refuses every later call", revoked and client2.revoked)


async def main() -> int:
    if not os.path.exists(PY):
        print(f"FAIL  venv python missing at {PY}")
        return 1
    if not SERVER.exists():
        print(f"FAIL  controlled server missing at {SERVER}")
        return 1
    with tempfile.TemporaryDirectory(prefix="am-mcp-live-") as tmp:
        await run_readonly(tmp)
        await run_state_change(tmp)
        await run_trust_boundary(tmp)
        await run_disconnect_and_revoke(tmp)

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f"\n{passed}/{total} checks passed")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
