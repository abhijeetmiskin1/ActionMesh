"""One real failure, one persistent incident, the whole story in it.

CausalXRay already opens an incident from an attributed fault and closes it when the
condition holds. What this checks is that the timeline a person reads is complete: the
symptom and diagnosis, *and* what became of the repair — proposed, dispatched, and
whether the service came back — without the repair quietly rewriting the diagnosis.

A label-only check would pass on an incident that stopped after the proposal.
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


def approval_entry(port: int, action_id: str) -> dict:
    return next((row for row in req("GET", port, "/approvals")[1]
                 if any(c.get("action_id") == action_id for c in row.get("actions", []))), {})


def main() -> int:
    work = tempfile.mkdtemp(prefix="am-incident-")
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
        "ACTIONMESH_AGENT": "1", "ACTIONMESH_ALLOW_SHELL": "1",
        "ACTIONMESH_ALLOWED_COMMANDS": f"python3,{PY_BIN}",
        "ACTIONMESH_WORKSPACE_ROOT": workspace,
        "ACTIONMESH_AUDIT_DB": os.path.join(data, "audit.db"),
        "ACTIONMESH_VOICEOS_DB": os.path.join(data, "voiceos.db"),
        "ACTIONMESH_DATABASE_URL": "sqlite:///" + os.path.join(data, "executions.db"),
        "ACTIONMESH_POLICY_FILE": policy,
        "ACTIONMESH_MISSION_INTERVAL_S": "1",
        "ACTIONMESH_MISSION_READINESS_S": "6",
        "ACTIONMESH_DEVICE_ID": "laptop-incident",
        "PYTHONPATH": REPO,
    }
    EVIDENCE["profile"] = work
    api_port = free_port()
    backend = Backend(env, api_port)
    try:
        for scope in ("device.server.read", "device.server.control"):
            req("POST", api_port, "/consents",
                {"actor_id": ACTOR, "scope": scope, "max_risk": "high"})
        _, project = req("POST", api_port, "/api/v1/projects",
                         {"name": "incident", "path": "proj"})
        project_id = (project or {}).get("project_id", "")
        _, service = req(
            "POST", api_port, f"/api/v1/projects/{project_id}/services",
            {"name": "incident-svc", "command": "python3", "arguments": ["svc.py"],
             "working_directory": "", "port": svc_port,
             "health_path": "/health", "expected_status": 200},
        )
        EVIDENCE["service_id"] = (service or {}).get("service_id", "")

        # start it, so the failure is a genuine change of state
        _, started = req("POST", api_port, "/execute", {
            "graph": {"nodes": [
                {"node_id": "one", "action": {"type": "device.server.start", "parameters": {
                    "name": "incident-svc", "command": "python3", "arguments": ["svc.py"],
                    "working_directory": "proj", "port": svc_port}}},
                {"node_id": "end", "node_type": "end", "depends_on": ["one"]},
            ]},
            "actor": {"id": ACTOR},
        })
        if started.get("state") == "waiting_permission":
            node = (started.get("nodes") or {}).get("one") or {}
            entry = approval_entry(api_port, node.get("action_id", ""))
            _, started = req("POST", api_port, "/approvals", {
                "action_id": node.get("action_id", ""), "status": "approved",
                "execution_id": entry.get("execution_id", "")})
            started = started.get("execution") or started
        check("D-01", "the service is up through the engine",
              started.get("state") == "success" and probe(svc_port), str(started.get("state")))

        _, mission = req("POST", api_port, "/voiceos/missions", {
            "objective": "keep incident-svc answering", "resources": ["incident-svc"],
            "success_conditions": [{"kind": "managed_process"}],
            "recovery": "approval_required", "max_repairs": 6,
            "project_id": project_id,
        })
        mission_id = (mission or {}).get("mission_id", "")
        EVIDENCE["mission_id"] = mission_id
        healthy = wait_for(api_port, mission_id,
                           lambda b: b["mission"]["verdict"] == "met", timeout_s=90)
        check("D-01", "the mission reaches met", healthy.get("mission", {}).get("verdict") == "met",
              str(healthy.get("mission", {}).get("verdict", "")))
        _, before = req("GET", api_port, f"/voiceos/missions/{mission_id}/incidents")
        check("D-01", "a healthy mission has no incident",
              (before.get("incidents") or []) == [], str(len(before.get("incidents") or [])))

        # -- the failure ----------------------------------------------------
        _, stop_body = req("POST", api_port, "/execute", {
            "graph": {"nodes": [
                {"node_id": "one", "action": {"type": "device.server.stop",
                                              "parameters": {"name": "incident-svc"}}},
                {"node_id": "end", "node_type": "end", "depends_on": ["one"]},
            ]},
            "actor": {"id": ACTOR},
        })
        if stop_body.get("state") == "waiting_permission":
            parked = ((stop_body.get("nodes") or {}).get("one") or {}).get("action_id") or ""
            entry = approval_entry(api_port, parked)
            req("POST", api_port, "/approvals", {
                "action_id": parked, "status": "approved",
                "execution_id": entry.get("execution_id", "")})
        deadline = time.time() + 20
        while time.time() < deadline and probe(svc_port):
            time.sleep(0.25)
        check("D-02", "the service is genuinely down", not probe(svc_port))

        violated = wait_for(api_port, mission_id,
                            lambda b: b["mission"]["verdict"] == "violated", timeout_s=60)
        check("D-02", "the mission observes the violation",
              violated.get("mission", {}).get("verdict") == "violated",
              str(violated.get("mission", {}).get("reason", ""))[:70])

        _, wrap = req("GET", api_port, f"/voiceos/missions/{mission_id}/incidents")
        incidents = wrap.get("incidents") or []
        EVIDENCE["incident_count"] = len(incidents)
        check("D-03", "exactly one incident was opened", len(incidents) == 1, str(len(incidents)))
        if not incidents:
            return 1
        incident = incidents[0]
        EVIDENCE["incident"] = {key: incident.get(key) for key in
                                ("incident_id", "state", "symptom", "conclusion")}
        check("D-03", "it names the resource and the symptom",
              incident.get("resource") == "incident-svc" and bool(incident.get("symptom")),
              f"{incident.get('resource')} / {str(incident.get('symptom'))[:50]}")
        hypotheses = incident.get("hypotheses") or []
        check("D-03", "it carries a diagnosis rather than only a symptom",
              bool(hypotheses) or incident.get("conclusion") == "unknown_cause",
              f"{len(hypotheses)} hypotheses, conclusion={incident.get('conclusion')}")

        # -- one failure, one incident, across many cycles ------------------
        time.sleep(6)
        _, again = req("GET", api_port, f"/voiceos/missions/{mission_id}/incidents")
        check("D-04", "a continuing failure does not open a second incident",
              len(again.get("incidents") or []) == 1,
              str(len(again.get("incidents") or [])))

        # -- the repair, and what the incident says about it ----------------
        parked_body = wait_for(api_port, mission_id,
                               lambda b: bool(b.get("pending_actions")), timeout_s=90)
        pending = parked_body.get("pending_actions") or []
        check("D-05", "a repair is parked for approval", bool(pending), str(pending))
        if pending:
            entry = approval_entry(api_port, pending[0])
            req("POST", api_port, "/approvals", {
                "action_id": pending[0], "status": "approved",
                "execution_id": entry.get("execution_id", "")})
            recovered = wait_for(api_port, mission_id,
                                 lambda b: b["mission"]["verdict"] == "met", timeout_s=120)
            check("D-05", "the service recovers",
                  recovered.get("mission", {}).get("verdict") == "met" and probe(svc_port),
                  str(recovered.get("mission", {}).get("reason", ""))[:70])

        time.sleep(4)
        _, final = req("GET", api_port, f"/voiceos/missions/{mission_id}/incidents")
        final_incidents = final.get("incidents") or []
        EVIDENCE["final_incidents"] = [
            {key: row.get(key) for key in ("incident_id", "state", "conclusion", "recovery")}
            for row in final_incidents
        ]
        check("D-06", "still one incident for the one condition",
              len(final_incidents) == 1, str(len(final_incidents)))
        stored = final_incidents[0] if final_incidents else {}
        recovery = stored.get("recovery") or {}
        check("D-06", "the incident records what became of the repair",
              bool(recovery), json.dumps(recovery, default=str)[:140])
        check("D-06", "it records the repair as recovered, matching the after-observation",
              recovery.get("state") == "recovered"
              and recovery.get("after_verdict") == "met",
              f"state={recovery.get('state')} after={recovery.get('after_verdict')}")
        check("D-06", "it names the dispatch that did it",
              bool(recovery.get("execution_id")), str(recovery.get("execution_id")))
        check("D-07", "a successful repair did not rewrite the diagnosis",
              stored.get("conclusion") == incident.get("conclusion"),
              f"{incident.get('conclusion')} -> {stored.get('conclusion')}")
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