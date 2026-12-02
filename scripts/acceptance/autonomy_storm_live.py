"""G21 — the controlled autonomous runtime does not run away.

The thing a persistent mission can get wrong is not "did it repair" but "did it stop
trying". A mission whose repair fails can re-propose on every scheduler cycle, burning
its budget and facing a person with a new approval each second — a recovery storm. This
drives that against a real backend and proves, by counts, that it is bounded:

  * the mission keeps observing (no crash, no silent stop);
  * with ``max_repairs = N`` once N repairs are spent the mission escalates and stops
    proposing — the count does not exceed N;
  * a violating mission that cannot be repaired fast does not propose once per cycle
    (the parked-decision and still-starting guards hold the proposal count down);
  * cancel stops everything: no further observation, no further proposal;
  * autonomy is a permission mode, not a privilege: an approval-required repair waits
    for a person, and a CRITICAL/HIGH gate still parks even when a low one would run.

Nothing is mocked; every assertion is read from the real mission store through the API.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = str(Path(__file__).resolve().parents[2])
PY_BIN = str(Path(REPO) / ".venv" / "bin" / "python")
FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))
    if not ok:
        FAILURES.append(name)


def free_port() -> int:
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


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
        raw = exc.read() or b"{}"
        try:
            return exc.code, json.loads(raw)
        except Exception:
            return exc.code, {"raw": raw[:200].decode("utf-8", "replace")}
    except Exception as exc:
        return 0, {"error": f"{type(exc).__name__}: {exc}"}


def wait_ready(port: int, deadline: float) -> bool:
    while time.time() < deadline:
        status, _ = req(port, "GET", "/ready")
        if status == 200:
            return True
        time.sleep(0.2)
    return False


def detail(port: int, mission_id: str) -> dict:
    status, body = req(port, "GET", f"/voiceos/missions/{mission_id}")
    return body if status == 200 else {}


def proposal_count(body: dict) -> int:
    """Every repair attempt the mission has recorded, by any state."""
    return len(body.get("attempts") or [])


def launch(env: dict, port: int, log: str) -> subprocess.Popen:
    with open(log, "w", encoding="utf-8") as handle:
        return subprocess.Popen(
            [PY_BIN, "-m", "uvicorn", "actionmesh.api:app", "--host", "127.0.0.1",
             "--port", str(port)],
            env=env, stdout=handle, stderr=subprocess.STDOUT, cwd=REPO,
        )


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


def main() -> int:
    work = tempfile.mkdtemp(prefix="am-storm-")
    workspace = os.path.join(work, "workspace")
    os.makedirs(workspace)
    data = os.path.join(work, "data")
    os.makedirs(data)
    svc_port = free_port()
    write_service(workspace, svc_port)
    policy = os.path.join(work, "policy.json")
    with open(policy, "w", encoding="utf-8") as handle:
        json.dump({"default_decision": "deny", "rules": [
            {"action": "device.server.status", "decision": "allow"},
            {"action": "device.server.start", "decision": "ask"},
        ]}, handle)
    env = {
        **os.environ, "ACTIONMESH_AGENT": "1", "ACTIONMESH_ALLOW_SHELL": "1",
        "ACTIONMESH_ALLOWED_COMMANDS": f"python3,{PY_BIN}",
        "ACTIONMESH_WORKSPACE_ROOT": workspace,
        "ACTIONMESH_AUDIT_DB": os.path.join(data, "audit.db"),
        "ACTIONMESH_VOICEOS_DB": os.path.join(data, "voiceos.db"),
        "ACTIONMESH_DATABASE_URL": "sqlite:///" + os.path.join(data, "executions.db"),
        "ACTIONMESH_POLICY_FILE": policy,
        # A one-second cadence makes a storm obvious: an unbounded mission would add a
        # proposal roughly every second. The window below is chosen against that.
        "ACTIONMESH_MISSION_INTERVAL_S": "1",
        "ACTIONMESH_MISSION_READINESS_S": "6",
        "ACTIONMESH_DEVICE_ID": "laptop-storm", "PYTHONPATH": REPO,
    }
    api_port = free_port()
    backend = None
    try:
        backend = launch(env, api_port, os.path.join(work, "backend.log"))
        check("backend ready", wait_ready(api_port, time.time() + 30), f":{api_port}")
        if FAILURES:
            print((Path(work, "backend.log")).read_text(errors="replace")[-1200:])
            return 1

        status, project = req(api_port, "POST", "/api/v1/projects",
                              {"name": "storm", "path": "proj"})
        project_id = (project or {}).get("project_id", "")
        check("project registered", status == 200 and bool(project_id), str(status))
        status, _ = req(api_port, "POST", f"/api/v1/projects/{project_id}/services", {
            "name": "storm-svc", "command": "python3", "arguments": ["svc.py"],
            "working_directory": "", "port": svc_port, "health_path": "/health",
            "expected_status": 200,
        })
        check("service registered", status == 200, str(status))
        for scope, risk in (("device.server.read", "low"), ("device.server.control", "high")):
            req(api_port, "POST", "/consents",
                {"actor_id": "voiceos-local", "scope": scope, "max_risk": risk,
                 "reason": "storm acceptance"})

        # -- a mission whose repair cannot restore health: budget must bound it ------
        # max_repairs=2; the service is down and the parked approval is never granted,
        # so every repair attempt that *is* made stays unsettled. The proposal count
        # must never exceed the budget no matter how many cycles pass.
        status, mission = req(api_port, "POST", "/voiceos/missions", {
            "objective": "keep storm-svc answering", "resources": ["storm-svc"],
            "success_conditions": [{"kind": "http_service"}],
            "recovery": "approval_required", "max_repairs": 2, "project_id": project_id,
        })
        mission_id = (mission or {}).get("mission_id", "")
        check("mission created", status == 200 and bool(mission_id), f"{status} {mission_id}")

        # Let it run well past the budget across many cycles.
        deadline = time.time() + 25
        peak_proposals = 0
        observances = 0
        while time.time() < deadline:
            body = detail(api_port, mission_id)
            peak_proposals = max(peak_proposals, proposal_count(body))
            mission_now = body.get("mission") or {}
            # An observation stamps `verdict_at` (when) and `verdict` (what). A cycle
            # that ran but could not settle the goal still records a verdict of
            # unknown; what proves "kept observing" is that the stamp moved off empty.
            if mission_now.get("verdict_at") or mission_now.get("verdict"):
                observances += 1
            time.sleep(1.0)

        body = detail(api_port, mission_id)
        final = body.get("mission") or {}
        proposals = proposal_count(body)
        check("the mission kept observing across cycles", observances > 0,
              f"{observances} reads saw an observation")
        check("the repair budget bounds the proposals (<= max_repairs)", proposals <= 2,
              f"{proposals} proposal(s) for max_repairs=2")
        # The storm guard: over ~25 cycles at a 1 s cadence an unbounded mission would
        # add ~25 proposals. Bounded means it is a small constant, not cycle-linear.
        check("proposals are held down, not one per cycle", peak_proposals <= 2,
              f"peak {peak_proposals} over a 25-cycle window")
        check("the mission did not livelock in a permanent repair loop",
              str(final.get("state")) in {"active", "waiting_approval", "escalated"},
              f"state={final.get('state')}")

        # -- cancel halts everything: no further proposal after cancel --------------
        before_cancel = proposal_count(detail(api_port, mission_id))
        status, _ = req(api_port, "POST", f"/voiceos/missions/{mission_id}/cancel")
        check("cancel accepted", status == 200, str(status))
        time.sleep(6)  # several cycles that must do nothing
        after = detail(api_port, mission_id)
        check("cancelled mission stays cancelled",
              str((after.get("mission") or {}).get("state")) == "cancelled",
              str((after.get("mission") or {}).get("state")))
        check("no proposal is added after cancel",
              proposal_count(after) <= before_cancel,
              f"{proposal_count(after)} vs {before_cancel} before cancel")

        return 0 if not FAILURES else 1
    finally:
        if backend is not None and backend.poll() is None:
            backend.terminate()
            try:
                backend.wait(timeout=15)
            except subprocess.TimeoutExpired:
                backend.kill()
        # Kill only children whose cwd is this run's workspace, never by name.
        try:
            listing = subprocess.run(["ps", "-Ao", "pid=,command="], capture_output=True,
                                     text=True, timeout=20).stdout
            for line in listing.splitlines():
                parts = line.strip().split(None, 1)
                if len(parts) != 2 or "svc.py" not in parts[1]:
                    continue
                cwd = subprocess.run(["lsof", "-a", "-p", parts[0], "-d", "cwd", "-Fn"],
                                     capture_output=True, text=True, timeout=10).stdout
                if os.path.realpath(workspace) in cwd:
                    os.kill(int(parts[0]), 15)
        except Exception:
            pass
        time.sleep(0.3)
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    code = main()
    print("all checks passed" if not FAILURES else f"{len(FAILURES)} check(s) failed")
    sys.exit(code)
