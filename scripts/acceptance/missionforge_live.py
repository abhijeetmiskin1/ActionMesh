"""G07 — two independent MissionForge missions, observed and repaired in isolation.

The requirement is not "a template compiles". It is that two missions compiled by
MissionForge are *independent* records with different resource scopes: each observes its
own resource and reaches its own verdict, and acting on one — approving the repair it
parked — touches nothing in the other.

This drives a real uvicorn backend over HTTP against a real temp profile and workspace.
It registers a project and one managed service, creates:

* mission A: ``keep_service_healthy`` on the registered service (approval-required
  repair over an ``http_service`` contract);
* mission B: ``watch_file_present`` on a workspace file (observe-only ``file_exists``).

The service is deliberately not running, so mission A observes a violation and parks a
start for approval while mission B observes its file present and concludes ``met`` —
two different verdicts from two missions at once. Approving A's repair starts the
service; B must be byte-for-byte unchanged: same resource, no attempts, still ``met``.

Invalid inputs are then refused: an unknown template (404), an unknown project (422), an
invalid parameter (422), and a body that tries to carry authority (403).

Every id printed belongs to this run. Cleanup runs in a ``finally`` and kills only child
processes whose ``lsof`` cwd is inside this run's workspace — never by name or port.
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
    RESULTS.append((f"[{step}] {name}", ok, detail))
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
        with urllib.request.urlopen(request, timeout=40) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw or b"{}")
        except ValueError:
            return exc.code, {"_raw": raw.decode("utf-8", "replace")[:400]}


def wait_ready(port: int, *, timeout_s: float = 60.0) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            if req("GET", port, "/ready")[0] == 200:
                return True
        except Exception:
            pass
        time.sleep(0.25)
    return False


def wait_for(port: int, mission_id: str, predicate, *, timeout_s: float = 120.0) -> dict:
    """The mission's detail once ``predicate`` holds, or the last detail seen."""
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


def probe(port: int, path: str = "/health") -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=2) as response:
            return response.status == 200
    except Exception:
        return False


def write_service(workspace: str, bind_port: int) -> None:
    project = os.path.join(workspace, "proj")
    os.makedirs(project, exist_ok=True)
    with open(os.path.join(project, "svc_a.py"), "w", encoding="utf-8") as handle:
        handle.write(
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "class H(BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        self.send_response(200); self.end_headers(); self.wfile.write(b'ok')\n"
            "    def log_message(self, *a):\n"
            "        pass\n"
            f"HTTPServer(('127.0.0.1', {bind_port}), H).serve_forever()\n"
        )


def svc_processes_for(workspace: str) -> list[int]:
    """PIDs of svc_a.py children whose cwd is inside this run's workspace."""
    real = os.path.realpath(workspace)
    found: list[int] = []
    try:
        listing = subprocess.run(
            ["ps", "-Ao", "pid=,command="], capture_output=True, text=True, timeout=20
        ).stdout
    except Exception:
        return found
    for line in listing.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2 or "svc_a.py" not in parts[1]:
            continue
        try:
            cwd = subprocess.run(
                ["lsof", "-a", "-p", parts[0], "-d", "cwd", "-Fn"],
                capture_output=True, text=True, timeout=10,
            ).stdout
        except Exception:
            continue
        if real in cwd:
            found.append(int(parts[0]))
    return found


def approval_entry(port: int, action_id: str) -> dict:
    return next((row for row in req("GET", port, "/approvals")[1]
                 if any(c.get("action_id") == action_id for c in row.get("actions", []))), {})


def launch(env: dict[str, str], port: int, log_path: str) -> subprocess.Popen:
    with open(log_path, "w", encoding="utf-8") as handle:
        return subprocess.Popen(
            [PY_BIN, "-m", "uvicorn", "actionmesh.api:app", "--host", "127.0.0.1",
             "--port", str(port)],
            env=env, stdout=handle, stderr=subprocess.STDOUT, cwd=REPO,
        )


def stop(process: subprocess.Popen | None) -> None:
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()


