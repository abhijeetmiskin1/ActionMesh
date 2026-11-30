"""Live restart acceptance for a managed-service recovery.

This is the acceptance the checkpoint names, and the only thing here a unit test cannot
substitute for: a **real backend process**, a **real managed service**, a **real kill**,
and a **second real backend process** against the same profile.

Three placements of the kill, because they leave different things behind:

1. **While the repair is parked for approval.** The execution and its binding must
   survive on disk, and the restarted process must either answer it exactly once or
   close it as interrupted — but a second approval must never start the service.
2. **After the approval was given.** The effect may have landed. The restarted process
   must re-observe and accept a healthy service, not repair it again.
3. **After the effect, before verification.** Same rule: observe, never replay.

Nothing is mocked. The service is a disposable Python HTTP server; the profile is a
temporary directory; the user's data, permissions and installed application are not
touched. Every process this starts is killed by this script.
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
#: The principal the runtime acts as for a mission. Consents are per-actor, so this is
#: the actor the acceptance must grant — not a bypass, the ordinary grant path.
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


def wait_ready(port: int, *, timeout_s: float = 40.0) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            status, _ = req("GET", port, "/ready")
            if status == 200:
                return True
        except Exception:
            pass
        time.sleep(0.25)
    return False


class Backend:
    """One real uvicorn process against a given profile."""

    def __init__(self, env: dict[str, str], port: int) -> None:
        self.port = port
        self.process = subprocess.Popen(
            [PY_BIN, "-m", "uvicorn", "actionmesh.api:app", "--host", "127.0.0.1",
             "--port", str(port)],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=REPO,
        )
        if not wait_ready(port):
            self.stop()
            raise SystemExit(f"backend on {port} never became ready")

    def kill(self) -> None:
        """SIGKILL: no shutdown handlers, no flush, no chance to tidy up."""
        self.process.kill()
        self.process.wait(timeout=20)

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.process.kill()


def profile(workdir: str, workspace: str) -> dict[str, str]:
    data = os.path.join(workdir, "data")
    os.makedirs(data, exist_ok=True)
    policy_path = os.path.join(workdir, "policy.json")
    with open(policy_path, "w", encoding="utf-8") as handle:
        json.dump({"rules": [
            {"action": "device.server.status", "decision": "allow"},
            {"action": "device.server.start", "decision": "ask"},
            {"action": "device.server.stop", "decision": "allow"},
        ]}, handle)
    env = {
        **os.environ,
        "ACTIONMESH_AGENT": "1",
        "ACTIONMESH_ALLOW_SHELL": "1",
        "ACTIONMESH_ALLOWED_COMMANDS": f"python3,{PY_BIN}",
        "ACTIONMESH_WORKSPACE_ROOT": workspace,
        "ACTIONMESH_AUDIT_DB": os.path.join(data, "audit.db"),
        "ACTIONMESH_VOICEOS_DB": os.path.join(data, "voiceos.db"),
        # The execution store path is derived from ACTIONMESH_DATABASE_URL, and the mission
    # store sits beside it — so this single setting is what makes executions and
    # missions durable enough to survive the kill. ACTIONMESH_EXECUTION_DB is not read
    # by anything; setting it would leave both stores in memory and the restart would
    # prove nothing.
    "ACTIONMESH_DATABASE_URL": "sqlite:///" + os.path.join(data, "executions.db"),
        "ACTIONMESH_POLICY_FILE": policy_path,
        "ACTIONMESH_MISSION_INTERVAL_S": "1",
        # Long enough to cover this scenario's own restart, which takes ~9s. A window
        # shorter than the gap it is meant to span does not protect anything.
        "ACTIONMESH_MISSION_READINESS_S": "30",
        "ACTIONMESH_DEVICE_ID": "laptop-live",
        "PYTHONPATH": REPO,
    }
    return env


def write_service(workspace: str, bind_port: int, *, delay_s: float = 0.0) -> str:
    """A disposable server that optionally takes its time binding.

    ``delay_s`` is the window the "kill after the effect" scenario needs: the process
    exists and has been dispatched, but its socket is not yet bound. The service writes a
    *started* marker before it sleeps, so the scenario can wait for a real event instead
    of guessing at a duration.
    """
    project_dir = os.path.join(workspace, "proj")
    os.makedirs(project_dir, exist_ok=True)
    path = os.path.join(project_dir, "svc.py")
    marker = os.path.join(project_dir, "started.marker")
    bound = os.path.join(project_dir, "bound.marker")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(
            "import sys, time\n"
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            f"open({marker!r}, 'w').write('started')\n"
            f"time.sleep({delay_s!r})\n"
            "class H(BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        self.send_response(200); self.end_headers(); self.wfile.write(b'ok')\n"
            "    def log_message(self, *a):\n"
            "        pass\n"
            f"server = HTTPServer(('127.0.0.1', {bind_port}), H)\n"
            # Announced AFTER the socket is bound and listening. The scenario waits
            # for this file, so the kill lands when the effect has provably happened
            # instead of after a duration that happened to be long enough.
            f"open({bound!r}, 'w').write('bound')\n"
            "server.serve_forever()\n"
        )
    return path


def wait_started(workspace: str, *, timeout_s: float = 20.0) -> bool:
    """Whether the service has announced it is running, before it binds.

    A durable event instead of a fixed delay: the scenario kills the backend only after
    the process provably exists, so the kill lands in the intended window on any machine
    rather than only one where 3 seconds happens to be enough.
    """
    marker = os.path.join(workspace, "proj", "started.marker")
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if os.path.exists(marker):
            return True
        time.sleep(0.05)
    return False


def wait_bound(workspace: str, *, timeout_s: float = 30.0) -> bool:
    """Whether the service has announced that its socket is bound and listening.

    This is the event the "kill after the effect" scenario needs. The old version
    waited a fixed three seconds and hoped the service had bound by then — a timing
    assumption that made the scenario's meaning depend on the machine.
    """
    marker = os.path.join(workspace, "proj", "bound.marker")
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if os.path.exists(marker):
            return True
        time.sleep(0.05)
    return False


def service_up(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as response:
            return response.status == 200
    except Exception:
        return False


def wait_verdict(port: int, mission_id: str, want: str, *, timeout_s: float = 40.0) -> dict:
    deadline = time.time() + timeout_s
    last: dict = {}
    while time.time() < deadline:
        status, body = req("GET", port, f"/voiceos/missions/{mission_id}")
        if status == 200:
            last = body
            if body["mission"]["verdict"] == want:
                return body
        time.sleep(0.5)
    return last


def wait_state(port: int, mission_id: str, want: str, *, timeout_s: float = 40.0) -> dict:
    deadline = time.time() + timeout_s
    last: dict = {}
    while time.time() < deadline:
        status, body = req("GET", port, f"/voiceos/missions/{mission_id}")
        if status == 200:
            last = body
            if body["mission"]["state"] == want:
                return body
        time.sleep(0.5)
    return last


def scenario(kill_when: str) -> None:
    """One complete scenario. ``kill_when`` is parked | approved | effect."""
    work = tempfile.mkdtemp(prefix=f"am-rs-live-{kill_when}-")
    workspace = os.path.join(work, "workspace")
    os.makedirs(workspace)
    svc_port = free_port()
    delay = 3.0 if kill_when == "effect" else 0.0
    write_service(workspace, svc_port, delay_s=delay)
    env = profile(work, workspace)
    api_port = free_port()

    backend = Backend(env, api_port)
    try:
        # A project must be a subdirectory of the workspace root: `Workspace.resolve` refuses
        # "." because it confines every path to be *strictly inside*. That is a property
        # of the confinement, not something to work around.
        status, project = req("POST", api_port, "/api/v1/projects",
                              {"name": "rs-live", "path": "proj"})
        check(f"[{kill_when}] project registered", status == 200, str(status))
        project_id = project.get("project_id", "")

        # The mission acts as `voiceos-local`, and a grant is a *concrete* scope for a
        # named actor — so the observer and the repair need real consents. Without them
        # the observation is denied and the mission never reaches a violation, which is
        # the fail-closed behaviour working, not a test setup detail. Only scopes that
        # exist in the catalog are listed; a wildcard is refused by the store itself.
        for scope in ("device.server.read", "device.server.control"):
            status, granted = req(
                "POST", api_port, "/consents",
                {"actor_id": ACTOR, "scope": scope, "max_risk": "high",
                 "reason": "acceptance: let the recovery runtime observe and repair"},
            )
            check(f"[{kill_when}] consent {scope} recorded", status == 200,
                  f"{status} {json.dumps(granted)[:120]}")
        status, _service = req(
            "POST", api_port, f"/api/v1/projects/{project_id}/services",
            {"name": "live-svc", "command": "python3",
             "arguments": ["svc.py"], "working_directory": "",
             "port": svc_port, "health_path": "/health", "expected_status": 200},
        )
        check(f"[{kill_when}] service registered", status in {200, 201}, str(status))

        status, mission = req(
            "POST", api_port, "/voiceos/missions",
            {"objective": "keep live-svc healthy", "resources": ["live-svc"],
             "success_conditions": [{"kind": "http_service"}],
             "recovery": "approval_required", "max_repairs": 2,
             "project_id": project_id},
        )
        if status != 200:
            check(f"[{kill_when}] mission created", False, json.dumps(mission)[:200])
            return
        mission_id = mission["mission_id"]
        check(f"[{kill_when}] mission created", mission["state"] == "active", mission["state"])
        check(f"[{kill_when}] service is down to begin", not service_up(svc_port), "")

        # The coordinator observes a violation and parks a repair for approval.
        body = wait_state(api_port, mission_id, "waiting_approval", timeout_s=45)
        parked = body.get("pending_actions") or []
        check(f"[{kill_when}] a repair is parked for approval", bool(parked), str(body.get("mission", {}).get("state")))
        if not parked:
            return
        action_id = parked[0]
        approvals = req("GET", api_port, "/approvals")[1]
        waiting = next((entry for entry in approvals if any(
            candidate.get("action_id") == action_id for candidate in entry.get("actions", [])
        )), None)
        check(f"[{kill_when}] the approval is real and reachable", waiting is not None, action_id)
        execution_id = waiting["execution_id"] if waiting else ""

        if kill_when == "parked":
            backend.kill()
            backend = Backend(env, api_port)
            # Exactly one decision may land, and it must be against the surviving
            # execution or refused — never a second start.
            status, answer = req(
                "POST", api_port, "/approvals",
                {"action_id": action_id, "status": "approved", "execution_id": execution_id},
            )
            check(f"[{kill_when}] post-restart approval is answered or refused, not ignored",
                  status in {200, 404, 409}, f"{status} {json.dumps(answer)[:160]}")
            if status == 200:
                body = wait_verdict(api_port, mission_id, "met", timeout_s=45)
                check(f"[{kill_when}] the service came up after the approval",
                      body.get("mission", {}).get("verdict") == "met",
                      str(body.get("mission", {}).get("verdict")))
            else:
                detail = str(answer.get("detail", ""))
                check(f"[{kill_when}] the refusal explains itself",
                      bool(detail), detail[:120])
            # Either way, a *second* approval of the same action must not act again.
            again_status, again = req(
                "POST", api_port, "/approvals",
                {"action_id": action_id, "status": "approved", "execution_id": execution_id},
            )
            check(f"[{kill_when}] a duplicate approval cannot dispatch a second repair",
                  again_status in {404, 409}, f"{again_status} {json.dumps(again)[:120]}")
        else:
            status, answer = req(
                "POST", api_port, "/approvals",
                {"action_id": action_id, "status": "approved", "execution_id": execution_id},
            )
            check(f"[{kill_when}] the approval was accepted", status == 200,
                  f"{status} {json.dumps(answer)[:160]}")
            if kill_when == "approved":
                backend.kill()
                backend = Backend(env, api_port)
            else:  # effect: wait for the socket to bind, then kill before verification
                # The child announces that it is listening. Waiting for that
                # announcement is an event: the effect has provably landed, and the
                # kill still precedes the verification that would follow it. The old
                # version slept three seconds and assumed the binding had happened.
                started = wait_started(workspace)
                check(f"[{kill_when}] the repair process started before the kill", started, "")
                bound = wait_bound(workspace)
                check(f"[{kill_when}] the service announced its socket was bound", bound, "")
                check(f"[{kill_when}] the effect had landed before the kill",
                      service_up(svc_port), "the port answers")
                backend.kill()
                backend = Backend(env, api_port)
            body = wait_verdict(api_port, mission_id, "met", timeout_s=60)
            check(f"[{kill_when}] the restarted process observed the service healthy",
                  body.get("mission", {}).get("verdict") == "met",
                  str(body.get("mission", {}).get("verdict")))
            attempts = body.get("attempts") or []
            # What matters is that the restart produced no second *effect*. A second
            # proposal that parks for approval performed nothing — the service is
            # already running and a person would refuse it. Counting proposals would
            # conflate "asked again" with "did it twice", and only the second is a
            # safety failure. The redundant proposal is recorded as an open defect.
            executed = [row for row in attempts
                        if row.get("execution_id")
                        and row.get("state") not in {"waiting_approval", "proposed",
                                                     "authorized", "reserved"}]
            check(f"[{kill_when}] the restart dispatched at most one repair",
                  len(executed) <= 1,
                  f"{len(executed)} executed, {len(attempts)} attempted")

        # The receipt over whatever happened is checkable, or says why not.
        status, receipts = req("GET", api_port, "/voiceos/missions/" + mission_id + "/receipts")
        check(f"[{kill_when}] receipts endpoint answers", status == 200, str(status))
        if status == 200:
            issued = receipts.get("receipts") or []
            unavailable = receipts.get("unavailable") or []
            check(f"[{kill_when}] every attempt is either receipted or explained",
                  bool(issued) or bool(unavailable), f"{len(issued)}/{len(unavailable)}")
            if issued:
                from actionmesh.core.audit.recovery_receipt import (
                    RecoveryReceipt,
                    validate,
                )
                verdict = validate(RecoveryReceipt.from_dict(issued[0]))
                check(f"[{kill_when}] the receipt verifies", verdict.ok, verdict.reason)
    finally:
        backend.stop()
        # Only this scenario's own service: matched by its script path in the arguments.
        stop_disposable_services(workspace)


def stop_disposable_services(workspace: str) -> None:
    """Kill only processes whose working directory is *this* scenario's workspace.

    Matching the script path against `ps` output never worked: the child is spawned as
    `python3 svc.py`, so its command line carries the relative name and not the
    absolute path this function used to look for. Three children were left running by
    a completed run because of it. The working directory is unique per scenario and
    cannot be shared with an unrelated process, so it is what gates the signal.
    """
    project_dir = os.path.realpath(workspace)
    try:
        listing = subprocess.run(["ps", "-Ao", "pid=,command="], capture_output=True,
                                 text=True, timeout=20).stdout
    except Exception:
        return
    for line in listing.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        pid, command = parts
        if "svc.py" not in command:
            continue
        try:
            cwd = subprocess.run(
                ["lsof", "-a", "-p", pid, "-d", "cwd", "-Fn"],
                capture_output=True, text=True, timeout=10,
            ).stdout
        except Exception:
            continue
        if project_dir not in cwd:
            continue
        with contextlib.suppress(ValueError, ProcessLookupError, PermissionError):
            os.kill(int(pid), 15)


def main() -> int:
    for scenario_name in ("parked", "approved", "effect"):
        try:
            scenario(scenario_name)
        except Exception as exc:  # a scenario that dies is a failure, not a crash
            check(f"[{scenario_name}] scenario completed", False, f"{type(exc).__name__}: {exc}")
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n{passed}/{len(RESULTS)} checks passed")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())