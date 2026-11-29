"""Two missions may watch one service; only one may repair it at a time.

Per-mission leases keep two workers off the same mission. They do not stop two
*different* missions — each with its own budget, its own approval, its own legitimate
reason — from repairing the same managed service at once. A start and a stop are each
correct alone and wrong together, and the provider's capability checks cannot see them
as a conflict: both are individually allowed.

This runs the real product: one real backend, one real registered service, and two real
persistent missions. The assertions are about dispatch counts and process instances, not
about the final status label — a mission that "recovered" through a repair it never
dispatched is exactly the failure being ruled out.
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PY_BIN = os.path.join(REPO, ".venv", "bin", "python")
ACTOR = "voiceos-local"
RESULTS: list[tuple[str, bool, str]] = []
EVIDENCE: dict[str, object] = {}


def check(step: str, name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((f"{step} {name}", ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  [{step}] {name}" + (f"  [{detail}]" if detail else ""))


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def req(method: str, port: int, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
    request.add_header("content-type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def probe(port: int, path: str = "/health") -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=2) as response:
            return response.status == 200
    except Exception:
        return False


def write_service(workspace: str, bind_port: int) -> None:
    project = os.path.join(workspace, "proj")
    os.makedirs(project, exist_ok=True)
    with open(os.path.join(project, "svc.py"), "w", encoding="utf-8") as handle:
        handle.write(
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "class H(BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        self.send_response(200); self.end_headers(); self.wfile.write(b'ok')\n"
            "    def log_message(self, *a):\n"
            "        pass\n"
            f"HTTPServer(('127.0.0.1', {bind_port}), H).serve_forever()\n"
        )


class Backend:
    def __init__(self, env: dict[str, str], port: int) -> None:
        self.port = port
        self.process = subprocess.Popen(
            [PY_BIN, "-m", "uvicorn", "actionmesh.api:app", "--host", "127.0.0.1",
             "--port", str(port)],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=REPO,
        )
        for _ in range(240):
            try:
                if req("GET", port, "/ready")[0] == 200:
                    return
            except Exception:
                pass
            time.sleep(0.25)
        self.stop()
        raise SystemExit(f"backend on {port} never became ready")

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.process.kill()


def wait_for(port: int, mission_id: str, predicate, *, timeout_s: float = 120.0) -> dict:
    deadline = time.time() + timeout_s
    last: dict = {}
    while time.time() < deadline:
        status, body = req("GET", port, f"/voiceos/missions/{mission_id}")
        if status == 200:
            last = body
            if predicate(body):
                return body
        time.sleep(0.5)
    return last


def approve(port: int, action_id: str, execution_id: str) -> tuple[int, dict]:
    return req("POST", port, "/approvals", {
        "action_id": action_id, "status": "approved", "execution_id": execution_id,
    })


def approval_entry(port: int, action_id: str) -> dict:
    return next((row for row in req("GET", port, "/approvals")[1]
                 if any(c.get("action_id") == action_id for c in row.get("actions", []))), {})


def dispatches(body: dict) -> list[str]:
    """Executions this mission actually sent to the engine."""
    return [str(row.get("execution_id")) for row in (body.get("attempts") or [])
            if row.get("execution_id")]


def main() -> int:
    work = tempfile.mkdtemp(prefix="am-coord-")
    workspace = os.path.join(work, "workspace")
    os.makedirs(workspace)
    data = os.path.join(work, "data")
    os.makedirs(data)
    svc_port = free_port()
    write_service(workspace, svc_port)
    policy = os.path.join(work, "policy.json")
    with open(policy, "w", encoding="utf-8") as handle:
        json.dump({"rules": [
            {"action": "device.server.status", "decision": "allow"},
            {"action": "device.server.start", "decision": "allow"},
            {"action": "device.server.stop", "decision": "allow"},
        ], "default_decision": "deny"}, handle)
    env = {
        **os.environ,
        "ACTIONMESH_AGENT": "1",
        "ACTIONMESH_ALLOW_SHELL": "1",
        "ACTIONMESH_ALLOWED_COMMANDS": f"python3,{PY_BIN}",
        "ACTIONMESH_WORKSPACE_ROOT": workspace,
        "ACTIONMESH_AUDIT_DB": os.path.join(data, "audit.db"),
        "ACTIONMESH_VOICEOS_DB": os.path.join(data, "voiceos.db"),
        "ACTIONMESH_DATABASE_URL": "sqlite:///" + os.path.join(data, "executions.db"),
        "ACTIONMESH_POLICY_FILE": policy,
        "ACTIONMESH_MISSION_INTERVAL_S": "1",
        "ACTIONMESH_MISSION_READINESS_S": "6",
        "ACTIONMESH_DEVICE_ID": "laptop-coord",
        "PYTHONPATH": REPO,
    }
    EVIDENCE["profile"] = work
    api_port = free_port()
    backend = Backend(env, api_port)
    try:
        for scope in ("device.server.read", "device.server.control"):
            req("POST", api_port, "/consents",
                {"actor_id": ACTOR, "scope": scope, "max_risk": "high"})
        _, project = req("POST", api_port, "/api/v1/projects", {"name": "coord", "path": "proj"})
        project_id = (project or {}).get("project_id", "")
        _, service = req(
            "POST", api_port, f"/api/v1/projects/{project_id}/services",
            {"name": "coord-svc", "command": "python3", "arguments": ["svc.py"],
             "working_directory": "", "port": svc_port,
             "health_path": "/health", "expected_status": 200},
        )
        service_id = (service or {}).get("service_id", "")
        EVIDENCE["service_id"] = service_id

        # -- start it so both missions have something healthy to watch ------
        _, started = req("POST", api_port, "/execute", {
            "graph": {"nodes": [
                {"node_id": "one", "action": {"type": "device.server.start", "parameters": {
                    "name": "coord-svc", "command": "python3", "arguments": ["svc.py"],
                    "working_directory": "proj", "port": svc_port}}},
                {"node_id": "end", "node_type": "end", "depends_on": ["one"]},
            ]},
            "actor": {"id": ACTOR},
        })
        if started.get("state") == "waiting_permission":
            node = (started.get("nodes") or {}).get("one") or {}
            entry = approval_entry(api_port, node.get("action_id", ""))
            _, started = approve(api_port, node.get("action_id", ""), entry.get("execution_id", ""))
            started = started.get("execution") or started
        check("C-01", "the service is up through the engine",
              started.get("state") == "success" and probe(svc_port), str(started.get("state")))

        # -- two genuinely separate missions on one service -----------------
        mission_ids: list[str] = []
        for name in ("watcher-a", "watcher-b"):
            _, mission = req("POST", api_port, "/voiceos/missions", {
                "objective": f"keep coord-svc answering ({name})",
                "resources": ["coord-svc"],
                "success_conditions": [{"kind": "managed_process"}],
                "recovery": "preauthorized_bounded_repair", "max_repairs": 3,
                "project_id": project_id,
            })
            mission_ids.append((mission or {}).get("mission_id", ""))
        EVIDENCE["missions"] = mission_ids
        check("C-02", "two distinct missions exist for the one service",
              len(set(mission_ids)) == 2 == len([m for m in mission_ids if m]),
              str(mission_ids))
        for mission_id in mission_ids:
            healthy = wait_for(api_port, mission_id,
                               lambda b: b["mission"]["verdict"] == "met", timeout_s=90)
            check("C-02", f"{mission_id[:16]} observes it healthy",
                  healthy.get("mission", {}).get("verdict") == "met",
                  str(healthy.get("mission", {}).get("verdict", "")))

        # -- one genuine failure both will see ------------------------------
        # Stopped through the capability, and approved: the stop is not a shortcut.
        _, stop_body = req("POST", api_port, "/execute", {
            "graph": {"nodes": [
                {"node_id": "one", "action": {"type": "device.server.stop",
                                              "parameters": {"name": "coord-svc"}}},
                {"node_id": "end", "node_type": "end", "depends_on": ["one"]},
            ]},
            "actor": {"id": ACTOR},
        })
        if stop_body.get("state") == "waiting_permission":
            parked = ((stop_body.get("nodes") or {}).get("one") or {}).get("action_id") or ""
            entry = approval_entry(api_port, parked)
            approve(api_port, parked, entry.get("execution_id", ""))
        deadline = time.time() + 20
        while time.time() < deadline and probe(svc_port):
            time.sleep(0.25)
        check("C-03", "the service is genuinely down", not probe(svc_port))

        # -- both missions repair; the resource must serialise them ---------
        # A start is HIGH risk, so each mission's repair parks for a person even under an
        # `allow` rule. Approving them is the product's normal path, and it is also the
        # interesting case: two *approved* repairs racing for one service.
        for mission_id in mission_ids:
            parked_body = wait_for(api_port, mission_id,
                                   lambda b: bool(b.get("pending_actions")), timeout_s=90)
            for action_id in (parked_body.get("pending_actions") or []):
                entry = approval_entry(api_port, action_id)
                approve(api_port, action_id, entry.get("execution_id", ""))
        time.sleep(10)  # let both cycles settle their repairs

        states = {}
        for mission_id in mission_ids:
            _, body = req("GET", api_port, f"/voiceos/missions/{mission_id}")
            states[mission_id] = {
                "verdict": (body.get("mission") or {}).get("verdict"),
                "repairs": (body.get("mission") or {}).get("repairs"),
                "dispatches": dispatches(body),
            }
        EVIDENCE["missions_after"] = states
        check("C-04", "the service is up again", probe(svc_port))

        _, status_body = req("POST", api_port, "/execute", {
            "graph": {"nodes": [
                {"node_id": "one", "action": {"type": "device.server.status",
                                              "parameters": {"name": "coord-svc"}}},
                {"node_id": "end", "node_type": "end", "depends_on": ["one"]},
            ]},
            "actor": {"id": ACTOR},
        })
        servers = (((status_body.get("nodes") or {}).get("one") or {})
                   .get("result") or {}).get("servers") or []
        running = [row for row in servers if str(row.get("state")) == "running"]
        EVIDENCE["running_rows"] = [row.get("process_id") for row in running]
        check("C-04", "exactly one managed process is running for the service",
              len(running) == 1, f"{len(running)} running of {len(servers)} rows")

        # -- each mission is honest about what it spent ---------------------
        for mission_id, state_ in states.items():
            spent, sent = int(state_.get("repairs") or 0), len(state_.get("dispatches") or [])
            check("C-05", f"{mission_id[:16]} spent only what it dispatched",
                  spent == sent, f"repairs={spent} dispatches={sent} "
                                 f"verdict={state_.get('verdict')}")
            check("C-05", f"{mission_id[:16]} dispatched at most one repair",
                  sent <= 1, f"dispatches={sent}")

        # -- no claim was left behind ---------------------------------------
        # A resource claim that outlived its dispatch would block every later repair of
        # this service — a wedge, not a safety property. The runtime view reports what is
        # actually held, so this asks it rather than inferring from behaviour.
        _, runtime = req("GET", api_port, "/voiceos/runtime")
        held = ((runtime or {}).get("recovery") or {}).get("resources_in_use") or []
        EVIDENCE["held_resources"] = held
        check("C-06", "no resource claim outlived its dispatch", held == [], str(held))

        # -- and the service is still operable ------------------------------
        # The stronger form of the same claim: a wedged lock would show up as a later
        # operation refused for "already being changed".
        _, restart_body = req("POST", api_port, "/execute", {
            "graph": {"nodes": [
                {"node_id": "one", "action": {"type": "device.server.stop",
                                              "parameters": {"name": "coord-svc"}}},
                {"node_id": "end", "node_type": "end", "depends_on": ["one"]},
            ]},
            "actor": {"id": ACTOR},
        })
        if restart_body.get("state") == "waiting_permission":
            parked = ((restart_body.get("nodes") or {}).get("one") or {}).get("action_id") or ""
            entry = approval_entry(api_port, parked)
            _, restart_body = approve(api_port, parked, entry.get("execution_id", ""))
        detail = json.dumps(restart_body, default=str)
        EVIDENCE["later_stop"] = detail[:160]
        check("C-06", "a later operation on the service is not refused as busy",
              "already being changed" not in detail, detail[:120])
    finally:
        backend.stop()
        project_dir = os.path.realpath(os.path.join(workspace, "proj"))
        try:
            listing = subprocess.run(["ps", "-Ao", "pid=,command="], capture_output=True,
                                     text=True, timeout=20).stdout
        except Exception:
            listing = ""
        for line in listing.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) != 2 or "svc.py" not in parts[1]:
                continue
            try:
                cwd = subprocess.run(["lsof", "-a", "-p", parts[0], "-d", "cwd", "-Fn"],
                                     capture_output=True, text=True, timeout=10).stdout
            except Exception:
                continue
            if project_dir in cwd:
                with contextlib.suppress(ValueError, ProcessLookupError, PermissionError):
                    os.kill(int(parts[0]), 15)

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print("\nEVIDENCE " + json.dumps(EVIDENCE, indent=2, sort_keys=True, default=str))
    print(f"\n{passed}/{len(RESULTS)} checks passed")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())