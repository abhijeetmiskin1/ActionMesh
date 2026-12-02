"""G09 product wiring — MCP reachable through the *real* running product.

Unlike ``mcp_live.py`` (which builds its own registry/engine in-process), this boots
the actual uvicorn backend and drives MCP entirely over its HTTP surface: register a
server, discover its tools, approve a bounded tool mapping, and execute it through the
real ``/execute`` path under the standing policy and the approval gate. Nothing is a
fixture; the bytes cross a real pipe to a real child, and the effect is read back off
disk.

Each check proves one property of the wiring:

1. **register**          — a server is validated against the command boundary and stored
                           disabled; a refused command is refused.
2. **discover**          — its tools are discovered over a real stdio connection.
3. **approve**           — an operator maps a tool to an action with the operator's own
                           risk and a concrete catalog scope.
4. **execute (allowed)** — the approved read-only tool runs through ``/execute``; the
                           result names the provider ``mcp`` and is not simulated.
5. **denied (no consent)** — the same tool without a matching consent is DENIED before
                           the provider, exactly as any other capability would be.
6. **HIGH parks**        — a state-changing tool registered HIGH parks at
                           ``waiting_permission`` and the effect does **not** happen
                           until a human approves it on ``/approvals``.
7. **approved effect**   — after approval the tool runs and the controlled server's log
                           on disk actually gains the line (read back).
8. **unapproved refused** — a discovered tool with no approval is an unknown action.
9. **disabled stops**    — a disabled server leaves no live provider and a later
                           invocation is refused.
10. **stale approval**   — a second server exposing a different schema for the same
                           tool name is *not* authorized by the first server's approval.

Exit code is nonzero on any failure. The backend and every child are cleaned up; the
MCP children are also found by their working directory and killed. The user's profile
is never touched: everything runs in a temporary directory.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import suppress
from pathlib import Path

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PY = os.path.join(REPO, ".venv", "bin", "python")
SERVER = os.path.join(REPO, "scripts", "acceptance", "mcp_controlled_server.py")

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def call(port: int, method: str, path: str, body: object = None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
    request.add_header("content-type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except ValueError:
            return exc.code, {}


def wait_ready(port: int, *, timeout_s: float = 60.0) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            status, _ = call(port, "GET", "/ready")
            if status == 200:
                return True
        except Exception:
            pass
        time.sleep(0.25)
    return False


def graph(action_type: str, parameters: dict | None = None) -> dict:
    return {
        "nodes": [
            {"node_id": "a1", "action": {"type": action_type, "parameters": parameters or {}}},
            {"node_id": "end", "node_type": "end", "depends_on": ["a1"]},
        ]
    }


def profile(workdir: str, workspace: str) -> dict[str, str]:
    data = os.path.join(workdir, "data")
    os.makedirs(data, exist_ok=True)
    policy_path = os.path.join(workdir, "policy.json")
    with open(policy_path, "w", encoding="utf-8") as handle:
        # Allow only the two actions this script expects to run. A permissive standing
        # policy would hide the "no consent denies" check; a deny-by-default one with
        # these two rules is exactly what a deployment would configure.
        json.dump(
            {
                "default_decision": "deny",
                "rules": [
                    {"action": "mcp.echo", "decision": "allow"},
                    {"action": "mcp.append", "decision": "allow"},
                ],
            },
            handle,
        )
    return {
        **os.environ,
        "ACTIONMESH_AGENT": "1",
        "ACTIONMESH_WORKSPACE_ROOT": workspace,
        "ACTIONMESH_DEVICE_ID": "laptop-mcp-live",
        "ACTIONMESH_AUDIT_DB": os.path.join(data, "audit.db"),
        "ACTIONMESH_DATABASE_URL": "sqlite:///" + os.path.join(data, "executions.db"),
        "ACTIONMESH_POLICY_FILE": policy_path,
        "PYTHONPATH": REPO,
    }


def kill_children(workspace: str) -> None:
    """Kill any controlled-server child still holding this workspace as its cwd."""
    try:
        listing = subprocess.run(
            ["ps", "-axo", "pid=,command="], capture_output=True, text=True, timeout=10
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return
    for line in listing.splitlines():
        if workspace in line and "mcp_controlled_server.py" in line:
            pid = line.strip().split(maxsplit=1)[0]
            with suppress(ValueError, ProcessLookupError, PermissionError):
                os.kill(int(pid), signal.SIGKILL)


def main() -> int:
    work = tempfile.mkdtemp(prefix="am-mcp-product-live-")
    workspace = os.path.join(work, "workspace")
    # The second server's working directory must live under the configured workspace
    # root, exactly as any command's directory must be contained by the boundary.
    other_workspace = os.path.join(workspace, "second")
    os.makedirs(workspace, exist_ok=True)
    os.makedirs(other_workspace, exist_ok=True)
    log_one = os.path.join(workspace, "log.txt")

    port = free_port()
    env = profile(work, workspace)
    server = subprocess.Popen(
        [PY, "-m", "uvicorn", "actionmesh.api:app", "--host", "127.0.0.1", "--port", str(port)],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=REPO,
    )
    try:
        if not wait_ready(port):
            print("FAIL  backend never became ready")
            return 1

        # 1. register + validation
        status, body = call(
            port, "POST", "/voiceos/mcp/servers",
            {"command": "python3", "arguments": [SERVER, "--state-dir", workspace],
             "working_directory": workspace},
        )
        server_id = body.get("server", {}).get("server_id", "")
        check("register a controlled server (stored disabled)",
              status == 200 and server_id and not body["server"]["enabled"],
              f"status={status}")
        status, _ = call(
            port, "POST", "/voiceos/mcp/servers",
            {"command": "rm", "arguments": ["-rf", "/"], "working_directory": workspace},
        )
        check("a disallowed command is refused", status == 422, f"status={status}")

        # 2. enable + discover
        status, _ = call(port, "POST", f"/voiceos/mcp/servers/{server_id}/enable")
        check("enable launches the server", status == 200, f"status={status}")
        status, body = call(port, "GET", f"/voiceos/mcp/servers/{server_id}/tools")
        tools = {t["name"]: t for t in body.get("tools", [])}
        check("discover the server's tools", status == 200 and {"echo", "append_line", "slow"} <= set(tools),
              f"{len(tools)} tools")

        # 3. approve
        status, body = call(
            port, "POST", f"/voiceos/mcp/servers/{server_id}/tools/echo/approve",
            {"action_name": "mcp.echo", "risk": "low", "permissions": ["device.project.read"]},
        )
        check("approve echo with the operator's risk/scope",
              status == 200 and body["approval"]["risk"] == "low",
              f"status={status}")

        # Also approve the state-changing tool as HIGH.
        status, _ = call(
            port, "POST", f"/voiceos/mcp/servers/{server_id}/tools/append_line/approve",
            {"action_name": "mcp.append", "risk": "high", "permissions": ["file.write"]},
        )
        check("approve append_line as HIGH", status == 200, f"status={status}")

        # 4. execute allowed (LOW tool, MEDIUM effective risk) needs a consent covering
        # MEDIUM. Risk is max(action, definition); a request never lowers it.
        call(port, "POST", "/consents",
             {"scope": "device.project.read", "actor_id": "mcp-live-actor", "max_risk": "medium"})
        status, body = call(port, "POST", "/execute",
                            {"graph": graph("mcp.echo", {"text": "hello"}),
                             "actor": {"id": "mcp-live-actor"}})
        node = body.get("nodes", {}).get("a1", {})
        check("approved read-only tool runs through /execute",
              status == 200 and node.get("provider") == "mcp" and not node.get("simulated"),
              f"state={body.get('state')} provider={node.get('provider')}")

        # 5. no consent -> denied before the provider.
        status, body = call(port, "POST", "/execute",
                            {"graph": graph("mcp.echo", {"text": "x"}),
                             "actor": {"id": "nobody"}})
        check("missing consent DENIES before the provider",
              status == 200 and body.get("state") == "denied",
              f"state={body.get('state')}")

        # 6. HIGH parks and does not run until approved.
        call(port, "POST", "/consents",
             {"scope": "file.write", "actor_id": "mcp-live-actor", "max_risk": "high"})
        status, body = call(port, "POST", "/execute",
                            {"graph": graph("mcp.append", {"line": "needs-approval"}),
                             "actor": {"id": "mcp-live-actor"}})
        parked = body.get("state") == "waiting_permission"
        before = Path(log_one).read_text(encoding="utf-8") if os.path.exists(log_one) else ""
        check("HIGH-risk tool parks and does not run",
              parked and "needs-approval" not in before, f"state={body.get('state')}")

        # 7. approve the parked action; it runs and the effect is on disk.
        action_id = body.get("nodes", {}).get("a1", {}).get("action_id", "")
        execution_id = body.get("execution_id", "")
        status, _ = call(port, "POST", "/approvals",
                         {"action_id": action_id, "status": "approved",
                          "execution_id": execution_id})
        after = Path(log_one).read_text(encoding="utf-8") if os.path.exists(log_one) else ""
        check("approval unblocks the tool and it writes to disk",
              "needs-approval" in after,
              f"status={status}")

        # 8. unapproved tool is an unknown action.
        status, body = call(port, "POST", "/execute",
                            {"graph": graph("mcp.slow", {"seconds": 0.1}),
                             "actor": {"id": "mcp-live-actor"}})
        check("discovered-but-unapproved tool is DENIED (unknown action)",
              status == 200 and body.get("state") == "denied", f"state={body.get('state')}")

        # 9. disable stops dispatch.
        call(port, "POST", f"/voiceos/mcp/servers/{server_id}/disable")
        status, body = call(port, "GET", "/voiceos/mcp/servers")
        row = next((s for s in body.get("servers", []) if s.get("server_id") == server_id), {})
        status, body = call(port, "POST", "/execute",
                            {"graph": graph("mcp.echo", {"text": "after-disable"}),
                             "actor": {"id": "mcp-live-actor"}})
        check("disabled server stops dispatch",
              not row.get("connected") and body.get("state") in {"denied", "failed"},
              f"connected={row.get('connected')} state={body.get('state')}")

        # 10. cross-server isolation + contract fingerprint. A second server advertising a
        # tool of the same name must start unapproved: approvals are keyed by
        # (server_id, tool), so the first server's approval never authorizes the second.
        status, body = call(
            port, "POST", "/voiceos/mcp/servers",
            {"command": "python3", "arguments": [SERVER, "--state-dir", other_workspace],
             "working_directory": other_workspace, "server_id": "mcp-second"},
        )
        second_id = body.get("server", {}).get("server_id", "")
        status, _ = call(port, "POST", f"/voiceos/mcp/servers/{second_id}/enable")
        status, body = call(port, "GET", f"/voiceos/mcp/servers/{second_id}/tools")
        second_echo = next((t for t in body.get("tools", []) if t["name"] == "echo"), {})
        check("approval does not cross servers (a second server starts unapproved)",
              status == 200 and second_echo.get("approved") is False,
              f"status={status} second approved={second_echo.get('approved')}")
        # Re-enable the first server so discovery works, then confirm discovery carries a
        # real contract fingerprint, and that an identical contract hashes equal (the
        # schema-change-staleness direction is pinned in tests/unit/test_mcp_product.py).
        call(port, "POST", f"/voiceos/mcp/servers/{server_id}/enable")
        status, body = call(port, "GET", f"/voiceos/mcp/servers/{server_id}/tools")
        first_echo = next((t for t in body.get("tools", []) if t["name"] == "echo"), {})
        check("discovery carries a real contract fingerprint",
              bool(first_echo.get("fingerprint"))
              and first_echo.get("fingerprint") == second_echo.get("fingerprint"),
              f"fp={first_echo.get('fingerprint', '')[:12]}")

        passed = sum(1 for _, ok, _ in RESULTS if ok)
        total = len(RESULTS)
        print(f"\n{passed}/{total} checks passed")
        return 0 if passed == total else 1
    finally:
        if server.poll() is None:
            server.terminate()
            try:
                server.wait(timeout=15)
            except subprocess.TimeoutExpired:
                server.kill()
        kill_children(workspace)
        kill_children(other_workspace)


if __name__ == "__main__":
    raise SystemExit(main())
