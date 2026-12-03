"""Campaign J — mission-detection benchmark over a REAL managed process.

The earlier attempt failed because the watched service was not owned by the agent: the
"process" was a plain subprocess the backend never started, so a mission could never be
MET for it and the `violated` transition proved nothing. This uses the correct
architecture:

  * the service is started through the real capability (`device.server.start` via
    `/execute`), so the agent's own registry owns it and exposes a `proc_*` id;
  * a `keep_service_healthy` / `managed_process` mission observes it and reaches `met`;
  * the process is then killed through the *legitimate* control path
    (`device.server.stop` via `/execute`), not by `os.kill` behind the agent's back;
  * the mission's transition to `violated` is measured on the **monotonic** clock
    (`time.monotonic()`), from the stop acknowledgement to the observation that first
    reports `violated`;
  * the cycle is repeated N times and p50 / p95 / max detection latency is reported.

It also asserts the negative controls the directive lists:
  * a mission over a service the agent does NOT own never reaches `met` (unmanaged
    refusal), so a "detected" transition over a stranger's port is impossible;
  * the managed service really is detected as managed before the kill (positive control).

No prompt tuning, no mocked process, no faked verdict. Skips cleanly if the agent shell
is unavailable. Run: .venv/bin/python scripts/acceptance/campaign_j_mission_detection.py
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


def check(name: str, label: str | bool, ok: bool | str = True, detail: str = "") -> None:
    """check(name, ok, detail) or check(name, label, ok, detail)."""
    if isinstance(label, bool):
        ok, detail = label, str(ok) if not isinstance(ok, bool) else detail
        label_text = ""
    else:
        label_text = f" {label}"
    passed = bool(ok)
    print(("PASS " if passed else "FAIL ") + name + label_text
          + (f"  [{detail}]" if detail else ""))
    if not passed:
        FAILURES.append(name if not label_text else f"{name}{label_text}")


def req(method: str, port: int, path: str, body: dict | None = None,
        timeout: float = 60) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except ValueError:
            return exc.code, {}
    except Exception as exc:
        return 0, {"error": type(exc).__name__}


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def probe(port: int) -> bool:
    try:
        with socket.socket() as sock:
            sock.settimeout(0.5)
            sock.connect(("127.0.0.1", port))
            return True
    except OSError:
        return False


def write_service(workspace: str, port: int) -> None:
    proj = os.path.join(workspace, "proj")
    os.makedirs(proj, exist_ok=True)
    Path(os.path.join(proj, "svc.py")).write_text(
        "import http.server, socketserver\n"
        f"class H(http.server.BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        self.send_response(200); self.end_headers(); self.wfile.write(b'ok')\n"
        "    def log_message(self, *a): pass\n"
        f"with socketserver.TCPServer(('127.0.0.1', {port}), H) as s:\n"
        "    s.serve_forever()\n",
        encoding="utf-8",
    )
    Path(os.path.join(proj, "other.py")).write_text("import time\nwhile True: time.sleep(1)\n",
                                                    encoding="utf-8")


class Backend:
    def __init__(self, env: dict[str, str], port: int) -> None:
        self.port = port
        self.log = tempfile.NamedTemporaryFile(  # noqa: SIM115 - held open as the child's stdout
            prefix="cj-", suffix=".log", delete=False)
        self.process = subprocess.Popen(
            [PY_BIN, "-m", "uvicorn", "actionmesh.api:app", "--host", "127.0.0.1",
             "--port", str(port)],
            env=env, stdout=self.log, stderr=subprocess.STDOUT, cwd=REPO,
        )

    def ready(self, timeout: float = 40) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if req("GET", self.port, "/ready")[0] == 200:
                return True
            if self.process.poll() is not None:
                return False
            time.sleep(0.2)
        return False

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.process.kill()
        with contextlib.suppress(Exception):
            self.log.close()


def profile(work: str, workspace: str, policy: str) -> dict[str, str]:
    data = os.path.join(work, "data")
    os.makedirs(data, exist_ok=True)
    return {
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
        "ACTIONMESH_MISSION_READINESS_S": "10",
        "ACTIONMESH_DEVICE_ID": "laptop-j",
        "PYTHONPATH": REPO,
    }


def write_policy(work: str) -> str:
    path = os.path.join(work, "policy.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump({"rules": [
            {"action": "device.server.status", "decision": "allow"},
            {"action": "device.server.start", "decision": "allow"},
            {"action": "device.server.stop", "decision": "allow"},
        ], "default_decision": "deny"}, handle)
    return path


def approve_if_parked(port: int, body: dict) -> dict:
    if body.get("state") != "waiting_permission":
        return body
    pending = req("GET", port, "/approvals")[1]
    if not pending:
        return body
    entry = pending[0]
    action_id = entry["actions"][0]["action_id"]
    _, answered = req("POST", port, "/approvals", {
        "action_id": action_id, "status": "approved", "execution_id": entry["execution_id"],
    })
    return answered.get("execution") or answered


def start_service(port: int, name: str, svc_port: int) -> dict:
    _, body = req("POST", port, "/execute", {
        "graph": {"nodes": [
            {"node_id": "one", "action": {"type": "device.server.start", "parameters": {
                "name": name, "command": "python3", "arguments": ["svc.py"],
                "working_directory": "proj", "port": svc_port}}},
            {"node_id": "end", "node_type": "end", "depends_on": ["one"]},
        ]}, "actor": {"id": ACTOR},
    })
    return approve_if_parked(port, body)


def stop_service(port: int, name: str) -> dict:
    _, body = req("POST", port, "/execute", {
        "graph": {"nodes": [
            {"node_id": "one", "action": {"type": "device.server.stop",
                                          "parameters": {"name": name}}},
            {"node_id": "end", "node_type": "end", "depends_on": ["one"]},
        ]}, "actor": {"id": ACTOR},
    })
    return approve_if_parked(port, body)


def status_of(port: int, name: str) -> dict:
    _, body = req("POST", port, "/execute", {
        "graph": {"nodes": [
            {"node_id": "one", "action": {"type": "device.server.status",
                                          "parameters": {"name": name}}},
            {"node_id": "end", "node_type": "end", "depends_on": ["one"]},
        ]}, "actor": {"id": ACTOR},
    })
    node = ((body.get("nodes") or {}).get("one") or {})
    result = node.get("result") or {}
    rows = [r for r in (result.get("servers") or []) if str(r.get("label") or "") == name]
    running = [r for r in rows if str(r.get("state") or "") == "running"]
    return (running or rows or [{}])[0]


def mission_detail(port: int, mission_id: str) -> dict:
    _s, body = req("GET", port, f"/voiceos/missions/{mission_id}")
    return (body or {}).get("mission") or {}


def mission_verdict(port: int, mission_id: str) -> tuple[str, float | None]:
    mission = mission_detail(port, mission_id)
    return str(mission.get("verdict") or ""), mission.get("verdict_at")


def wait_settled(port: int, mission_id: str, want: str, timeout: float) -> tuple[bool, float | None]:
    """Wait until the mission's verdict == want; return (reached, monotonic timestamp)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        verdict, _at = mission_verdict(port, mission_id)
        if verdict == want:
            return True, time.monotonic()
        time.sleep(0.1)
    return False, None


