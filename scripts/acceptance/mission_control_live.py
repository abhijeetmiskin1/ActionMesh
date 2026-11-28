"""Mission Control against a real backend: the calls the native view actually makes.

The renderer module has DOM tests, and the backend has its own suites. What this
exercises is the join: a real uvicorn process, the exact request sequence
`desktop/ui/missions.js` performs when the view opens, and the values it renders.

A GUI window cannot be inspected from a script, so this runs the same endpoints the view
calls, in the same order, with the same shapes, and asserts on the values the renderer
would display. It does not claim the window was opened; the checkpoint records that
distinction.
"""

from __future__ import annotations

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


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def req(method: str, port: int, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
    request.add_header("content-type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def service_script(workspace: str, port: int, *, delay_s: float = 0.0) -> None:
    project = os.path.join(workspace, "proj")
    os.makedirs(project, exist_ok=True)
    with open(os.path.join(project, "svc.py"), "w", encoding="utf-8") as handle:
        handle.write(
            "import time\n"
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            f"time.sleep({delay_s!r})\n"
            "class H(BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        self.send_response(200); self.end_headers(); self.wfile.write(b'ok')\n"
            "    def log_message(self, *a):\n"
            "        pass\n"
            f"HTTPServer(('127.0.0.1', {port}), H).serve_forever()\n"
        )


def main() -> int:
    work = tempfile.mkdtemp(prefix="am-ui-missions-")
    workspace = os.path.join(work, "workspace")
    os.makedirs(workspace)
    data = os.path.join(work, "data")
    os.makedirs(data)
    svc_port = free_port()
    service_script(workspace, svc_port)
    policy = os.path.join(work, "policy.json")
    with open(policy, "w", encoding="utf-8") as handle:
        json.dump({"rules": [
            {"action": "device.server.status", "decision": "allow"},
            {"action": "device.server.start", "decision": "ask"},
        ]}, handle)
    api_port = free_port()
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
        "ACTIONMESH_MISSION_READINESS_S": "8",
        "ACTIONMESH_DEVICE_ID": "laptop-ui",
        "PYTHONPATH": REPO,
    }
    backend = subprocess.Popen(
        [PY_BIN, "-m", "uvicorn", "actionmesh.api:app", "--host", "127.0.0.1",
         "--port", str(api_port)],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=REPO,
    )
    try:
        for _ in range(160):
            try:
                if req("GET", api_port, "/ready")[0] == 200:
                    break
            except Exception:
                pass
            time.sleep(0.25)
        else:
            check("backend ready", False, "never became ready")
            return 1
        check("backend ready", True, str(api_port))

        # The view's first call, verbatim.
        status, listed = req("GET", api_port, "/voiceos/missions?limit=100")
        check("the view's list call answers", status == 200 and "missions" in listed, str(status))
        check("an empty list is an empty list, not an error",
              listed.get("missions") == [], str(listed)[:80])

        # Start from a template — the path the New mission card drives.
        status, templates = req("GET", api_port, "/voiceos/mission-templates")
        check("templates load", status == 200 and templates.get("templates"), str(status))
        chosen = next(
            (t for t in templates["templates"] if t["template"] == "watch_service_only"), None
        )
        check("the templates carry their parameters",
              bool(chosen) and chosen["parameters"][0]["name"] == "service",
              json.dumps(chosen or {})[:80])

        status, project = req("POST", api_port, "/api/v1/projects",
                              {"name": "ui", "path": "proj"})
        project_id = project.get("project_id", "")
        req("POST", api_port, "/consents",
            {"actor_id": ACTOR, "scope": "device.server.read", "max_risk": "high",
             "reason": "mission control acceptance"})
        req("POST", api_port, "/consents",
            {"actor_id": ACTOR, "scope": "device.server.control", "max_risk": "high",
             "reason": "mission control acceptance"})
        req("POST", api_port, f"/api/v1/projects/{project_id}/services",
            {"name": "ui-svc", "command": "python3", "arguments": ["svc.py"],
             "working_directory": "", "port": svc_port,
             "health_path": "/health", "expected_status": 200})

        status, created = req("POST", api_port, "/voiceos/missions", {
            "template": "keep_service_healthy", "parameters": {"service": "ui-svc"},
            "project_id": project_id,
        })
        check("a mission is created from a template", status == 200, str(status))
        check("the created mission reports its template",
              created.get("template") == "keep_service_healthy", str(created.get("template")))
        mission_id = created.get("mission_id", "")

        # The view's detail sequence: mission, incidents, receipts.
        status, detail = req("GET", api_port, f"/voiceos/missions/{mission_id}")
        check("detail answers", status == 200 and detail.get("mission"), str(status))
        check("detail names the resource the view renders",
              (detail["mission"].get("resources") or [""])[0] == "ui-svc",
              str(detail["mission"].get("resources")))
        status, incidents = req("GET", api_port, f"/voiceos/missions/{mission_id}/incidents")
        check("incidents answer", status == 200 and isinstance(incidents.get("incidents"), list),
              str(status))
        status, receipts = req("GET", api_port, f"/voiceos/missions/{mission_id}/receipts")
        check("receipts answer", status == 200 and "unavailable" in receipts, str(status))

        # Let the coordinator observe, so the view has a verdict and an incident.
        deadline = time.time() + 45
        verdict = ""
        while time.time() < deadline:
            _, detail = req("GET", api_port, f"/voiceos/missions/{mission_id}")
            verdict = str(detail["mission"].get("verdict") or "")
            if verdict in {"violated", "met"}:
                break
            time.sleep(0.5)
        check("the view would show a verdict the observer reached",
              verdict == "violated", verdict)
        _, incidents = req("GET", api_port, f"/voiceos/missions/{mission_id}/incidents")
        check("a violation opened an incident the view lists",
              bool(incidents.get("incidents")), str(len(incidents.get("incidents") or [])))
        if incidents.get("incidents"):
            incident = incidents["incidents"][0]
            # The view renders conclusion + unattributed; a health failure it could not
            # attribute must not appear as a confident cause.
            attributed = incident.get("conclusion") not in {None, "", "unknown_cause"}
            check("the incident's cause is stated as attributed or unknown, never guessed",
                  attributed or incident.get("unattributed") is True,
                  str(incident.get("conclusion")))

        # The view's cancel button.
        status, cancelled = req("POST", api_port, f"/voiceos/missions/{mission_id}/cancel")
        check("cancel answers", status == 200 and cancelled.get("cancelled") is True, str(status))
        _, detail = req("GET", api_port, f"/voiceos/missions/{mission_id}")
        check("the view would show it cancelled",
              detail["mission"].get("state") == "cancelled", detail["mission"].get("state"))
        status, resumed = req("POST", api_port, f"/voiceos/missions/{mission_id}/resume")
        check("a cancelled mission cannot be resumed from the view", status == 409, str(status))
    finally:
        backend.terminate()
        try:
            backend.wait(timeout=15)
        except subprocess.TimeoutExpired:
            backend.kill()
        marker = os.path.join(workspace, "proj", "svc.py")
        try:
            listing = subprocess.run(["ps", "-Ao", "pid=,command="], capture_output=True,
                                     text=True, timeout=20).stdout
        except Exception:
            listing = ""
        for line in listing.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) == 2 and marker in parts[1]:
                try:
                    os.kill(int(parts[0]), 15)
                except (ValueError, ProcessLookupError, PermissionError):
                    pass

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n{passed}/{len(RESULTS)} checks passed")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())