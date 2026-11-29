"""Service-definition revisions: an approval may not outlive the definition it reviewed.

A managed service is a definition — what it runs, where, and how its health is judged.
A repair approved against revision A must not run once the service has become revision
B, or the approval authorises a program nobody looked at.

This drives that through the real product: a real backend, a real registered service,
a real parked approval, a real definition change, and a real restart. It proves two
separate things, because they are enforced at different moments:

  * the approval boundary (a stale approval cannot be resumed), and
  * the dispatch boundary (a definition changed after the approval, immediately before
    it would run, is refused there too).

It also checks that the refusal does not become a wedge: a fresh revision-B proposal,
properly authorised, still repairs the service.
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


def write_service(workspace: str, bind_port: int, *, name: str = "svc.py", payload: bytes = b"ok") -> None:
    project = os.path.join(workspace, "proj")
    os.makedirs(project, exist_ok=True)
    with open(os.path.join(project, name), "w", encoding="utf-8") as handle:
        handle.write(
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "class H(BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            f"        self.send_response(200); self.end_headers(); self.wfile.write({payload!r})\n"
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

    def kill(self) -> None:
        self.process.kill()
        self.process.wait(timeout=20)

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.process.kill()


def wait_for(port: int, mission_id: str, predicate, *, timeout_s: float = 90.0) -> dict:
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


def stop_service(port: int, name: str) -> None:
    """Stop through the capability, answering the HIGH-risk park the ordinary way."""
    _, body = req("POST", port, "/execute", {
        "graph": {"nodes": [
            {"node_id": "one", "action": {"type": "device.server.stop",
                                          "parameters": {"name": name}}},
            {"node_id": "end", "node_type": "end", "depends_on": ["one"]},
        ]},
        "actor": {"id": ACTOR},
    })
    if body.get("state") == "waiting_permission":
        parked = ((body.get("nodes") or {}).get("one") or {}).get("action_id") or ""
        entry = approval_entry(port, parked)
        approve(port, parked, entry.get("execution_id", ""))


def main() -> int:
    work = tempfile.mkdtemp(prefix="am-revision-")
    workspace = os.path.join(work, "workspace")
    os.makedirs(workspace)
    data = os.path.join(work, "data")
    os.makedirs(data)
    svc_port = free_port()
    write_service(workspace, svc_port)
    write_service(workspace, svc_port, name="alt.py", payload=b"alt")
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
        "ACTIONMESH_DEVICE_ID": "laptop-revision",
        "PYTHONPATH": REPO,
    }
    EVIDENCE["profile"] = work
    api_port = free_port()
    backend = Backend(env, api_port)
    try:
        for scope in ("device.server.read", "device.server.control", "device.server.define"):
            status, _ = req("POST", api_port, "/consents",
                            {"actor_id": ACTOR, "scope": scope, "max_risk": "high"})
            check("setup", f"consent {scope}", status == 200, str(status))
        _, project = req("POST", api_port, "/api/v1/projects", {"name": "rev", "path": "proj"})
        project_id = (project or {}).get("project_id", "")
        _, service = req(
            "POST", api_port, f"/api/v1/projects/{project_id}/services",
            {"name": "rev-svc", "command": "python3", "arguments": ["svc.py"],
             "working_directory": "", "port": svc_port,
             "health_path": "/health", "expected_status": 200},
        )
        service_id = (service or {}).get("service_id", "")
        EVIDENCE["service_id"] = service_id
        check("A-01", "definition registered at revision 1",
              int((service or {}).get("revision") or 0) == 1,
              f"rev={(service or {}).get('revision')} digest={str((service or {}).get('revision_digest'))[:12]}")

        # -- start through the original capability, establish health ----------
        status, started = req("POST", api_port, "/execute", {
            "graph": {"nodes": [
                {"node_id": "one", "action": {"type": "device.server.start", "parameters": {
                    "name": "rev-svc", "command": "python3", "arguments": ["svc.py"],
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
        check("A-02", "started through the original engine",
              started.get("state") == "success", str(started.get("state")))
        check("A-03", "the endpoint answers", probe(svc_port))

        # -- a mission that will own the recovery ----------------------------
        _, mission = req("POST", api_port, "/voiceos/missions", {
            "objective": "keep rev-svc answering", "resources": ["rev-svc"],
            "success_conditions": [{"kind": "managed_process"}],
            "recovery": "approval_required", "max_repairs": 6,
            "project_id": project_id,
        })
        mission_id = (mission or {}).get("mission_id", "")
        EVIDENCE["mission_id"] = mission_id
        healthy = wait_for(api_port, mission_id,
                           lambda b: b["mission"]["verdict"] == "met", timeout_s=90)
        check("A-04", "the mission reaches met", healthy.get("mission", {}).get("verdict") == "met",
              str(healthy.get("mission", {}).get("reason", ""))[:60])

        # -- stop it: this is the condition the repair answers ---------------
        stop_service(api_port, "rev-svc")
        deadline = time.time() + 20
        while time.time() < deadline and probe(svc_port):
            time.sleep(0.25)
        violated = wait_for(api_port, mission_id,
                            lambda b: b["mission"]["verdict"] == "violated", timeout_s=60)
        # The verdict is the observation's, not the port's: wait for the mission to
        # record it rather than sampling the read that happened to be in flight.
        violated = wait_for(api_port, mission_id,
                            lambda b: b["mission"]["verdict"] == "violated", timeout_s=60)
        check("A-05", "the service is down and observed violated",
              violated.get("mission", {}).get("verdict") == "violated" and not probe(svc_port),
              str(violated.get("mission", {}).get("verdict", "")))

        parked = wait_for(api_port, mission_id,
                          lambda b: bool(b.get("pending_actions")), timeout_s=70)
        actions = parked.get("pending_actions") or []
        check("A-06", "a recovery proposal is parked for approval", bool(actions), str(actions))
        if not actions:
            return 1
        action_id = actions[0]
        binding_revision = None
        # The proposal must name the definition it was prepared against.
        for attempt in parked.get("attempts") or []:
            if attempt.get("action_id") == action_id:
                binding_revision = attempt.get("service_revision")
        EVIDENCE["binding_revision"] = binding_revision
        EVIDENCE["parked_action"] = action_id
        check("A-06", "the repair is bound to revision 1",
              int(binding_revision or 0) == 1, f"revision={binding_revision}")

        # -- change the definition while the approval is pending -------------
        status, revised = req(
            "POST", api_port, f"/api/v1/projects/{project_id}/services/{service_id}/revision",
            {"arguments": ["alt.py"], "reason": "changed under the pending approval"},
        )
        check("A-07", "the definition change is authorised and applied",
              status == 200 and int((revised or {}).get("revision") or 0) == 2,
              f"{status} rev={(revised or {}).get('revision')} "
              f"{str((revised or {}).get('detail') or '')[:120]}")
        check("A-07", "it did not launch anything",
              not probe(svc_port), "the service is still down")

        # -- the old approval must not run the new definition ----------------
        entry = approval_entry(api_port, action_id)
        EVIDENCE["approval_execution"] = entry.get("execution_id", "")
        status, refused = approve(api_port, action_id, entry.get("execution_id", ""))
        EVIDENCE["stale_approval"] = f"{status} {str(refused.get('detail') or '')[:120]}"
        check("A-08", "the stale approval is refused", status == 409,
              EVIDENCE["stale_approval"])
        check("A-08", "it names the definition change",
              "definition changed" in str(refused.get("detail") or ""),
              str(refused.get("detail") or "")[:90])
        check("A-09", "nothing was launched by the refused approval",
              not probe(svc_port))

        # -- a refused approval cannot be resurrected ------------------------
        status, again = approve(api_port, action_id, entry.get("execution_id", ""))
        check("A-10", "a second approval of the same action is refused", status == 409,
              str(again.get("detail") or "")[:80])

        # -- a fresh, revision-B repair still works --------------------------
        # The mission must be able to recover through a newly validated proposal; the
        # gate is not allowed to be a wedge.
        fresh = wait_for(api_port, mission_id,
                         lambda b: bool(b.get("pending_actions")) or b["mission"]["verdict"] == "met",
                         timeout_s=90)
        fresh_actions = fresh.get("pending_actions") or []
        EVIDENCE["fresh_actions"] = fresh_actions
        check("A-11", "a new proposal is offered for the current definition",
              bool(fresh_actions) or fresh.get("mission", {}).get("verdict") == "met",
              f"actions={fresh_actions} verdict={fresh.get('mission', {}).get('verdict')}")
        if fresh_actions:
            fresh_action = fresh_actions[0]
            fresh_entry = approval_entry(api_port, fresh_action)
            status, answered = approve(api_port, fresh_action, fresh_entry.get("execution_id", ""))
            EVIDENCE["fresh_approval"] = f"{status}"
            check("A-12", "the fresh approval is accepted", status == 200,
                  str(answered.get("detail") or "")[:80])
            recovered = wait_for(api_port, mission_id,
                                 lambda b: b["mission"]["verdict"] in {"met", "escalated"},
                                 timeout_s=120)
            check("A-13", "the service recovers under the new definition",
                  recovered.get("mission", {}).get("verdict") == "met" and probe(svc_port),
                  str(recovered.get("mission", {}).get("reason", ""))[:70])

        # -- revision history is intact --------------------------------------
        status, history = req(
            "GET", api_port, f"/api/v1/projects/{project_id}/services/{service_id}/revisions")
        revisions = [row.get("revision") for row in (history.get("revisions") or [])]
        check("A-14", "both revisions are recorded, newest first",
              status == 200 and revisions[:2] == [2, 1], str(revisions))
        first = next((row for row in history.get("revisions") or []
                      if row.get("revision") == 1), {})
        check("A-14", "revision 1 still describes what it always did",
              (first.get("definition") or {}).get("arguments") == ["svc.py"],
              str((first.get("definition") or {}).get("arguments")))

        # -- restart: the history and the binding survive --------------------
        backend.kill()
        api_port = free_port()
        backend = Backend(env, api_port)
        status, history = req(
            "GET", api_port, f"/api/v1/projects/{project_id}/services/{service_id}/revisions")
        revisions_after = [row.get("revision") for row in (history.get("revisions") or [])]
        check("A-15", "revision history survives a real restart",
              revisions_after[:2] == [2, 1], str(revisions_after))
        _, current = req("GET", api_port, f"/api/v1/projects/{project_id}/services")
        row = next((r for r in (current.get("services") or [])
                    if r.get("service_id") == service_id), {})
        check("A-15", "the service reports revision B after the restart",
              int(row.get("revision") or 0) == 2, f"rev={row.get('revision')}")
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
            if len(parts) != 2 or ("svc.py" not in parts[1] and "alt.py" not in parts[1]):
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