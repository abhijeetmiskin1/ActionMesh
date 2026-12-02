"""G09 product wiring — MCP servers registered and reachable through the app.

These drive a *real* backend (``create_app``) and a *real* stdio MCP server (the
controlled server in ``scripts/acceptance/mcp_controlled_server.py``) over real pipes.
Nothing stubs JSON-RPC or the pipeline. The four properties pinned here are the ones
that make "wired in" mean "wired into the ONE pipeline", not "wired around it":

* registration validates the launch command against the laptop's command boundary;
* an approval registers a definition whose risk and permissions are the *operator's*,
  never the server's;
* a discovered-but-unapproved tool is an unknown action the registry rejects — the
  server is never even asked;
* disabling a server stops dispatch.

A tool that is approved still has to travel registry -> PolicyEngine -> consents ->
approval -> executor -> McpProvider. The approval is what makes it *runnable at all*;
it is not what makes it *allowed*.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from actionmesh.api import create_app
from actionmesh.protocol.models import RiskLevel

REPO = Path(__file__).resolve().parents[2]
SERVER = REPO / "scripts" / "acceptance" / "mcp_controlled_server.py"
LOCAL = ("127.0.0.1", 45123)


def _app_env(workspace: str) -> dict[str, str]:
    return {
        "ACTIONMESH_AGENT": "1",
        "ACTIONMESH_WORKSPACE_ROOT": workspace,
        "ACTIONMESH_DEVICE_ID": "laptop-mcp-test",
    }


class McpProductCase(unittest.TestCase):
    """One app + workspace per test; the controlled server is launched via the routes."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="am-mcp-product-")
        self.workspace = self._tmp.name
        self._saved = {k: os.environ.get(k) for k in _app_env(self.workspace)}
        os.environ.update(_app_env(self.workspace))
        self.app = create_app()
        # One portal event loop for every request, so the MCP client's background read
        # task (bound to the loop that connected it) stays alive across requests — the
        # same single-loop condition a real uvicorn process runs under.
        self._client_ctx = TestClient(self.app, client=LOCAL)
        self.client = self._client_ctx.__enter__()

    def tearDown(self) -> None:
        self._client_ctx.__exit__(None, None, None)
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._tmp.cleanup()

    def _register(self, *, arguments: list[str] | None = None) -> dict[str, Any]:
        body = {
            "command": "python3",
            "arguments": arguments
            if arguments is not None
            else [str(SERVER), "--state-dir", self.workspace],
            "working_directory": self.workspace,
        }
        response = self.client.post("/voiceos/mcp/servers", json=body)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["server"]

    def _enable(self, server_id: str) -> dict[str, Any]:
        response = self.client.post(f"/voiceos/mcp/servers/{server_id}/enable")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["server"]

    def _discover(self, server_id: str) -> list[dict[str, Any]]:
        response = self.client.get(f"/voiceos/mcp/servers/{server_id}/tools")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["tools"]

    def _approve(
        self, server_id: str, tool: str, *, action_name: str, risk: str, permissions: list[str]
    ) -> dict[str, Any]:
        response = self.client.post(
            f"/voiceos/mcp/servers/{server_id}/tools/{tool}/approve",
            json={"action_name": action_name, "risk": risk, "permissions": permissions},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["approval"]

    @staticmethod
    def _graph(action_type: str, parameters: dict[str, Any] | None = None) -> dict[str, Any]:
        return {
            "nodes": [
                {"node_id": "a1", "action": {"type": action_type, "parameters": parameters or {}}},
                {"node_id": "end", "node_type": "end", "depends_on": ["a1"]},
            ]
        }


class TestRegisterValidation(McpProductCase):
    def test_register_stores_a_disabled_server_for_an_allowed_command(self) -> None:
        server = self._register()
        self.assertFalse(server["enabled"])
        self.assertEqual(server["command"], "python3")

    def test_register_refuses_a_disallowed_command(self) -> None:
        response = self.client.post(
            "/voiceos/mcp/servers",
            json={"command": "rm", "arguments": ["-rf", "/"], "working_directory": self.workspace},
        )
        self.assertEqual(response.status_code, 422, response.text)

    def test_register_refuses_an_argument_string(self) -> None:
        response = self.client.post(
            "/voiceos/mcp/servers",
            json={"command": "python3", "arguments": "scripts/x.py", "working_directory": self.workspace},
        )
        self.assertEqual(response.status_code, 400, response.text)


class TestApprovalDefinesTheContract(McpProductCase):
    def test_approved_tool_is_a_definition_with_the_operators_risk(self) -> None:
        server = self._register()
        self._enable(server["server_id"])
        tools = {t["name"]: t for t in self._discover(server["server_id"])}
        self.assertIn("append_line", tools)
        # The operator names HIGH even though the server marks the tool readOnlyHint=False.
        approval = self._approve(
            server["server_id"], "append_line",
            action_name="mcp.append", risk="high", permissions=["file.write"],
        )
        self.assertEqual(approval["risk"], "high")
        definition = self.app.state.engine.registry.get("mcp.append")
        self.assertIs(definition.risk_level, RiskLevel.HIGH)
        self.assertEqual(definition.permissions, ["file.write"])

    def test_permissions_must_be_concrete_catalog_scopes(self) -> None:
        server = self._register()
        self._enable(server["server_id"])
        for bad in (["*"], ["not.a.scope"], ["file.*"]):
            with self.subTest(scope=bad):
                response = self.client.post(
                    f"/voiceos/mcp/servers/{server['server_id']}/tools/append_line/approve",
                    json={"action_name": "mcp.append", "risk": "low", "permissions": bad},
                )
                self.assertEqual(response.status_code, 422, response.text)

    def test_approving_an_unknown_tool_is_refused(self) -> None:
        server = self._register()
        self._enable(server["server_id"])
        response = self.client.post(
            f"/voiceos/mcp/servers/{server['server_id']}/tools/nope/approve",
            json={"action_name": "mcp.nope", "risk": "low", "permissions": ["device.project.read"]},
        )
        self.assertEqual(response.status_code, 422, response.text)


class TestUnapprovedAndDisabled(McpProductCase):
    def test_unapproved_tool_is_an_unknown_action(self) -> None:
        # No approval: the server may be discovered, but no definition is registered, so
        # the pipeline denies the request as an unknown action before any provider runs.
        response = self.client.post(
            "/execute", json={"graph": self._graph("mcp.echo", {"text": "x"})}
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["state"], "denied", body)

    def test_disable_stops_dispatch(self) -> None:
        server = self._register()
        self._enable(server["server_id"])
        self._approve(
            server["server_id"], "echo",
            action_name="mcp.echo", risk="low", permissions=["device.project.read"],
        )
        response = self.client.post(f"/voiceos/mcp/servers/{server['server_id']}/disable")
        self.assertEqual(response.status_code, 200, response.text)
        # The provider stays on the engine but is disabled: it still claims the action
        # (so the mock fallback cannot simulate it) and refuses to execute.
        mcp_providers = [
            p for p in self.app.state.engine.providers
            if getattr(p, "name", "") == "mcp"
        ]
        self.assertTrue(mcp_providers)
        self.assertTrue(all(p.disabled for p in mcp_providers))
        self.assertIn("mcp.echo", mcp_providers[0].bindings)

        async def _attempt() -> Exception | None:
            from actionmesh.protocol.models import Action

            try:
                await mcp_providers[0].execute(Action(type="mcp.echo", provider="mcp"))
            except Exception as exc:
                return exc
            return None

        import asyncio

        refused = asyncio.run(_attempt())
        self.assertIsNotNone(refused)
        self.assertIn("disabled", str(refused))

    def test_a_changed_tool_contract_leaves_the_approval_stale(self) -> None:
        from actionmesh.voiceos.mcp_store import McpApprovalRecord

        server = self._register()
        self._enable(server["server_id"])
        self._approve(
            server["server_id"], "echo",
            action_name="mcp.echo", risk="low", permissions=["device.project.read"],
        )
        # Simulate the operator having approved a *different* contract for `echo`: the
        # stored fingerprint no longer matches what the server advertises now.
        self.app.state.mcp_store.save_approval(
            McpApprovalRecord(
                server_id=server["server_id"],
                tool_name="echo",
                action_name="mcp.echo",
                risk="low",
                permissions=("device.project.read",),
                fingerprint="stale-fingerprint",
                approved_at=1.0,
            )
        )
        # Re-enable: the stale approval must not bind, so the tool is no longer servable.
        self._enable(server["server_id"])
        view = {t["name"]: t for t in self._discover(server["server_id"])}
        self.assertFalse(view["echo"]["approved"])
        self.assertTrue(view["echo"]["stale"])
        live = self.app.state.mcp_manager._live[server["server_id"]]
        self.assertNotIn("mcp.echo", live.provider.bindings)

    def test_tool_fingerprint_changes_with_the_schema(self) -> None:
        from actionmesh.voiceos.mcp_store import tool_fingerprint

        a = tool_fingerprint("echo", {"type": "object", "properties": {"text": {"type": "string"}}})
        b = tool_fingerprint("echo", {"type": "object", "properties": {"msg": {"type": "string"}}})
        self.assertNotEqual(a, b)
        self.assertEqual(a, tool_fingerprint("echo", {"properties": {"text": {"type": "string"}}, "type": "object"}))

    def test_approving_on_a_disabled_server_does_not_reactivate_it(self) -> None:
        server = self._register()
        # Never enabled: discovery happens (an on-demand connection), but approving must
        # not install a live provider for a server the operator left disabled.
        approval = self._approve(
            server["server_id"], "echo",
            action_name="mcp.echo", risk="low", permissions=["device.project.read"],
        )
        self.assertEqual(approval["action_name"], "mcp.echo")
        live_providers = [
            p for p in self.app.state.engine.providers
            if getattr(p, "name", "") == "mcp" and not p.disabled
        ]
        self.assertEqual(live_providers, [], "a disabled server must not be dispatchable")


if __name__ == "__main__":
    unittest.main()
