"""RR live: one approved repair, one dispatch, no redundant proposal while verifying.

The packaged acceptance once showed `repairs=2` after approving ONE repair: a second
`device.server.start` parked for approval while the first was still being verified.
The effect was never duplicated, but a person was asked a second time about a fault
that was already being repaired. This reproduces that sequence against a real backend
with a DELIBERATELY SLOW-STARTING service (it binds only after a delay), so the
verification window is wide enough for the old race to reopen a proposal, and asserts:

  RR-01  one pending proposal while the repair is waiting for approval;
  RR-02  while the approved repair is verifying (service not yet healthy), no second
         equivalent proposal appears;
  RR-03  once the service is healthy, the mission reaches `met` with exactly ONE
         dispatch and `repairs == 1`;
  RR-05  a genuinely new failure AFTER recovery is allowed to park a new proposal
         (the guard must not suppress legitimate recovery);
  RR-06  rejecting that later proposal performs no external effect.

It drives a real uvicorn backend over HTTP against a temp profile, a disposable
workspace and a disposable service. Cleanup kills only this run's child (by cwd), never
by name or port.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = str(Path(__file__).resolve().parents[2])
PY_BIN = str(Path(REPO) / ".venv" / "bin" / "python")
ACTOR = "voiceos-local"
FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))
    if not ok:
        FAILURES.append(name)


def req(port: int, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except ValueError:
            return exc.code, {}
    except Exception as exc:
        return 0, {"error": str(exc)}


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def wait_ready(port: int, deadline: float) -> bool:
    while time.time() < deadline:
        try:
            if req(port, "GET", "/ready")[0] == 200:
                return True
        except Exception:
            pass
        time.sleep(0.2)
    return False


def wait_until(port: int, mission_id: str, predicate, *, timeout_s: float) -> dict:
    deadline = time.time() + timeout_s
    last: dict = {}
    while time.time() < deadline:
        status, body = req(port, "GET", f"/voiceos/missions/{mission_id}")
        if status == 200:
            last = body
            if predicate(body):
                return body
        time.sleep(0.4)
    return last


def write_slow_service(workspace: str, bind_port: int, delay_s: float) -> None:
    project = os.path.join(workspace, "proj")
    os.makedirs(project, exist_ok=True)
    # Binds only after delay_s: a slow-starting service widens the verifying window.
    with open(os.path.join(project, "svc.py"), "w", encoding="utf-8") as handle:
        handle.write(
            "import time\n"
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "class H(BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        self.send_response(200); self.end_headers(); self.wfile.write(b'ok')\n"
            "    def log_message(self, *a):\n"
            "        pass\n"
            f"time.sleep({delay_s})\n"
            f"HTTPServer(('127.0.0.1', {bind_port}), H).serve_forever()\n"
        )


def probes(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as response:
            return response.status == 200
    except Exception:
        return False


def children_in(workspace: str) -> list[int]:
    real = os.path.realpath(workspace)
    found: list[int] = []
    try:
        listing = subprocess.run(["ps", "-Ao", "pid=,command="], capture_output=True,
                                 text=True, timeout=20).stdout
    except Exception:
        return found
    for line in listing.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2 or "svc.py" not in parts[1]:
            continue
        try:
            cwd = subprocess.run(["lsof", "-a", "-p", parts[0], "-d", "cwd", "-Fn"],
                                 capture_output=True, text=True, timeout=10).stdout
        except Exception:
            continue
        if real in cwd:
            found.append(int(parts[0]))
    return found


def approval_for(port: int, action_id: str) -> dict:
    for row in req(port, "GET", "/approvals")[1] or []:
        if any(c.get("action_id") == action_id for c in row.get("actions", [])):
            return row
    return {}


def main() -> int:
    work = tempfile.mkdtemp(prefix="am-rr-")
    workspace = os.path.join(work, "workspace")
    os.makedirs(workspace)
    data = os.path.join(work, "data")
    os.makedirs(data)
    svc_port = free_port()
    write_slow_service(workspace, svc_port, delay_s=6.0)
    policy = os.path.join(work, "policy.json")
    with open(policy, "w", encoding="utf-8") as handle:
        json.dump({"rules": [
            {"action": "device.server.status", "decision": "allow"},
            {"action": "device.server.start", "decision": "ask"},
        ], "default_decision": "deny"}, handle)
    env = {
        **os.environ, "ACTIONMESH_AGENT": "1", "ACTIONMESH_ALLOW_SHELL": "1",
        "ACTIONMESH_ALLOWED_COMMANDS": f"python3,{PY_BIN}",
        "ACTIONMESH_WORKSPACE_ROOT": workspace,
        "ACTIONMESH_AUDIT_DB": os.path.join(data, "audit.db"),
        "ACTIONMESH_VOICEOS_DB": os.path.join(data, "voiceos.db"),
        "ACTIONMESH_DATABASE_URL": "sqlite:///" + os.path.join(data, "executions.db"),
        "ACTIONMESH_POLICY_FILE": policy,
        "ACTIONMESH_MISSION_INTERVAL_S": "1",
        # A short grace so the time-based window expires quickly; the durable
        # in-progress guard is what must hold the line while verifying.
        "ACTIONMESH_MISSION_READINESS_S": "15",
        "ACTIONMESH_DEVICE_ID": "laptop-rr", "PYTHONPATH": REPO,
    }
    api_port = free_port()
    backend: subprocess.Popen | None = None
    try:
        log = open(os.path.join(work, "backend.log"), "w", encoding="utf-8")  # noqa: SIM115 - closed after Popen
        backend = subprocess.Popen(
            [PY_BIN, "-m", "uvicorn", "actionmesh.api:app", "--host", "127.0.0.1",
             "--port", str(api_port)],
            env=env, stdout=log, stderr=subprocess.STDOUT, cwd=REPO,
        )
        log.close()
        if not wait_ready(api_port, time.time() + 40):
            check("backend ready", False, "never became ready")
            return 1
        check("backend ready", True, f":{api_port}")

        status, project = req(api_port, "POST", "/api/v1/projects",
                              {"name": "rr", "path": "proj"})
        project_id = (project or {}).get("project_id", "")
        check("project registered", status == 200 and bool(project_id), str(status))

        status, service = req(
            api_port, "POST", f"/api/v1/projects/{project_id}/services",
            {"name": "svc-rr", "command": "python3", "arguments": ["svc.py"],
             "working_directory": "", "port": svc_port, "health_path": "/health",
             "expected_status": 200},
        )
        check("service registered", status == 200 and bool(service.get("service_id")),
              str(status))
        for scope in ("device.server.read", "device.server.control"):
            req(api_port, "POST", "/consents",
                {"actor_id": ACTOR, "scope": scope, "max_risk": "high",
                 "reason": "rr acceptance"})
        check("service is down before any repair", not probes(svc_port))

        status, mission = req(api_port, "POST", "/voiceos/missions",
                              {"template": "keep_service_healthy",
                               "parameters": {"service": "svc-rr"},
                               "project_id": project_id})
        mission_id = (mission or {}).get("mission_id", "")
        check("mission created", status == 200 and bool(mission_id), str(status))

        parked = wait_until(api_port, mission_id,
                            lambda b: bool(b.get("pending_actions")), timeout_s=90)
        pending = parked.get("pending_actions") or []
        check("RR-01 exactly one pending proposal while waiting for approval",
              len(pending) == 1, f"{len(pending)} pending")
        if len(pending) != 1:
            return 1
        action_id = pending[0]
        entry = approval_for(api_port, action_id)
        execution_id = entry.get("execution_id", "")
        check("the parked repair names a real execution", bool(execution_id), execution_id)

        status, approved = req(api_port, "POST", "/approvals",
                               {"action_id": action_id, "action_type": "device.server.start",
                                "status": "approved", "execution_id": execution_id})
        check("approval dispatched", status == 200 and
              (approved.get("execution") or {}).get("state") == "success",
              str(status))

        # The service binds after ~9s. Poll through that window and confirm NO second
        # proposal appears while the first is still verifying.
        saw_second = False
        saw_healthy = False
        deadline = time.time() + 40
        while time.time() < deadline:
            status, body = req(api_port, "GET", f"/voiceos/missions/{mission_id}")
            if status == 200:
                if len(body.get("pending_actions") or []) > 1:
                    saw_second = True
                if probes(svc_port):
                    saw_healthy = True
                    if body["mission"].get("verdict") == "met":
                        break
            time.sleep(0.5)
        check("RR-02 no second proposal while the repair is verifying", not saw_second)
        check("the slow service eventually answered", saw_healthy)

        final = wait_until(api_port, mission_id,
                           lambda b: b["mission"].get("verdict") == "met", timeout_s=30)
        mission_row = final.get("mission") or {}
        attempts = final.get("attempts") or []
        dispatches = [a for a in attempts
                      if a.get("state") in {"dispatched", "verifying", "recovered", "failed"}]
        if mission_row.get("verdict") != "met":
            print("  diagnostic:", json.dumps({
                "state": mission_row.get("state"), "verdict": mission_row.get("verdict"),
                "reason": mission_row.get("reason"), "repairs": mission_row.get("repairs"),
                "attempt_states": [a.get("state") for a in attempts],
            }))
        check("RR-03 the mission reached met", mission_row.get("verdict") == "met",
              str(mission_row.get("verdict")))
        check("RR-03 exactly one attempt was dispatched", len(dispatches) == 1,
              f"{len(dispatches)} dispatched attempts")
        check("RR-03 the repair count is one, not two", mission_row.get("repairs") == 1,
              str(mission_row.get("repairs")))

        # RR-05: a genuinely new failure after recovery is a new fault and may park.
        # The recovered attempt's own approval is still listed as pending, so a new
        # proposal is distinguishable only by a DIFFERENT action id.
        first_action = action_id

        def has_new_proposal(b: dict) -> bool:
            return any(a != first_action for a in (b.get("pending_actions") or []))

        for pid in children_in(workspace):
            with contextlib.suppress(OSError):
                os.kill(pid, 15)
        on_kill = wait_until(api_port, mission_id, has_new_proposal, timeout_s=60)
        new_pending = [a for a in (on_kill.get("pending_actions") or []) if a != first_action]
        check("RR-05 a genuinely new failure after recovery is allowed to park",
              bool(new_pending),
              f"verdict={on_kill.get('mission', {}).get('verdict')}, new={len(new_pending)}")
        if new_pending:
            later_action = new_pending[0]
            later_entry = approval_for(api_port, later_action)
            status, _ = req(api_port, "POST", "/approvals", {
                "action_id": later_action, "action_type": "device.server.start",
                "status": "rejected", "execution_id": later_entry.get("execution_id", ""),
            })
            check("RR-06 the later proposal was rejected", status == 200, str(status))
            check("RR-06 rejecting performed no external effect", not probes(svc_port))

        return 0 if not FAILURES else 1
    finally:
        if backend is not None and backend.poll() is None:
            backend.terminate()
            try:
                backend.wait(timeout=15)
            except subprocess.TimeoutExpired:
                backend.kill()
        for pid in children_in(workspace):
            with contextlib.suppress(OSError):
                os.kill(pid, 9)
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    code = main()
    print("all checks passed" if not FAILURES else f"{len(FAILURES)} check(s) failed")
    sys.exit(code)
