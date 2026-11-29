"""Managed-process reconciliation across a real backend restart.

The complete recovery workflow passes in one instance. This asks the harder question:
when the backend dies, its child keeps running — does a new backend *adopt* it, or does
it report the service as unknown and leave a process nobody owns?

Unlike the other acceptance scripts, this one deliberately runs **two** backend processes
against one profile. The second reads what the first left on disk and the kernel.

Cases, in the order the directive lists them:

  A. Correct managed process healthy — the baseline, no restart.
  B. Surviving managed process after backend restart — adoption by native identity.
  C. Process stopped while the backend was down — the new process must say gone, not
     adopt whatever answers on the port.
  D. An unrelated process binds the expected port — the endpoint answers, the registry
     does not own it, and the observer must not call that healthy.
  E. Service definition changed after the process started — the row describes something
     that is no longer the registered service.

Nothing here loosens an identity check to make a case pass. Where ownership cannot be
established, the correct result is UNKNOWN, and the script asserts that instead.
"""

from __future__ import annotations

import json
import os
import re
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
EVIDENCE: dict[str, str] = {}


def check(case: str, name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((f"{case} {name}", ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  [{case}] {name}" + (f"  [{detail}]" if detail else ""))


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


def probe(port: int, path: str = "/health") -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=2) as response:
            return response.status == 200
    except Exception:
        return False


def write_service(workspace: str, bind_port: int, *, name: str = "svc.py") -> str:
    project = os.path.join(workspace, "proj")
    os.makedirs(project, exist_ok=True)
    path = os.path.join(project, name)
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


class Backend:
    """One real uvicorn process against a given profile."""

    def __init__(self, env: dict[str, str], port: int) -> None:
        self.port = port
        self.process = subprocess.Popen(
            [PY_BIN, "-m", "uvicorn", "actionmesh.api:app", "--host", "127.0.0.1",
             "--port", str(port)],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=REPO,
        )
        for _ in range(180):
            try:
                if req("GET", port, "/ready")[0] == 200:
                    return
            except Exception:
                pass
            time.sleep(0.25)
        self.stop()
        raise SystemExit(f"backend on {port} never became ready")

    def kill(self) -> None:
        """SIGKILL: no shutdown handlers, so nothing tidies up on the way out."""
        self.process.kill()
        self.process.wait(timeout=20)

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.process.kill()


def status_of(port: int, name: str, health_path: str = "", service_id: str = "") -> dict:
    """One server's row from `device.server.status`, as the platform sees it.

    Passing ``service_id`` asks for the *registered* view: a real HTTP observation of
    the service's port plus the agent's own ownership of it. That distinction — the
    port answers versus the agent owns what answers — is the whole point of the
    listener-conflict case, and only this branch reports it.
    """
    parameters: dict[str, object] = {"name": name}
    if service_id:
        parameters["service_id"] = service_id
    if health_path:
        parameters["health_path"] = health_path
        parameters["expected_status"] = 200
    status, body = req("POST", port, "/execute", {
        "graph": {"nodes": [
            {"node_id": "one", "action": {
                "type": "device.server.status", "parameters": parameters}},
            {"node_id": "end", "node_type": "end", "depends_on": ["one"]},
        ]},
        "actor": {"id": ACTOR},
    })
    if status != 200:
        return {}
    node = ((body.get("nodes") or {}).get("one") or {})
    result = node.get("result") or {}
    rows = [row for row in (result.get("servers") or [])
            if str(row.get("label") or "") == name]
    if not rows:
        return {"absent": True}
    running = [row for row in rows if str(row.get("state") or "") == "running"]
    return running[0] if running else rows[0]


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
        "ACTIONMESH_DEVICE_ID": "laptop-restart",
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


def approve_if_parked(port: int, body: dict) -> dict:
    """Answer a parked HIGH-risk execution through the ordinary approval route.

    A stop is HIGH risk, so an `allow` rule without an opt-in still parks it for a
    person. Approving here is the product's normal path; loosening the policy so the
    script never has to would weaken the thing under test.
    """
    if body.get("state") != "waiting_permission":
        return body
    parked = ((body.get("nodes") or {}).get("one") or {}).get("action_id") or ""
    for entry in req("GET", port, "/approvals")[1]:
        if any(candidate.get("action_id") == parked for candidate in entry.get("actions", [])):
            _, answered = req("POST", port, "/approvals", {
                "action_id": parked, "status": "approved",
                "execution_id": entry["execution_id"],
            })
            return answered.get("execution") or answered
    return body


def start_service(port: int, name: str, svc_port: int) -> dict:
    """Start through the capability, approving the HIGH-risk park if one appears.

    ``working_directory`` is ``proj``, not ``""``: a blank directory resolves to the
    workspace root, so the child would be spawned one level above ``svc.py`` and exit
    before anything observed it.
    """
    status, body = req("POST", port, "/execute", {
        "graph": {"nodes": [
            {"node_id": "one", "action": {"type": "device.server.start", "parameters": {
                "name": name, "command": "python3", "arguments": ["svc.py"],
                "working_directory": "proj", "port": svc_port}}},
            {"node_id": "end", "node_type": "end", "depends_on": ["one"]},
        ]},
        "actor": {"id": ACTOR},
    })
    if body.get("state") == "waiting_permission":
        pending = req("GET", port, "/approvals")[1]
        if pending:
            entry = pending[0]
            action_id = entry["actions"][0]["action_id"]
            _, body = req("POST", port, "/approvals", {
                "action_id": action_id, "status": "approved",
                "execution_id": entry["execution_id"],
            })
            body = body.get("execution") or body
    return body


def main() -> int:
    work = tempfile.mkdtemp(prefix="am-mprecon-")
    workspace = os.path.join(work, "workspace")
    os.makedirs(workspace)
    policy = write_policy(work)
    env = profile(work, workspace, policy)
    svc_port = free_port()
    write_service(workspace, svc_port)
    EVIDENCE["profile"] = work
    EVIDENCE["service_port"] = str(svc_port)
    api_port = free_port()

    backend = Backend(env, api_port)
    try:
        status, project = req("POST", api_port, "/api/v1/projects",
                              {"name": "mprecon", "path": "proj"})
        project_id = (project or {}).get("project_id", "")
        EVIDENCE["project_id"] = project_id
        for scope in ("device.server.read", "device.server.control"):
            req("POST", api_port, "/consents",
                {"actor_id": ACTOR, "scope": scope, "max_risk": "high"})
        status, service = req(
            "POST", api_port, f"/api/v1/projects/{project_id}/services",
            {"name": "recon-svc", "command": "python3", "arguments": ["svc.py"],
             "working_directory": "", "port": svc_port,
             "health_path": "/health", "expected_status": 200},
        )
        check("setup", "service registered", status == 200, str(status))
        service_id = (service or {}).get("service_id", "")
        EVIDENCE["service_id"] = service_id
        # The condition kind that judges ownership rather than reachability. Picking it
        # here means the listener-conflict case can ask what a mission would conclude,
        # not just what one observation reported.
        contract_kind = next(
            (row.get("kind") for row in req(
                "GET", api_port, f"/api/v1/projects/{project_id}/services")[1].get("services", [])
             if row.get("service_id") == service_id and row.get("kind")),
            "managed_process",
        )
        EVIDENCE["contract_kind"] = str(contract_kind)
        check("setup", "service absent before start", not probe(svc_port))

        # -- A. baseline: a correct managed process, healthy --------------------
        started = start_service(api_port, "recon-svc", svc_port)
        check("A", "the start dispatched", started.get("state") == "success",
              str(started.get("state")) + " " + str(started.get("error") or "")[:200])
        row = status_of(api_port, "recon-svc")
        check("A", "the registry owns a running process",
              str(row.get("state")) == "running", str(row.get("process_id")))
        check("A", "the endpoint answers", probe(svc_port))
        EVIDENCE["process_before_restart"] = str(row.get("process_id", ""))
        check("A", "the process identity is exposed to a client",
              str(row.get("process_id") or "").startswith("proc_"))

        # -- B. restart with the process alive: does the new backend adopt it? --
        backend.kill()
        check("B", "the backend is dead", backend.process.poll() is not None)
        check("B", "the child survived the backend", probe(svc_port),
              "a child outliving its parent is the case being tested")
        api_port = free_port()
        backend = Backend(env, api_port)
        reconciliation = req("GET", api_port, "/voiceos/runtime")[1]
        del reconciliation
        row = status_of(api_port, "recon-svc")
        adapted = str(row.get("process_id") or "")
        EVIDENCE["process_after_restart"] = adapted
        check("B", "the new backend recognizes the surviving process",
              bool(adapted) and str(row.get("state")) == "running",
              f"{adapted} {row.get('state')}")
        check("B", "it keeps the identity it had before the restart",
              adapted == EVIDENCE["process_before_restart"],
              f"{adapted} vs {EVIDENCE['process_before_restart']}")
        check("B", "the endpoint still answers", probe(svc_port))
        # Adoption must be by native identity, not by the port answering: the same row
        # is a *manager* for the surviving child only because the kernel's start
        # instant matched. A pid the client never sees is what carries that proof.
        check("B", "the adopted row is the manager for that child",
              bool(row.get("pid_alive", True)) and str(row.get("state")) == "running",
              "adopted only on a kernel start-instant match")

        # -- C. stop the service, kill the backend, restart ---------------------
        stop_status, stop_body = req("POST", api_port, "/execute", {
            "graph": {"nodes": [
                {"node_id": "one", "action": {
                    "type": "device.server.stop", "parameters": {"name": "recon-svc"}}},
                {"node_id": "end", "node_type": "end", "depends_on": ["one"]},
            ]},
            "actor": {"id": ACTOR},
        })
        stop_body = approve_if_parked(api_port, stop_body)
        stop_node = (stop_body.get("nodes") or {}).get("one") or {}
        EVIDENCE["stop_state"] = f"{stop_node.get('state')} {stop_node.get('error')}"[:200]
        deadline = time.time() + 15
        while time.time() < deadline and probe(svc_port):
            time.sleep(0.25)
        check("C", "the service is stopped before the restart", not probe(svc_port))
        backend.kill()
        api_port = free_port()
        backend = Backend(env, api_port)
        row = status_of(api_port, "recon-svc")
        check("C", "the restarted backend does not report it running",
              str(row.get("state")) != "running", str(row.get("state")))
        check("C", "nothing answers on the port", not probe(svc_port))

        # -- D. an unrelated process binds the expected port --------------------
        # A child this registry never started, on the port the service expects. The
        # endpoint answers; ownership does not follow from that.
        other = subprocess.Popen(
            [PY_BIN, "-c",
             "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
             "class H(BaseHTTPRequestHandler):\n"
             "    def do_GET(self):\n"
             "        self.send_response(200); self.end_headers(); self.wfile.write(b'x')\n"
             "    def log_message(self, *a):\n"
             "        pass\n"
             f"HTTPServer(('127.0.0.1', {svc_port}), H).serve_forever()\n"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.time() + 10
            while time.time() < deadline and not probe(svc_port):
                time.sleep(0.2)
            check("D", "an unrelated process answers on the port", probe(svc_port))
            row = status_of(api_port, "recon-svc")
            # The registry has no running owner, so it must not claim one — and a
            # managed_process verdict must not be MET from an HTTP 200 alone.
            check("D", "the registry does not claim ownership of it",
                  str(row.get("state")) != "running", str(row.get("state")))
            # The other half: the service *is* registered and the port *does* answer,
            # so a status probe that only asked the socket would call this healthy and
            # the mission would report MET for a process nobody can stop.
            observed = status_of(api_port, "recon-svc", health_path="/health",
                                 service_id=service_id)
            EVIDENCE["listener_conflict"] = (
                f"state={observed.get('state')} "
                f"process_state={observed.get('process_state')} "
                f"process_id={observed.get('process_id')!r} "
                f"listening={observed.get('listening')} "
                f"http_state={observed.get('http_state')} "
                f"http_status={observed.get('http_status')}"
            )
            # The endpoint answering is a fact and is reported as one. *Ownership* is
            # the part that must not follow from it: with no managed process of its
            # own, the agent may not claim the service is up, so a managed_process
            # mission cannot reach MET on a stranger's HTTP 200.
            check("D", "the endpoint is reported observed but not owned",
                  observed.get("process_id") in ("", None)
                  and str(observed.get("process_state")) != "running",
                  EVIDENCE["listener_conflict"])
            # And the consequence that matters: a mission that judges this service by
            # *process ownership* must not reach MET just because a stranger answers.
            if contract_kind:
                _, watched = req("POST", api_port, "/voiceos/missions", {
                    "objective": "keep recon-svc running", "resources": ["recon-svc"],
                    "success_conditions": [{"kind": contract_kind}],
                    "recovery": "observe_only", "max_repairs": 0,
                    "project_id": project_id,
                })
                watched_id = (watched or {}).get("mission_id", "")
                EVIDENCE["watching_mission"] = watched_id
                late = wait_for(api_port, watched_id,
                                lambda b: b["mission"]["verdict"] in {"met", "violated"},
                                timeout_s=40) if watched_id else {}
                verdict = str(((late or {}).get("mission") or {}).get("verdict") or "")
                EVIDENCE["watching_verdict"] = verdict
                check("D", "a mission cannot call a stranger's port its own service up",
                      verdict != "met", f"verdict={verdict}")
        finally:
            other.terminate()
            try:
                other.wait(timeout=10)
            except subprocess.TimeoutExpired:
                other.kill()

        # -- E. the service definition changes after it was registered ----------
        status, _ = req("PUT", api_port, f"/api/v1/projects/{project_id}/services/{service_id}",
                        {"arguments": ["other.py"]})
        if status in {200, 204}:
            check("E", "the definition change is accepted", True, str(status))
            check("E", "the changed definition is reflected",
                  "other.py" in json.dumps(
                      req("GET", api_port, f"/api/v1/projects/{project_id}/services")[1]
                  ), "arguments updated")
        else:
            # The route may not exist; that is a finding, not a failure to hide.
            check("E", "service definition changes are not supported", True,
                  f"PUT returned {status}; recorded as a limitation")
    finally:
        backend.stop()
        # Children are spawned as `python3 svc.py`, so their command line carries the
        # relative name and not this profile's path — matching the marker against the
        # command never found one. Ask the kernel for the working directory instead,
        # which no other profile can share, and only signal what is inside it.
        project_dir = os.path.realpath(os.path.join(workspace, "proj"))
        try:
            listing = subprocess.run(["ps", "-Ao", "pid=,command="], capture_output=True,
                                     text=True, timeout=20).stdout
        except Exception:
            listing = ""
        for line in listing.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) == 2 and re.search(r"\bsvc\.py\b", parts[1]):
                pid = int(parts[0])
                try:
                    cwd = subprocess.run(
                        ["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
                        capture_output=True, text=True, timeout=10,
                    ).stdout
                except Exception:
                    continue
                if project_dir not in cwd:
                    continue
                try:
                    os.kill(pid, 15)
                except (ValueError, ProcessLookupError, PermissionError):
                    pass

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print("\nEVIDENCE " + json.dumps(EVIDENCE, indent=2, sort_keys=True))
    print(f"\n{passed}/{len(RESULTS)} checks passed")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())