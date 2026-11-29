"""Complete managed-service recovery acceptance: one instance, one service, one run.

Everything below happens in a single uvicorn process against a single durable store and a
single disposable service. Every id it prints belongs to that run — an approval from an
earlier run cannot satisfy a later check, which is the whole reason this is one script
rather than several.

The sequence, and why each step is not optional:

  absent → registered → started *through the registered capability* → owned by the agent →
  identity and health verified → MET → stopped → VIOLATED → proposal → real pending
  approval → **service still down before approval** → approved → revalidated → dispatched
  → same registry owns the new process → identity and health verified → MET → exactly one
  attempt charged → receipt persisted → monitoring continues.

The step in bold is the one that catches a bypass: an approval that starts the service
before the request is answered is not an approval. The attempt count catches a second
subtle failure — a mission that reproduces repair attempts while waiting for a person.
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
#: Everything this run minted, so a reader can tell one run's evidence from another's.
EVIDENCE: dict[str, str] = {}


def check(step: int, name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((f"{step:02d} {name}", ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {step:02d} {name}" + (f"  [{detail}]" if detail else ""))


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def req(method: str, port: int, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
    request.add_header("content-type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def wait_ready(port: int, *, timeout_s: float = 45.0) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            if req("GET", port, "/ready")[0] == 200:
                return True
        except Exception:
            pass
        time.sleep(0.25)
    return False


def probe(port: int, path: str = "/health") -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=2) as response:
            return response.status == 200
    except Exception:
        return False


def wait_for(port: int, mission_id: str, predicate, *, timeout_s: float = 60.0) -> dict:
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


def write_service(workspace: str, bind_port: int) -> str:
    project = os.path.join(workspace, "proj")
    os.makedirs(project, exist_ok=True)
    path = os.path.join(project, "svc.py")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "class H(BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        self.send_response(200); self.end_headers(); self.wfile.write(b'ok')\n"
            "    def log_message(self, *a):\n"
            "        pass\n"
            f"HTTPServer(('127.0.0.1', {bind_port}), H).serve_forever()\n"
        )
    return path


def main() -> int:
    work = tempfile.mkdtemp(prefix="am-managed-")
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
            {"action": "device.server.start", "decision": "ask"},
            {"action": "device.server.stop", "decision": "allow"},
        ], "default_decision": "deny"}, handle)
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
        "ACTIONMESH_MISSION_READINESS_S": "10",
        "ACTIONMESH_DEVICE_ID": "laptop-managed",
        "PYTHONPATH": REPO,
    }
    EVIDENCE["profile"] = work
    EVIDENCE["api_port"] = str(api_port)
    EVIDENCE["service_port"] = str(svc_port)

    backend = subprocess.Popen(
        [PY_BIN, "-m", "uvicorn", "actionmesh.api:app", "--host", "127.0.0.1",
         "--port", str(api_port)],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=REPO,
    )
    try:
        if not wait_ready(api_port):
            check(0, "backend ready", False, "never became ready")
            return 1
        check(0, "backend ready", True, f":{api_port}")

        check(1, "service is absent before anything starts", not probe(svc_port))

        # -- 1. register the project and the disposable service -----------------
        status, project = req("POST", api_port, "/api/v1/projects",
                              {"name": "managed-acceptance", "path": "proj"})
        check(1, "project registered", status == 200, str(status))
        project_id = project.get("project_id", "")
        EVIDENCE["project_id"] = project_id
        for scope in ("device.server.read", "device.server.control"):
            status, _ = req("POST", api_port, "/consents",
                            {"actor_id": ACTOR, "scope": scope, "max_risk": "high",
                             "reason": "managed-service acceptance"})
            check(1, f"consent {scope}", status == 200, str(status))
        status, service = req(
            "POST", api_port, f"/api/v1/projects/{project_id}/services",
            {"name": "managed-svc", "command": "python3", "arguments": ["svc.py"],
             "working_directory": "", "port": svc_port,
             "health_path": "/health", "expected_status": 200},
        )
        check(1, "disposable service registered", status == 200, str(status))
        service_id = (service or {}).get("service_id", "")
        EVIDENCE["service_id"] = service_id

        # -- 2. start it *through the registered capability* --------------------
        status, mission = req("POST", api_port, "/voiceos/missions", {
            "objective": "keep managed-svc answering", "resources": ["managed-svc"],
            "success_conditions": [{"kind": "http_service"}],
            # The initial start is a repair dispatch and spends an attempt, so a mission that
            # must start the service *and* repair it later needs budget for both.
            "recovery": "approval_required", "max_repairs": 4,
            "project_id": project_id,
        })
        check(1, "mission created", status == 200, str(status))
        mission_id = mission.get("mission_id", "")
        EVIDENCE["mission_id"] = mission_id

        # The start goes through the same mission-driven repair path the recovery uses:
        # the mission observes the service absent, proposes a start, and a person approves
        # it. That is the path under test, rather than a side channel beside it.
        body = wait_for(api_port, mission_id,
                        lambda b: b["mission"]["state"] == "waiting_approval", timeout_s=70)
        parked = body.get("pending_actions") or []
        check(2, "a start proposal parked for approval", bool(parked),
              body.get("mission", {}).get("state", ""))
        if not parked:
            return 1
        start_action = parked[0]
        EVIDENCE["start_action"] = start_action
        approvals = req("GET", api_port, "/approvals")[1]
        waiting = next((entry for entry in approvals if any(
            candidate.get("action_id") == start_action
            for candidate in entry.get("actions", [])
        )), None)
        check(3, "the approval is real and names the action", waiting is not None, start_action)
        EVIDENCE["start_execution"] = (waiting or {}).get("execution_id", "")
        check(11, "service is still absent before the approval", not probe(svc_port))

        status, approved = req("POST", api_port, "/approvals", {
            "action_id": start_action, "status": "approved",
            "execution_id": EVIDENCE["start_execution"],
        })
        check(4, "initial approval accepted", status == 200,
              str((approved.get("execution") or {}).get("state")))

        # -- 4/5. the agent owns it, and its identity and health verify ---------
        deadline = time.time() + 45
        owned: dict = {}
        while time.time() < deadline:
            status, observed = req("POST", api_port, "/execute", {
                "graph": {"nodes": [
                    {"node_id": "one", "action": {
                        "type": "device.server.status",
                        "parameters": {"name": "managed-svc"}}},
                    {"node_id": "end", "node_type": "end", "depends_on": ["one"]},
                ]},
                "actor": {"id": ACTOR},
            })
            if status == 200 and observed.get("state") == "success":
                nodes = observed.get("nodes") or {}
                row = ((nodes.get("one") or {}).get("result") or {})
                servers = row.get("servers") or []
                if servers and servers[0].get("process_id"):
                    owned = servers[0]
                    break
            time.sleep(0.5)
        check(4, "the agent's registry owns the process",
              bool(owned.get("process_id")), str(owned.get("process_id", "")))
        EVIDENCE["process_id"] = str(owned.get("process_id", ""))
        check(5, "the process is running under that identity",
              str(owned.get("state")) == "running", str(owned.get("state")))
        check(5, "HTTP health is real", probe(svc_port))

        body = wait_for(api_port, mission_id,
                        lambda b: b["mission"]["verdict"] == "met", timeout_s=45)
        check(6, "the mission reaches MET", body["mission"]["verdict"] == "met",
              str(body["mission"].get("reason", ""))[:60])

        # -- 7/8. stop the tracked process, and observe the violation -----------
        status, stopped = req("POST", api_port, "/execute", {
            "graph": {"nodes": [
                {"node_id": "one", "action": {
                    "type": "device.server.stop",
                    # `device.server.stop` names the *server*, not a process id: the
                    # registry owns the mapping, and a stop by id would be a second way
                    # to address a child that only the agent may signal.
                    "parameters": {"name": "managed-svc"}}},
                {"node_id": "end", "node_type": "end", "depends_on": ["one"]},
            ]},
            "actor": {"id": ACTOR},
        })
        stop_nodes = ((stopped.get("nodes") or {}).get("one") or {})
        if stopped.get("state") == "waiting_permission":
            # A stop is HIGH risk, and this policy allows it without opting into high
            # risk — so the engine parks it for a person, exactly as it would for any
            # other HIGH action. Approving here is the ordinary path, not a shortcut
            # around policy: weakening the policy to let the script through would be.
            pending = req("GET", api_port, "/approvals")[1]
            entry = next((item for item in pending if any(
                candidate.get("action_id") == stop_nodes.get("action_id")
                for candidate in item.get("actions", [])
            )), None)
            if entry is None:
                entry = pending[0] if pending else None
            if entry is not None:
                stop_action = entry["actions"][0]["action_id"]
                status, stopped = req("POST", api_port, "/approvals", {
                    "action_id": stop_action, "status": "approved",
                    "execution_id": entry["execution_id"],
                })
                resumed = stopped.get("execution") or {}
                status, stopped = 200 if str(resumed.get("state")) in {
                    "success", "succeeded"} else status, resumed
                stop_nodes = ((stopped.get("nodes") or {}).get("one") or {})
        check(7, "the tracked process stops through the capability",
              status == 200 and stopped.get("state") == "success",
              f"{status} state={stopped.get('state')} err="
              f"{(stop_nodes.get('error') or stopped.get('error') or '')[:110]}")
        check(7, "HTTP is no longer answering", not probe(svc_port))
        body = wait_for(api_port, mission_id,
                        lambda b: b["mission"]["verdict"] == "violated", timeout_s=60)
        check(8, "the mission observes VIOLATED", body["mission"]["verdict"] == "violated",
              str(body["mission"].get("verdict")))

        # -- 9/10/11. a proposal, a real approval, and no side effect yet -------
        body = wait_for(api_port, mission_id,
                        lambda b: bool(b.get("pending_actions")), timeout_s=70)
        repair_actions = body.get("pending_actions") or []
        # Read the count while the repair is parked: this is the state an approval must
        # not have changed yet. Sampling it later measures the repair itself.
        repairs_before = int(body["mission"].get("repairs", 0))
        check(9, "an eligible recovery proposal exists", bool(repair_actions),
              str(repair_actions[:1]))
        if not repair_actions:
            return 1
        repair_action = repair_actions[0]
        EVIDENCE["repair_action"] = repair_action
        approvals = req("GET", api_port, "/approvals")[1]
        repair_waiting = next((entry for entry in approvals if any(
            candidate.get("action_id") == repair_action
            for candidate in entry.get("actions", [])
        )), None)
        check(10, "the repair approval is real", repair_waiting is not None, repair_action)
        EVIDENCE["repair_execution"] = (repair_waiting or {}).get("execution_id", "")
        # Give any wrongly-dispatched effect time to appear before asserting absence.
        time.sleep(3.0)
        check(11, "service is still down before the repair approval", not probe(svc_port))

        EVIDENCE["repairs_before"] = str(repairs_before)

        # -- 12..17. approve, revalidate, dispatch, own, verify, MET ------------
        status, approved = req("POST", api_port, "/approvals", {
            "action_id": repair_action, "status": "approved",
            "execution_id": EVIDENCE["repair_execution"],
        })
        execution = approved.get("execution") or {}
        check(12, "the repair approval is accepted", status == 200, str(status))
        check(13, "the resume re-validated and dispatched",
              str(execution.get("state")) in {"success", "succeeded"},
              str(execution.get("state")))
        EVIDENCE["repair_result_execution"] = str(execution.get("execution_id", ""))

        deadline = time.time() + 45
        reowned: dict = {}
        while time.time() < deadline:
            status, observed = req("POST", api_port, "/execute", {
                "graph": {"nodes": [
                    {"node_id": "one", "action": {
                        "type": "device.server.status",
                        "parameters": {"name": "managed-svc"}}},
                    {"node_id": "end", "node_type": "end", "depends_on": ["one"]},
                ]},
                "actor": {"id": ACTOR},
            })
            if status == 200 and observed.get("state") == "success":
                row = ((observed.get("nodes") or {}).get("one") or {}).get("result") or {}
                servers = row.get("servers") or []
                current = [s for s in servers if str(s.get("state")) == "running"]
                if current:
                    reowned = current[0]
                    break
            time.sleep(0.5)
        check(15, "the same registry recognizes the new process",
              bool(reowned.get("process_id")), str(reowned.get("process_id", "")))
        EVIDENCE["new_process_id"] = str(reowned.get("process_id", ""))
        check(16, "the new process is running and healthy",
              str(reowned.get("state")) == "running" and probe(svc_port),
              str(reowned.get("state")))
        # A repair is verified by the independent re-observation the resume schedules,
        # not by the execution it just ran. Wait for that to settle rather than reading
        # the mission's verdict the instant the approval returns.
        body = wait_for(api_port, mission_id,
                        lambda b: b["mission"]["verdict"] == "met"
                        or b["mission"]["state"] == "escalated", timeout_s=70)
        check(17, "the mission reaches MET again", body["mission"]["verdict"] == "met",
              f"{body['mission']['verdict']} {str(body['mission'].get('reason',''))[:50]}")

        # -- 18. exactly one dispatch, one attempt ------------------------------
        repairs_after = int(body["mission"].get("repairs", 0))
        # The mission dispatched exactly two repairs in this run: the initial start, and
        # this repair. Each is one attempt, and each is one durable attempt record — the
        # second must not add a third, which is what a duplicate dispatch or a
        # re-reservation while parked would look like.
        attempts = body.get("attempts") or []
        check(18, "one attempt per dispatch, and no more",
              repairs_after == 2 and len(attempts) == 2,
              f"repairs {repairs_before} -> {repairs_after}, {len(attempts)} attempt(s)")

        # -- 19. a receipt, bound to this run --------------------------------
        status, receipts = req(
            "GET", api_port, f"/voiceos/missions/{mission_id}/receipts"
        )
        issued = (receipts or {}).get("receipts") or []
        check(19, "a recovery receipt is persisted", bool(issued),
              f"{len(issued)} receipt(s)")
        if issued:
            from actionmesh.core.audit.recovery_receipt import (
                RecoveryReceipt,
                validate,
            )
            verdict = validate(RecoveryReceipt.from_dict(issued[0]))
            check(19, "the receipt verifies", verdict.ok, verdict.reason)
            check(19, "the receipt names this mission",
                  issued[0].get("mission_id") == mission_id,
                  str(issued[0].get("mission_id")))
            EVIDENCE["receipt_id"] = str(issued[0].get("receipt_id", ""))

        # -- 20. monitoring continues ------------------------------------------
        time.sleep(4.0)
        status, later = req("GET", api_port, f"/voiceos/missions/{mission_id}")
        # A due mission's next-observation time is momentarily absent because it is due
        # now; the durable signal is that the mission is not terminal and its verdict is
        # met, with the coordinator still cycling.
        runtime = req("GET", api_port, "/voiceos/runtime")[1]
        check(20, "monitoring continues",
              later["mission"]["state"] in {"active", "observing"}
              and later["mission"]["verdict"] == "met"
              and bool((runtime.get("coordinator") or {}).get("last_cycle_at")),
              f"{later['mission']['state']}/{later['mission']['verdict']}")
    finally:
        backend.terminate()
        try:
            backend.wait(timeout=15)
        except subprocess.TimeoutExpired:
            backend.kill()
        # The child is spawned as `python3 svc.py`, so its command line carries the
        # relative name and not this profile's absolute path — matching the marker
        # against `ps` never found it and left a child running after every pass. The
        # working directory is unique to this run and cannot be shared, so it gates.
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
    print("\nEVIDENCE " + json.dumps(EVIDENCE, indent=2, sort_keys=True))
    print(f"\n{passed}/{len(RESULTS)} checks passed")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())