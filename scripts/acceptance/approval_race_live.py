"""G03 — two real backends, one shared profile, one approval fired at both at once.

The requirement is not a label. Two actual backend processes share one durable store
(one ``ACTIONMESH_DATABASE_URL``, one audit DB, one missions DB, all derived from one
tempdir). They both observe the same parked repair. A person approves that same
``action_id`` on both backends *simultaneously*. Exactly one decision may be taken and
exactly one effect may happen.

What is asserted, as counts:

* exactly one ``POST /approvals`` returns 200 and exactly one is refused (409);
* the managed service is started exactly once — one running process for the name, one
  OS process whose working directory is this run's profile;
* the audit chain holds exactly one ``node.started`` dispatch for the approved
  ``action_id``.

Every id printed belongs to this run. Cleanup is in a ``finally`` and kills only
children whose ``lsof`` cwd is this run's tempdir — never by name or port.
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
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
    """One HTTP call. Returns (status, json). A non-JSON error body is kept, not lost."""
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

def wait_for_park(port_a: int, port_b: int, mission_id: str, *, timeout_s: float = 90.0) -> dict:
    """Wait until the mission has parked a repair, whichever backend observes it."""
    deadline = time.time() + timeout_s
    last: dict = {}
    while time.time() < deadline:
        for port in (port_a, port_b):
            status, body = req("GET", port, f"/voiceos/missions/{mission_id}")
            if status == 200 and body.get("pending_actions"):
                return body
            if status == 200:
                last = body
        time.sleep(0.5)
    return last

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

def svc_processes_for(profile_dir: str) -> list[int]:
    """PIDs of svc.py children whose cwd is inside this run's profile directory."""
    real = os.path.realpath(profile_dir)
    found: list[int] = []
    try:
        listing = subprocess.run(
            ["ps", "-Ao", "pid=,command="], capture_output=True, text=True, timeout=20
        ).stdout
    except Exception:
        return found
    for line in listing.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2 or "svc.py" not in parts[1]:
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

def launch(env: dict[str, str], port: int, log_path: str) -> subprocess.Popen:
    # `Popen` duplicates the descriptor into the child, so the parent's handle can be
    # closed as soon as it returns; the child keeps writing to the log.
    with open(log_path, "w", encoding="utf-8") as handle:
        return subprocess.Popen(
            [PY_BIN, "-m", "uvicorn", "actionmesh.api:app", "--host", "127.0.0.1",
             "--port", str(port)],
            env=env, stdout=handle, stderr=subprocess.STDOUT, cwd=REPO,
        )