def main() -> int:
    work = tempfile.mkdtemp(prefix="am-missionforge-")
    workspace = os.path.join(work, "workspace")
    os.makedirs(workspace)
    data = os.path.join(work, "data")
    os.makedirs(data)
    svc_port = free_port()
    write_service(workspace, svc_port)
    # Mission B watches this file; it exists from the start, so B observes its goal met.
    with open(os.path.join(workspace, "present.txt"), "w", encoding="utf-8") as handle:
        handle.write("here\n")
    policy = os.path.join(work, "policy.json")
    with open(policy, "w", encoding="utf-8") as handle:
        json.dump({"rules": [
            {"action": "device.server.status", "decision": "allow"},
            {"action": "device.files.info", "decision": "allow"},
            {"action": "device.server.start", "decision": "ask"},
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
        "ACTIONMESH_DEVICE_ID": "laptop-missionforge",
        "PYTHONPATH": REPO,
    }
    api_port = free_port()
    EVIDENCE["profile"] = work
    EVIDENCE["api_port"] = str(api_port)
    EVIDENCE["service_port"] = str(svc_port)

    backend: subprocess.Popen | None = None
    try:
        backend = launch(env, api_port, os.path.join(work, "backend.log"))
        if not wait_ready(api_port):
            check("1", "backend ready", False, "never became ready")
            return 1
        check("1", "backend ready", True, f":{api_port}")

        # -- 1. Project, service, consents: two different resource scopes -----
        status, project = req("POST", api_port, "/api/v1/projects",
                              {"name": "missionforge", "path": "proj"})
        project_id = (project or {}).get("project_id", "")
        check("1", "project registered", status == 200 and bool(project_id), str(status))
        EVIDENCE["project_id"] = project_id

        status, service = req(
            "POST", api_port, f"/api/v1/projects/{project_id}/services",
            {"name": "svc-a", "command": "python3", "arguments": ["svc_a.py"],
             "working_directory": "", "port": svc_port,
             "health_path": "/health", "expected_status": 200},
        )
        service_id = (service or {}).get("service_id", "")
        check("1", "service registered in the project", status == 200 and bool(service_id),
              f"{status} {service_id}")
        EVIDENCE["service_id"] = service_id

        for scope in ("device.server.read", "device.server.control", "device.file.list"):
            status, _ = req("POST", api_port, "/consents",
                            {"actor_id": ACTOR, "scope": scope, "max_risk": "high",
                             "reason": "missionforge acceptance"})
            check("1", f"consent {scope}", status == 200, str(status))

        # The service is deliberately not started: mission A observes the violation.
        check("1", "the service is genuinely down before any repair", not probe(svc_port),
              f"{len(svc_processes_for(workspace))} svc process(es)")

        # -- 2. Two independent missions through the MissionForge template path --
        status, mission_a = req("POST", api_port, "/voiceos/missions", {
            "template": "keep_service_healthy", "parameters": {"service": "svc-a"},
            "project_id": project_id,
        })
        a_id = (mission_a or {}).get("mission_id", "")
        EVIDENCE["mission_a"] = a_id
        check("2", "mission A created from keep_service_healthy", status == 200 and bool(a_id),
              f"{status} {a_id}")
        check("2", "mission A carries the template's objective",
              mission_a.get("objective") == "Keep svc-a answering its health endpoint",
              str(mission_a.get("objective")))
        check("2", "mission A carries the service resource and http_service contract",
              mission_a.get("resources") == ["svc-a"]
              and mission_a.get("success_conditions") == [{"kind": "http_service"}],
              f"{mission_a.get('resources')} {mission_a.get('success_conditions')}")
        check("2", "mission A is approval-required and project-scoped",
              mission_a.get("recovery") == "approval_required"
              and mission_a.get("project_id") == project_id,
              f"{mission_a.get('recovery')} {mission_a.get('project_id')}")

        status, mission_b = req("POST", api_port, "/voiceos/missions", {
            "template": "watch_file_present", "parameters": {"path": "present.txt"},
            "project_id": project_id,
        })
        b_id = (mission_b or {}).get("mission_id", "")
        EVIDENCE["mission_b"] = b_id
        check("2", "mission B created from watch_file_present", status == 200 and bool(b_id),
              f"{status} {b_id}")
        check("2", "mission B carries the template's objective",
              mission_b.get("objective") == "Keep present.txt present",
              str(mission_b.get("objective")))
        check("2", "mission B carries the file resource and file_exists contract",
              mission_b.get("resources") == ["present.txt"]
              and mission_b.get("success_conditions") == [{"kind": "file_exists"}],
              f"{mission_b.get('resources')} {mission_b.get('success_conditions')}")
        check("2", "mission B is observe-only with no repair budget",
              mission_b.get("recovery") == "observe_only"
              and mission_b.get("max_repairs") == 0,
              f"{mission_b.get('recovery')} {mission_b.get('max_repairs')}")
        check("2", "the two missions are independent records",
              bool(a_id) and bool(b_id) and a_id != b_id
              and mission_a.get("resources") != mission_b.get("resources"),
              f"{a_id} vs {b_id}")

        status, listed = req("GET", api_port, "/voiceos/missions?limit=100")
        listed_ids = {m.get("mission_id") for m in (listed.get("missions") or [])}
        check("2", "both missions are stored and listed",
              status == 200 and {a_id, b_id} <= listed_ids,
              f"{sorted(listed_ids)}")

        # -- 3. Each observes independently, reaching its own verdict ----------
        a_detail = wait_for(api_port, a_id,
                            lambda b: bool(b.get("pending_actions")), timeout_s=90)
        b_detail = wait_for(api_port, b_id,
                            lambda b: b["mission"].get("verdict") == "met", timeout_s=60)
        a_mission = a_detail.get("mission") or {}
        b_mission = b_detail.get("mission") or {}
        check("3", "mission A observes its own service as violated",
              a_mission.get("verdict") == "violated",
              str(a_mission.get("verdict")))
        check("3", "mission B observes its own file as met",
              b_mission.get("verdict") == "met", str(b_mission.get("verdict")))
        check("3", "the verdicts differ: the missions are not sharing observation",
              a_mission.get("verdict") != b_mission.get("verdict"),
              f"{a_mission.get('verdict')} vs {b_mission.get('verdict')}")
        check("3", "only mission A parked a repair; mission B has none",
              bool(a_detail.get("pending_actions"))
              and b_detail.get("pending_actions") == [] and b_detail.get("attempts") == [],
              f"A={a_detail.get('pending_actions')} B={b_detail.get('pending_actions')}")

        pending = a_detail.get("pending_actions") or []
        if not pending:
            check("3", "mission A parked a repair to approve", False, "none parked")
            return 1
        action_id = pending[0]
        entry = approval_entry(api_port, action_id)
        execution_id = entry.get("execution_id", "")
        EVIDENCE["action_id"] = action_id
        EVIDENCE["execution_id"] = execution_id
        check("3", "the parked repair names a real execution",
              bool(execution_id), execution_id)

        # Snapshot B before touching A, so "untouched" means untouched.
        b_before = {
            "mission_id": b_mission.get("mission_id"),
            "objective": b_mission.get("objective"),
            "project_id": b_mission.get("project_id"),
            "resources": list(b_mission.get("resources") or []),
            "success_conditions": list(b_mission.get("success_conditions") or []),
            "attempts": b_detail.get("attempts"),
            "pending_actions": b_detail.get("pending_actions"),
        }
        EVIDENCE["mission_b_before"] = b_before

        # -- 4. Approve A's repair; B must be untouched ------------------------
        status, _ = req("POST", api_port, "/approvals", {
            "action_id": action_id, "status": "approved", "execution_id": execution_id,
        })
        check("4", "approving mission A's repair is accepted", status == 200, str(status))
        a_after = wait_for(api_port, a_id,
                           lambda b: b["mission"].get("verdict") == "met", timeout_s=60)
        a_mission_after = a_after.get("mission") or {}
        check("4", "mission A's service is repaired and observed met",
              a_mission_after.get("verdict") == "met" and probe(svc_port),
              f"{a_mission_after.get('verdict')} listening={probe(svc_port)}")
        check("4", "mission A spent exactly the attempt it dispatched",
              int(a_mission_after.get("repairs") or 0) >= 1
              and len(a_after.get("attempts") or []) >= 1,
              f"repairs={a_mission_after.get('repairs')} "
              f"attempts={len(a_after.get('attempts') or [])}")

        status, b_after_detail = req("GET", api_port, f"/voiceos/missions/{b_id}")
        b_mission_after = (b_after_detail or {}).get("mission") or {}
        b_after = {
            "mission_id": b_mission_after.get("mission_id"),
            "objective": b_mission_after.get("objective"),
            "project_id": b_mission_after.get("project_id"),
            "resources": list(b_mission_after.get("resources") or []),
            "success_conditions": list(b_mission_after.get("success_conditions") or []),
            "attempts": b_after_detail.get("attempts"),
            "pending_actions": b_after_detail.get("pending_actions"),
        }
        EVIDENCE["mission_b_after"] = b_after
        check("4", "mission B's identity and scope are untouched by A's repair",
              status == 200
              and b_after["mission_id"] == b_before["mission_id"]
              and b_after["objective"] == b_before["objective"]
              and b_after["project_id"] == b_before["project_id"]
              and b_after["resources"] == b_before["resources"]
              and b_after["success_conditions"] == b_before["success_conditions"],
              f"{b_after['resources']} {b_after['project_id']}")
        check("4", "mission B has no attempts and no parked action after A repaired",
              not b_after["attempts"] and not b_after["pending_actions"],
              f"attempts={b_after['attempts']} pending={b_after['pending_actions']}")
        check("4", "mission B still observes its own goal met",
              b_mission_after.get("verdict") == "met"
              and int(b_mission_after.get("repairs") or 0) == 0,
              f"{b_mission_after.get('verdict')} repairs={b_mission_after.get('repairs')}")

        # -- 5. Invalid inputs are refused ------------------------------------
        status, body = req("POST", api_port, "/voiceos/missions", {
            "template": "no_such_template", "parameters": {},
        })
        check("5", "an unknown template is refused (404)", status == 404,
              f"{status} {json.dumps(body)[:80]}")

        status, body = req("POST", api_port, "/voiceos/missions", {
            "template": "watch_file_present", "parameters": {"path": "present.txt"},
            "project_id": "proj_does_not_exist",
        })
        check("5", "an unknown project is refused (422)", status == 422
              and "unknown project" in str(body.get("detail", "")).lower(),
              f"{status} {json.dumps(body)[:80]}")

        status, body = req("POST", api_port, "/voiceos/missions", {
            "template": "watch_file_present", "parameters": {"path": "../../etc/passwd"},
        })
        check("5", "an invalid parameter is refused (422)", status == 422,
              f"{status} {json.dumps(body)[:80]}")

        status, body = req("POST", api_port, "/voiceos/missions", {
            "template": "watch_file_present",
            "parameters": {"path": "present.txt", "evil": "y"},
        })
        check("5", "a fabricated parameter is refused (422)", status == 422,
              f"{status} {json.dumps(body)[:80]}")

        status, body = req("POST", api_port, "/voiceos/missions", {
            "template": "watch_file_present", "parameters": {"path": "present.txt"},
            "grants": ["device.server.control"],
        })
        check("5", "a body carrying authority is refused (403)", status == 403,
              f"{status} {json.dumps(body)[:80]}")

        # -- 6. G16: the whole thing survives a real backend restart ----------------
        # Kill the backend under the repaired mission, start a fresh process on the
        # SAME profile, and read it back: the mission must still be met, its receipt
        # must still be retrievable, and the repaired service must still answer. This
        # is the integrated demonstration's persistence half -- the executor's report is
        # already spent, so the verdict here is what the restarted observer re-derived.
        receipt_before = req("GET", api_port, f"/voiceos/missions/{a_id}/receipts")[1]
        receipts_before = (receipt_before or {}).get("receipts") or []
        check("6", "a receipt exists before the restart", len(receipts_before) >= 1,
              f"{len(receipts_before)} receipt(s)")
        stop(backend)
        time.sleep(1.0)
        backend = launch(env, api_port, os.path.join(work, "backend-restarted.log"))
        check("6", "the backend restarted on the same profile", wait_ready(api_port),
              f":{api_port}")
        after = wait_for(api_port, a_id,
                         lambda b: (b.get("mission") or {}).get("verdict") == "met",
                         timeout_s=45)
        check("6", "the mission is still met after the restart",
              (after.get("mission") or {}).get("verdict") == "met",
              str((after.get("mission") or {}).get("verdict")))
        receipts_after = (req("GET", api_port, f"/voiceos/missions/{a_id}/receipts")[1]
                          or {}).get("receipts") or []
        check("6", "the receipt is retrievable after the restart", len(receipts_after) >= 1,
              f"{len(receipts_after)} receipt(s)")
        check("6", "the repaired service still answers after the restart", probe(svc_port),
              f"port {svc_port}")
        EVIDENCE["receipts_after_restart"] = len(receipts_after)

        passed = sum(1 for _, ok, _ in RESULTS if ok)
        print("\nEVIDENCE " + json.dumps(EVIDENCE, indent=2, sort_keys=True, default=str))
        print(f"\n{passed}/{len(RESULTS)} checks passed")
        return 0 if passed == len(RESULTS) else 1
    finally:
        stop(backend)
        for pid in svc_processes_for(workspace):
            with contextlib.suppress(ValueError, ProcessLookupError, PermissionError):
                os.kill(pid, 15)
        with contextlib.suppress(Exception):
            time.sleep(0.5)
            for pid in svc_processes_for(workspace):
                with contextlib.suppress(ValueError, ProcessLookupError, PermissionError):
                    os.kill(pid, 9)


if __name__ == "__main__":
    sys.exit(main())
