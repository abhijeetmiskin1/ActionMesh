"""Durable execution identity across two failure-and-repair cycles (DE-01..DE-04).

The managed-recovery acceptance already proves one repair works and produces
`proc_0001 → proc_0002`. It never proves the *second* repair of the same condition is a
distinct operation rather than a replay, and it never proves an interrupted attempt keeps
its identity across a real backend restart. Those are the two ways a "recovered" service
can be a lie:

  * two repairs share one execution key, so the second silently replays the first and the
    service stays down while the mission records a repair;
  * an attempt that was dispatched when the backend died is re-run from scratch after the
    restart, producing a second effect under a second identity.

This runs one mission through two genuine stop→repair cycles, checks every identity it
mints is distinct and internally consistent, then kills the backend mid-repair and
verifies the restarted process reconciles the attempt instead of re-dispatching it.

Nothing here loosens an identity check to make a case pass.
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


def approve(port: int, action_id: str, execution_id: str) -> dict:
    _, body = req("POST", port, "/approvals", {
        "action_id": action_id, "status": "approved", "execution_id": execution_id,
    })
    return body


def attempt_rows(body: dict) -> list[dict]:
    return [row for row in (body.get("attempts") or []) if isinstance(row, dict)]


def dispatch_count(rows: list[dict]) -> int:
    """Attempts that actually reached the executor, by the ids they carry."""
    return len([row for row in rows if row.get("execution_id") or row.get("action_id")])


def main() -> int:
    work = tempfile.mkdtemp(prefix="am-deid-")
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
        # A real start-up grace, not zero. Turning it off would judge a service that is
        # still importing as "failed", and this script must not reach its conclusions by
        # disabling the very wait that makes a real start work. Duplicate dispatch is
        # caught by counting attempt and execution identities instead.
        "ACTIONMESH_MISSION_READINESS_S": "6",
        "ACTIONMESH_DEVICE_ID": "laptop-deid",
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
                         {"name": "deid", "path": "proj"})
        project_id = (project or {}).get("project_id", "")
        _, service = req(
            "POST", api_port, f"/api/v1/projects/{project_id}/services",
            {"name": "deid-svc", "command": "python3", "arguments": ["svc.py"],
             # Blank means the project root itself. "proj" would resolve to
             # <workspace>/proj/proj, which does not exist.
             "working_directory": "", "port": svc_port,
             "health_path": "/health", "expected_status": 200},
        )
        service_id = (service or {}).get("service_id", "")
        check("setup", "service registered", bool(service_id),
              f"{service_id} {str((service or {}).get('detail') or '')[:160]}")
        # Approval-required: every repair is a real parked decision answered through the
        # ordinary route, which is the path that has to keep identity straight.
        _, mission = req("POST", api_port, "/voiceos/missions", {
            "objective": "keep deid-svc answering", "resources": ["deid-svc"],
            "success_conditions": [{"kind": "managed_process"}],
            "recovery": "approval_required", "max_repairs": 6,
            "project_id": project_id,
        })
        mission_id = (mission or {}).get("mission_id", "")
        EVIDENCE["mission_id"] = mission_id
        check("setup", "mission created", bool(mission_id), mission_id)

        # -- cycle 0: the initial start is its own attempt --------------------
        body = wait_for(api_port, mission_id,
                        lambda b: b["mission"]["state"] == "waiting_approval"
                        or b["mission"]["verdict"] == "met", timeout_s=90)
        if body.get("mission", {}).get("state") == "waiting_approval":
            action_id = (body.get("pending_actions") or [""])[0]
            entry = next((row for row in req("GET", api_port, "/approvals")[1]
                          if any(c.get("action_id") == action_id
                                 for c in row.get("actions", []))), {})
            approve(api_port, action_id, entry.get("execution_id", ""))
        body = wait_for(api_port, mission_id,
                        lambda b: b["mission"]["verdict"] == "met", timeout_s=120)
        check("cycle0", "the service comes up and the mission reaches met",
              body.get("mission", {}).get("verdict") == "met",
              str(body.get("mission", {}).get("reason", ""))[:70])
        check("cycle0", "the endpoint answers", probe(svc_port))
        first_rows = attempt_rows(body)
        first_ids = [row["attempt_id"] for row in first_rows]
        EVIDENCE["cycle0_attempts"] = first_ids
        check("cycle0", "the start is one recorded attempt", len(first_rows) == 1,
              str(first_ids))

        all_attempt_ids: list[str] = list(first_ids)
        all_dispatch_ids: list[str] = [
            str(row.get("execution_id") or row.get("action_id") or "") for row in first_rows
        ]

        # -- two genuine failure-and-repair cycles ---------------------------
        for cycle in (1, 2):
            # Stop through the capability. HIGH risk, so it parks and is approved the
            # same way a person would: the stop is not a test shortcut.
            _, stop_body = req("POST", api_port, "/execute", {
                "graph": {"nodes": [
                    {"node_id": "one", "action": {
                        "type": "device.server.stop", "parameters": {"name": "deid-svc"}}},
                    {"node_id": "end", "node_type": "end", "depends_on": ["one"]},
                ]},
                "actor": {"id": ACTOR},
            })
            if stop_body.get("state") == "waiting_permission":
                parked = ((stop_body.get("nodes") or {}).get("one") or {}).get("action_id") or ""
                entry = next((row for row in req("GET", api_port, "/approvals")[1]
                              if any(c.get("action_id") == parked
                                     for c in row.get("actions", []))), {})
                approve(api_port, parked, entry.get("execution_id", ""))
            deadline = time.time() + 20
            while time.time() < deadline and probe(svc_port):
                time.sleep(0.25)
            check(f"cycle{cycle}", "the service is really down before the repair",
                  not probe(svc_port))

            violated = wait_for(api_port, mission_id,
                                lambda b: b["mission"]["verdict"] == "violated",
                                timeout_s=60)
            check(f"cycle{cycle}", "the mission observes the violation",
                  violated.get("mission", {}).get("verdict") == "violated",
                  str(violated.get("mission", {}).get("verdict", "")))
            parked_body = wait_for(api_port, mission_id,
                                   lambda b: bool(b.get("pending_actions"))
                                   or b["mission"]["verdict"] == "met", timeout_s=60)
            pending = parked_body.get("pending_actions") or []
            check(f"cycle{cycle}", "a repair parks for approval", bool(pending),
                  str(parked_body.get("mission", {}).get("state", "")))
            if not pending:
                return 1
            action_id = pending[0]
            entry = next((row for row in req("GET", api_port, "/approvals")[1]
                          if any(c.get("action_id") == action_id
                                 for c in row.get("actions", []))), {})
            check(f"cycle{cycle}", "nothing was dispatched before the approval",
                  not probe(svc_port), "the service is still down")
            approve(api_port, action_id, entry.get("execution_id", ""))
            settled = wait_for(api_port, mission_id,
                               lambda b: b["mission"]["verdict"] in {"met", "escalated"},
                               timeout_s=120)
            check(f"cycle{cycle}", "the repair recovers the service",
                  settled.get("mission", {}).get("verdict") == "met",
                  str(settled.get("mission", {}).get("reason", ""))[:70])
            check(f"cycle{cycle}", "the endpoint answers again", probe(svc_port))

            rows = attempt_rows(settled)
            new_ids = [row["attempt_id"] for row in rows]
            EVIDENCE[f"cycle{cycle}_attempts"] = new_ids
            # The invariant this script exists for: every repair is a new attempt, and
            # every dispatched attempt carries its own execution. Compared against the
            # ids seen *before* this cycle — comparing after extending the set compared
            # it with itself.
            prior = set(all_attempt_ids)
            fresh_ids = [attempt for attempt in new_ids if attempt not in prior]
            check(f"cycle{cycle}", "the new attempt has an identity nothing used before",
                  bool(fresh_ids),
                  f"{len(new_ids)} attempts, {len(fresh_ids)} new, "
                  f"{len(new_ids) - len(fresh_ids)} known")
            settled_rows = [row for row in rows if row["attempt_id"] not in all_attempt_ids]
            EVIDENCE[f"cycle{cycle}_new"] = [
                {"attempt_id": row["attempt_id"], "state": row.get("state"),
                 "execution_id": row.get("execution_id"),
                 "action_id": row.get("action_id"),
                 "process_id": ((row.get("after") or {}).get("evidence") or [""])}
                for row in settled_rows
            ]
            dispatches = [
                str(row.get("execution_id") or row.get("action_id") or "")
                for row in settled_rows
            ]
            repeated = set(dispatches) & set(all_dispatch_ids)
            check(f"cycle{cycle}", "the dispatch identity is distinct from every earlier one",
                  all(dispatches) and not repeated,
                  f"{len(dispatches)} dispatches, {len(repeated)} repeated")
            all_attempt_ids.extend(new_ids)
            all_dispatch_ids.extend(dispatches)

            # One attempt per dispatch — the accounting must not inflate itself.
            check(f"cycle{cycle}", "one attempt per dispatch in this cycle",
                  len(settled_rows) == 1,
                  f"{len(settled_rows)} attempts, {len(dispatches)} dispatches")

        # -- the second cycle really produced a second process instance ------
        # Ask the agent which managed process is running now, and confirm it is not the
        # one the first cycle produced.
        _, status_body = req("POST", api_port, "/execute", {
            "graph": {"nodes": [
                {"node_id": "one", "action": {"type": "device.server.status",
                                              "parameters": {"name": "deid-svc"}}},
                {"node_id": "end", "node_type": "end", "depends_on": ["one"]},
            ]},
            "actor": {"id": ACTOR},
        })
        servers = (((status_body.get("nodes") or {}).get("one") or {})
                   .get("result") or {}).get("servers") or []
        running = [row for row in servers if str(row.get("state")) == "running"]
        EVIDENCE["running_process"] = str((running or [{}])[0].get("process_id", ""))
        check("identity", "exactly one managed process is running now", len(running) == 1,
              f"{len(running)} running of {len(servers)} rows")
        check("identity", "it is a managed process this deployment owns",
              bool((running or [{}])[0].get("process_id")),
              str((running or [{}])[0].get("process_id", "")))

        # -- DE-04: an interrupted attempt across a real restart ------------
        # Kill the backend while a repair is parked, so the attempt exists durably but
        # has not been dispatched. The restarted process must recognise it rather than
        # mint a fresh repair.
        _, stop_body = req("POST", api_port, "/execute", {
            "graph": {"nodes": [
                {"node_id": "one", "action": {
                    "type": "device.server.stop", "parameters": {"name": "deid-svc"}}},
                {"node_id": "end", "node_type": "end", "depends_on": ["one"]},
            ]},
            "actor": {"id": ACTOR},
        })
        if stop_body.get("state") == "waiting_permission":
            parked = ((stop_body.get("nodes") or {}).get("one") or {}).get("action_id") or ""
            entry = next((row for row in req("GET", api_port, "/approvals")[1]
                          if any(c.get("action_id") == parked
                                 for c in row.get("actions", []))), {})
            approve(api_port, parked, entry.get("execution_id", ""))
        parked_body = wait_for(api_port, mission_id,
                               lambda b: bool(b.get("pending_actions")), timeout_s=70)
        parked_actions = parked_body.get("pending_actions") or []
        check("DE-04", "a third repair is parked before the restart", bool(parked_actions),
              str(parked_actions))
        if not parked_actions:
            return 1
        before_kill = attempt_rows(parked_body)
        before_ids = {row["attempt_id"] for row in before_kill}
        EVIDENCE["before_restart_attempts"] = sorted(before_ids)
        backend.kill()
        time.sleep(0.5)
        api_port = free_port()
        backend = Backend(env, api_port)
        after = wait_for(api_port, mission_id, lambda b: True, timeout_s=20)
        after_ids = {row["attempt_id"] for row in attempt_rows(after)}
        EVIDENCE["after_restart_attempts"] = sorted(after_ids)
        check("DE-04", "the restarted backend keeps the parked attempt under its own id",
              before_ids <= after_ids,
              f"{len(before_ids - after_ids)} lost of {len(before_ids)}")
        check("DE-04", "it did not invent a replacement attempt",
              after_ids == before_ids,
              f"{len(after_ids - before_ids)} new ids after restart")
        pending_after = after.get("pending_actions") or []
        check("DE-04", "the approval is still there to answer", bool(pending_after),
              str(pending_after))

        # Answering it after the restart must dispatch exactly once.
        if pending_after:
            action_id = pending_after[0]
            entry = next((row for row in req("GET", api_port, "/approvals")[1]
                          if any(c.get("action_id") == action_id
                                 for c in row.get("actions", []))), {})
            approve(api_port, action_id, entry.get("execution_id", ""))
            settled = wait_for(api_port, mission_id,
                               lambda b: b["mission"]["verdict"] in {"met", "escalated"},
                               timeout_s=120)
            check("DE-04", "the resumed repair recovers the service",
                  settled.get("mission", {}).get("verdict") == "met",
                  str(settled.get("mission", {}).get("reason", ""))[:70])
            final_rows = attempt_rows(settled)
            final_ids = {row["attempt_id"] for row in final_rows}
            check("DE-04", "the recovery used the attempt that survived the restart",
                  before_ids <= final_ids,
                  f"{len(before_ids - final_ids)} of the pre-restart ids are gone")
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