def stop(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()

def dispatch_rows(executions_db: str, action_id: str) -> list[tuple[str, int, str]]:
    """(process_id, pid, state) the agent's durable ledger recorded for this action.

    Read from the shared execution store, not through a backend's ``/execute`` status
    call: a status call would run another execution and append to the audit chain,
    which is exactly the cross-process write under scrutiny here. The ledger is the
    registry's own durable record — a second start of the same action overwrites it,
    and two different actions starting the same name would leave two rows.
    """
    if not os.path.exists(executions_db):
        return []
    connection = sqlite3.connect(executions_db)
    try:
        rows = connection.execute(
            "SELECT process_id, pid, state FROM agent_dispatch WHERE action_id = ?",
            (action_id,),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        connection.close()
    return [(str(r[0]), int(r[1] or 0), str(r[2])) for r in rows]

def audit_dispatch_count(audit_db: str, action_id: str) -> tuple[int, int]:
    """(node.started records naming this action_id, node.started records total)."""
    if not os.path.exists(audit_db):
        return 0, 0
    connection = sqlite3.connect(audit_db)
    try:
        rows = connection.execute(
            "SELECT payload FROM audit_records WHERE result = 'node.started'"
        ).fetchall()
    finally:
        connection.close()
    total = 0
    matching = 0
    for (payload,) in rows:
        total += 1
        try:
            if json.loads(payload).get("action_id") == action_id:
                matching += 1
        except ValueError:
            continue
    return matching, total

def main() -> int:
    work = tempfile.mkdtemp(prefix="am-approval-race-")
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

    audit_db = os.path.join(data, "audit.db")
    base_env = {
        **os.environ,
        "ACTIONMESH_AGENT": "1",
        "ACTIONMESH_ALLOW_SHELL": "1",
        "ACTIONMESH_ALLOWED_COMMANDS": f"python3,{PY_BIN}",
        "ACTIONMESH_WORKSPACE_ROOT": workspace,
        # One profile: both backends point at the same three durable stores.
        "ACTIONMESH_AUDIT_DB": audit_db,
        "ACTIONMESH_VOICEOS_DB": os.path.join(data, "voiceos.db"),
        "ACTIONMESH_DATABASE_URL": "sqlite:///" + os.path.join(data, "executions.db"),
        "ACTIONMESH_POLICY_FILE": policy,
        "ACTIONMESH_MISSION_INTERVAL_S": "1",
        "ACTIONMESH_MISSION_READINESS_S": "10",
        "ACTIONMESH_DEVICE_ID": "laptop-managed",
        "PYTHONPATH": REPO,
    }
    port_a = free_port()
    port_b = free_port()
    EVIDENCE["profile"] = work
    EVIDENCE["backend_a"] = str(port_a)
    EVIDENCE["backend_b"] = str(port_b)
    EVIDENCE["service_port"] = str(svc_port)

    a: subprocess.Popen | None = None
    b: subprocess.Popen | None = None
    try:
        # -- 1. Backend A: a project, a disposable service, an approval-required mission
        a = launch(base_env, port_a, os.path.join(work, "backend-a.log"))
        if not wait_ready(port_a):
            check("1", "backend A ready", False, "never became ready")
            return 1
        check("1", "backend A ready", True, f":{port_a}")

        status, project = req("POST", port_a, "/api/v1/projects",
                              {"name": "approval-race", "path": "proj"})
        project_id = (project or {}).get("project_id", "")
        check("1", "project registered", status == 200 and bool(project_id), str(status))
        EVIDENCE["project_id"] = project_id

        for scope in ("device.server.read", "device.server.control"):
            status, _ = req("POST", port_a, "/consents",
                            {"actor_id": ACTOR, "scope": scope, "max_risk": "high",
                             "reason": "approval-race acceptance"})
            check("1", f"consent {scope}", status == 200, str(status))

        status, service = req(
            "POST", port_a, f"/api/v1/projects/{project_id}/services",
            {"name": "race-svc", "command": "python3", "arguments": ["svc.py"],
             "working_directory": "", "port": svc_port,
             "health_path": "/health", "expected_status": 200},
        )
        check("1", "disposable service registered", status == 200,
              f"{status} {(service or {}).get('service_id','')}")

        status, mission = req("POST", port_a, "/voiceos/missions", {
            "objective": "keep race-svc answering", "resources": ["race-svc"],
            "success_conditions": [{"kind": "http_service"}],
            "recovery": "approval_required", "max_repairs": 4, "project_id": project_id,
        })
        mission_id = (mission or {}).get("mission_id", "")
        check("1", "approval-required mission created",
              status == 200 and bool(mission_id), f"{status} {mission_id}")
        EVIDENCE["mission_id"] = mission_id

        # -- 2. Wait for the repair to park; record its action and execution ids
        parked = wait_for_park(port_a, port_a, mission_id)
        pending = parked.get("pending_actions") or []
        check("2", "a repair parked for approval", bool(pending), str(pending[:1]))
        if not pending:
            return 1
        action_id = pending[0]
        EVIDENCE["action_id"] = action_id
        entry = next(
            (row for row in req("GET", port_a, "/approvals")[1]
             if any(c.get("action_id") == action_id for c in row.get("actions", []))),
            None,
        )
        execution_id = (entry or {}).get("execution_id", "")
        check("2", "the approval names a real execution", bool(execution_id), execution_id)
        EVIDENCE["execution_id"] = execution_id
        check("2", "service absent before any approval", not svc_processes_for(work),
              f"{len(svc_processes_for(work))} svc process(es)")

        # -- 3. Start backend B on the SAME profile while A keeps running
        b = launch(base_env, port_b, os.path.join(work, "backend-b.log"))
        if not wait_ready(port_b):
            check("3", "backend B ready on the shared profile", False, "never became ready")
            return 1
        check("3", "backend B ready on the shared profile", True, f":{port_b}")
        # Both backends must now offer the same parked approval: that is what makes the
        # next step a race between two real processes and not one process twice.
        b_action = next(
            (c["action_id"] for row in req("GET", port_b, "/approvals")[1]
             for c in row.get("actions", []) if c.get("action_id") == action_id),
            "",
        )
        check("3", "backend B restores the same parked approval", b_action == action_id,
              b_action or "not listed")

        # -- 4. Fire the SAME approval at both backends at once
        results: list[tuple[int, int, dict]] = []
        barrier = threading.Barrier(2, timeout=30)
        lock = threading.Lock()

        def fire(port: int) -> None:
            try:
                barrier.wait()
                status, body = req("POST", port, "/approvals", {
                    "action_id": action_id, "status": "approved",
                    "execution_id": execution_id,
                })
            except Exception as exc:  # recorded, not swallowed
                status, body = -1, {"_error": f"{type(exc).__name__}: {exc}"}
            with lock:
                results.append((port, status, body))

        threads = [threading.Thread(target=fire, args=(port,)) for port in (port_a, port_b)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        for port, status, body in sorted(results):
            print(f"  backend :{port}  ->  {status}  {json.dumps(body)[:220]}")
        EVIDENCE["responses"] = [
            {"port": port, "status": status} for port, status, _ in sorted(results)
        ]

        # -- 5. Exactly one 200 and exactly one refusal
        statuses = [status for _, status, _ in results]
        check("5", "exactly one approval was accepted (200)",
              statuses.count(200) == 1, f"statuses {statuses}")
        check("5", "exactly one approval was refused (409)",
              statuses.count(409) == 1, f"statuses {statuses}")
        for port, status, body in results:
            if status not in (200, 409):
                # A 500 here is a real defect, not a race outcome. Surface it verbatim.
                check("5", f"backend :{port} answered 200/409", False,
                      f"{status}: {json.dumps(body)[:300]}")

        # Let the (single) resumed dispatch finish starting its child.
        time.sleep(6.0)

        # -- 6. Exactly one running managed process for the service name
        # (a) The agent's own durable ledger: one row for this action, one live pid.
        # Re-reading the world after the dispatch, with no second execution.
        executions_db = os.path.join(data, "executions.db")
        rows = dispatch_rows(executions_db, action_id)
        running_rows = [r for r in rows if r[2] == "running" and r[1] > 0]
        check("6", "the durable ledger records exactly one dispatch of this action",
              len(rows) == 1, f"{len(rows)} row(s): {rows}")
        check("6", "exactly one running managed process for the name",
              len(running_rows) == 1, f"{[r[0] for r in running_rows]}")
        EVIDENCE["ledger_rows"] = [{"process_id": r[0], "pid": r[1], "state": r[2]}
                                   for r in rows]

        # (b) Independent of any store: how many OS children this run actually spawned.
        live_pids = svc_processes_for(work)
        check("6", "exactly one OS process started from this profile",
              len(live_pids) == 1, f"{len(live_pids)} pid(s): {live_pids}")
        EVIDENCE["svc_pids"] = live_pids

        # -- 7. Exactly one dispatch in the audit chain for this action
        matching, total = audit_dispatch_count(audit_db, action_id)
        check("7", "exactly one node.started dispatch for the approved action",
              matching == 1, f"{matching} for this action ({total} node.started total)")
        EVIDENCE["dispatch_records_for_action"] = matching
        EVIDENCE["dispatch_records_total"] = total

        # -- Cross-backend audit integrity (reported, not asserted into a false pass).
        # Two processes keep independent in-memory audit tails while sharing one SQLite
        # chain. A shared-file append can raise `IntegrityError: UNIQUE constraint
        # failed: audit_records.seq` when both compute the same next seq. This is a
        # real cross-process defect in the deployed shape, not a G03 assertion — G03's
        # dispatch count above is read straight from the durable chain.
        integrity: dict[str, object] = {}
        for label, port in (("a", port_a), ("b", port_b)):
            status, verify = req("GET", port, "/audit/verify")
            integrity[label] = {"status": status, "ok": (verify or {}).get("ok"),
                                "problem": (verify or {}).get("problem", "")}
        EVIDENCE["chain_verify"] = integrity
        collided = any(
            item["status"] != 200 or item["ok"] is False for item in integrity.values()
        )
        if collided:
            print("  NOTE: audit chain integrity diverged across two backends sharing "
                  f"one file: {json.dumps(integrity)}")
        EVIDENCE["audit_chain_diverged"] = collided
        return 0 if all(ok for _, ok, _ in RESULTS) else 1
    finally:
        # Stop accepting work, then kill only children that belong to THIS run.
        stop(b) if b is not None else None
        stop(a) if a is not None else None
        for pid in svc_processes_for(work):
            with contextlib.suppress(ValueError, ProcessLookupError, PermissionError):
                os.kill(pid, 15)
        with contextlib.suppress(Exception):
            time.sleep(0.5)
            for pid in svc_processes_for(work):
                with contextlib.suppress(ValueError, ProcessLookupError, PermissionError):
                    os.kill(pid, 9)

if __name__ == "__main__":
    sys.exit(main())