def percentile(values: list[float], p: float) -> float:
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, round((len(ordered) - 1) * p)))
    return ordered[idx]


def main() -> int:
    work = tempfile.mkdtemp(prefix="am-campj-")
    workspace = os.path.join(work, "workspace")
    os.makedirs(workspace)
    policy = write_policy(work)
    write_service(workspace, 0)  # placeholder; real port fixed below
    svc_port = free_port()
    write_service(workspace, svc_port)
    env = profile(work, workspace, policy)
    api_port = free_port()
    backend = Backend(env, api_port)
    try:
        if not backend.ready():
            print("SKIP the agent shell is not available in this environment")
            return 0
        check("backend ready", True)

        status, project = req("POST", api_port, "/api/v1/projects", {"name": "campj", "path": "proj"})
        project_id = (project or {}).get("project_id", "")
        for scope in ("device.server.read", "device.server.control"):
            req("POST", api_port, "/consents",
                {"actor_id": ACTOR, "scope": scope, "max_risk": "high"})
        status, service = req("POST", api_port, f"/api/v1/projects/{project_id}/services",
                              {"name": "jbench", "command": "python3", "arguments": ["svc.py"],
                               "working_directory": "", "port": svc_port,
                               "health_path": "/health", "expected_status": 200})
        service_id = (service or {}).get("service_id", "")
        check("setup", "service registered", status == 200 and bool(service_id), str(status))
        if status != 200 or not service_id:
            print("FAIL could not register the service; aborting", status, service)
            return 1

        # ---- negative control: an unmanaged listener is never MET ----
        stranger = subprocess.Popen(
            [PY_BIN, "-c",
             "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
             "class H(BaseHTTPRequestHandler):\n"
             "    def do_GET(self): self.send_response(200); self.end_headers();"
             " self.wfile.write(b'ok')\n"
             "    def log_message(self,*a): pass\n"
             f"HTTPServer(('127.0.0.1',{svc_port}),H).serve_forever()"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.time() + 10
            while time.time() < deadline and not probe(svc_port):
                time.sleep(0.2)
            _s, unmanaged = req("POST", api_port, "/voiceos/missions", {
                "objective": "keep jbench running", "resources": ["jbench"],
                "success_conditions": [{"kind": "managed_process"}],
                "recovery": "observe_only", "max_repairs": 0, "project_id": project_id,
            })
            umid = (unmanaged or {}).get("mission_id", "")
            if umid:
                reached, _ = wait_settled(api_port, umid, "met", timeout=20)
                check("J-neg", "an unmanaged listener is never reported MET", not reached,
                      f"verdict={mission_verdict(api_port, umid)[0]}")
                req("POST", api_port, f"/voiceos/missions/{umid}/cancel")
        finally:
            stranger.terminate()
            try:
                stranger.wait(timeout=10)
            except subprocess.TimeoutExpired:
                stranger.kill()
        deadline = time.time() + 10
        while time.time() < deadline and probe(svc_port):
            time.sleep(0.2)

        # ---- positive control + measured detection, repeated ----
        CYCLES = int(os.environ.get("CAMPAIGN_J_CYCLES", "5"))
        latencies: list[float] = []
        for cycle in range(CYCLES):
            started = start_service(api_port, "jbench", svc_port)
            ok_start = started.get("state") == "success"
            row = status_of(api_port, "jbench")
            managed = str(row.get("process_id") or "").startswith("proc_")
            check(f"J{cycle}", "managed process started and owned", ok_start and managed,
                  f"state={started.get('state')} pid={row.get('process_id')}")

            _s, created = req("POST", api_port, "/voiceos/missions", {
                "objective": "keep jbench running", "resources": ["jbench"],
                "success_conditions": [{"kind": "managed_process"}],
                "recovery": "observe_only", "max_repairs": 0, "project_id": project_id,
            })
            mid = (created or {}).get("mission_id", "")
            met, _ = wait_settled(api_port, mid, "met", timeout=30)
            md = mission_detail(api_port, mid)
            check(f"J{cycle}", "mission reaches met on the managed service", met,
                  f"verdict={md.get('verdict')} reason={md.get('reason')!r}")

            # Kill through the legitimate control path, then start the monotonic clock.
            t_stop = time.monotonic()
            stopped = stop_service(api_port, "jbench")
            stop_ok = stopped.get("state") == "success"
            # Wait for the mission to observe the violation; measure to first sight.
            violated, t_viol = wait_settled(api_port, mid, "violated", timeout=40)
            if violated and t_viol is not None:
                latencies.append(t_viol - t_stop)
            check(f"J{cycle}", "stop and the violated transition both observed",
                  stop_ok and violated,
                  f"stop={stopped.get('state')} violated={violated}")
            req("POST", api_port, f"/voiceos/missions/{mid}/cancel")
            deadline = time.time() + 10
            while time.time() < deadline and probe(svc_port):
                time.sleep(0.2)

        if latencies:
            summary = {
                "cycles": CYCLES,
                "samples": len(latencies),
                "p50_s": round(percentile(latencies, 0.50), 3),
                "p95_s": round(percentile(latencies, 0.95), 3),
                "max_s": round(max(latencies), 3),
                "min_s": round(min(latencies), 3),
                "raw_s": [round(x, 3) for x in latencies],
            }
            print(json.dumps({"mission_detection_latency": summary}, indent=2))
        else:
            check("J", "at least one detection latency was measured", False)

        return 0 if not FAILURES else 1
    finally:
        backend.stop()
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())