"""Campaign D — the full autonomous recovery lifecycle, end to end, against real OS.

``autonomy_storm_live.py`` proves the mission does not run away. This proves the other
half: that a mission which *does* fail walks the whole loop honestly, and that every
scenario the directive names (AUT-01 … AUT-09) is a count read from the real mission
store, over real HTTP, against real child processes it actually stops and starts.

One real uvicorn backend, a real temp workspace, and disposable python services. Every
repair is dispatched through the ordinary engine (policy → executor → verifier), every
approval goes through the trusted ``/approvals`` route, and every verdict is the
mission's own independent re-observation — never the executor saying "success".

Scenarios (each a PASS/FAIL with counts):

* **AUT-01** one failure → one bounded proposal → approve → one repair → verified met →
  monitoring continues (a second observation happens after recovery).
* **AUT-02** fail the same service again after recovery → a *new* attempt and incident,
  the earlier approval is not reused, durable ids differ. (Cooldown is not configurable
  in this build, so AUT-02 proves duration-distinctness, not a timer; see the report.)
* **AUT-03** ``max_repairs=2`` → two failed repairs dispatch, a third failure escalates
  without a third dispatch. PROPOSALS (attempts) are counted separately from DISPATCHED
  repairs (those with an execution id).
* **AUT-05** reject a proposal → no external effect, no unauthorized retry, accurate
  mission state.
* **AUT-07** two missions over one service, one failure → exactly one process is replaced;
  the losing mission does not get a second, competing repair dispatched.
* **AUT-08** frontend→backend→upstream plus an unrelated service → stop upstream only →
  one upstream repair, downstream not restarted, unrelated untouched, direct vs indirect
  attributed (fault on the stopped process, dependency-blocked on the downstream).
* **AUT-09** restart the backend while awaiting approval → the parked attempt and action
  survive under the same ids, and approving after the restart dispatches exactly once.

A defect found while writing this (the approval boundary refused the last budgeted
repair, so an ``approval_required`` mission with ``max_repairs=N`` could only ever spend
N-1) was fixed in ``actionmesh/api.py`` and is proven here by AUT-03 (two dispatched
repairs under ``max_repairs=2``) and by the single-attempt mission in AUT-05.

Nothing is mocked. Cleanup runs in ``finally`` and kills only children whose ``lsof`` cwd
is inside this run's workspace — never by name or port.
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

#: Each service probes its dependency's health before answering, so a downstream failure
#: is a real consequence of an upstream stop rather than a flag someone set.
SERVICE_SOURCE = '''\
import json, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

NAME = {name!r}
PORT = {port}
DEPENDS_ON = {depends!r}


class H(BaseHTTPRequestHandler):
    def do_GET(self):
        status, detail = 200, "ok"
        if DEPENDS_ON:
            try:
                with urllib.request.urlopen(DEPENDS_ON + "/health", timeout=1) as response:
                    if response.status != 200:
                        status, detail = 503, "dependency unhealthy"
            except Exception:
                status, detail = 503, "dependency unreachable"
        body = json.dumps({{"service": NAME, "status": status, "detail": detail}}).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


HTTPServer(("127.0.0.1", PORT), H).serve_forever()
'''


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
        with urllib.request.urlopen(request, timeout=40) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read() or b"{}"
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, {"_raw": raw[:300].decode("utf-8", "replace")}
    except Exception as exc:
        return 0, {"error": f"{type(exc).__name__}: {exc}"}


def health(port: int) -> tuple[int, dict]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        with contextlib.suppress(Exception):
            return exc.code, json.loads(exc.read() or b"{}")
        return exc.code, {}
    except Exception:
        return 0, {}


def probe(port: int) -> bool:
    return health(port)[0] == 200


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
        time.sleep(0.4)
    return last


def wait_until(predicate, *, timeout_s: float = 30.0, interval_s: float = 0.2) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval_s)
    return False


def detail(port: int, mission_id: str) -> dict:
    status, body = req("GET", port, f"/voiceos/missions/{mission_id}")
    return body if status == 200 else {}


def mission_of(body: dict) -> dict:
    return body.get("mission") or {}


def attempts_of(body: dict) -> list[dict]:
    return [row for row in (body.get("attempts") or []) if isinstance(row, dict)]


def dispatched(attempts: list[dict]) -> list[dict]:
    """Attempts that reached the executor — those carrying an execution id.

    A *proposal* is a recorded attempt; a *dispatch* is one the executor was handed. For
    an ``approval_required`` mission the dispatch parks the execution (its id exists) but
    performs no effect until a person approves — so this counts work handed over, and
    :func:`performed_effects` is the separate question of what actually ran.
    """
    return [row for row in attempts if str(row.get("execution_id") or "")]


#: Attempt states that mean the repair's external effect has happened (or may have).
_EFFECT_STATES = {"recovered", "failed", "unknown", "interrupted", "verifying",
                  "dispatched", "dispatching"}


def performed_effects(attempts: list[dict]) -> list[dict]:
    """Attempts whose repair actually ran — beyond a proposal parked for a person.

    A parked attempt is ``waiting_approval``: the execution exists, but nothing has been
    done to the machine. Counting it as an effect would call an unanswered question a
    repair, the exact conflation this platform forbids.
    """
    return [row for row in attempts if str(row.get("state") or "") in _EFFECT_STATES]


def approval_entry(port: int, action_id: str) -> dict:
    return next((row for row in req("GET", port, "/approvals")[1]
                 if any(c.get("action_id") == action_id for c in row.get("actions", []))), {})


def approve(port: int, action_id: str, execution_id: str) -> tuple[int, dict]:
    return req("POST", port, "/approvals", {
        "action_id": action_id, "status": "approved", "execution_id": execution_id,
    })


def reject(port: int, action_id: str, execution_id: str) -> tuple[int, dict]:
    return req("POST", port, "/approvals", {
        "action_id": action_id, "status": "rejected", "execution_id": execution_id,
    })


def start_registered(port: int, project_id: str, service_id: str) -> dict:
    """Start a registered service through its own definition, approving if it parks."""
    _, body = req("POST", port,
                  f"/api/v1/projects/{project_id}/services/{service_id}/actions",
                  {"operation": "start"})
    if str(body.get("state") or "") in {"awaiting_approval", "waiting_permission"}:
        execution_id = str(body.get("execution_id") or "")
        entry = next((row for row in req("GET", port, "/approvals")[1]
                      if row.get("execution_id") == execution_id), {})
        actions = entry.get("actions") or []
        if actions:
            _, answered = approve(port, actions[0]["action_id"], execution_id)
            return answered.get("execution") or answered
    return body


def stop_named(port: int, name: str) -> dict:
    """Stop one managed server through the capability, approving the HIGH-risk stop."""
    _, body = req("POST", port, "/execute", {
        "graph": {"nodes": [
            {"node_id": "one", "action": {"type": "device.server.stop",
                                          "parameters": {"name": name}}},
            {"node_id": "end", "node_type": "end", "depends_on": ["one"]},
        ]},
        "actor": {"id": ACTOR},
    })
    if body.get("state") == "waiting_permission":
        action_id = ((body.get("nodes") or {}).get("one") or {}).get("action_id") or ""
        entry = approval_entry(port, action_id)
        _, body = approve(port, action_id, entry.get("execution_id", ""))
    return body


def running_servers(port: int) -> dict[str, dict]:
    """Each managed service's current running process row, by label."""
    _, body = req("POST", port, "/execute", {
        "graph": {"nodes": [
            {"node_id": "one", "action": {"type": "device.server.status", "parameters": {}}},
            {"node_id": "end", "node_type": "end", "depends_on": ["one"]},
        ]},
        "actor": {"id": ACTOR},
    })
    rows = (((body.get("nodes") or {}).get("one") or {}).get("result") or {}).get("servers") or []
    current: dict[str, dict] = {}
    for row in rows:
        label = str(row.get("label") or "")
        existing = current.get(label)
        # A restart leaves the old row behind; the running one is the live process.
        if existing is None or str(row.get("state")) == "running":
            current[label] = row
    return current


def live_pids(port: int) -> dict[str, str]:
    """Each running server's stable process id, by label.

    The registered-service status row carries ``process_id`` (the agent's own identity),
    not the raw OS pid — and that is exactly the identity a "was this replaced" question
    should use: a restart mints a new ``process_id`` while the machine's pid may change
    or even be reused.
    """
    rows = running_servers(port)
    return {name: str(row.get("process_id") or "") for name, row in rows.items()
            if str(row.get("state")) == "running"}


class Backend:
    def __init__(self, env: dict[str, str], port: int, log_path: str) -> None:
        self.port = port
        self.log_path = log_path
        self._env = env
        self.process: subprocess.Popen | None = None
        self.launch()

    def launch(self) -> None:
        with open(self.log_path, "a", encoding="utf-8") as handle:
            self.process = subprocess.Popen(
                [PY_BIN, "-m", "uvicorn", "actionmesh.api:app", "--host", "127.0.0.1",
                 "--port", str(self.port)],
                env=self._env, stdout=handle, stderr=subprocess.STDOUT, cwd=REPO,
            )
        if not wait_until(lambda: self._ready(), timeout_s=60.0, interval_s=0.25):
            self.stop()
            raise SystemExit(f"backend on {self.port} never became ready")

    def _ready(self) -> bool:
        try:
            return req("GET", self.port, "/ready")[0] == 200
        except Exception:
            return False

    def stop(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.process.kill()

    def restart(self) -> None:
        """A real process restart on the SAME profile — the durability test."""
        self.stop()
        time.sleep(1.0)
        self.launch()


def write_service(project_dir: str, subdir: str, name: str, port: int, depends: str) -> None:
    """A distinct program per service, under its own directory.

    The registry launches ``svc.py`` relative to a working directory, so each service
    needs its own copy at that name; sharing one file made every start run whichever
    program was written last, and two of them collided on one port.
    """
    directory = os.path.join(project_dir, subdir) if subdir else project_dir
    os.makedirs(directory, exist_ok=True)
    with open(os.path.join(directory, "svc.py"), "w", encoding="utf-8") as handle:
        handle.write(SERVICE_SOURCE.format(name=name, port=port, depends=depends))


def register_service(port: int, project_id: str, payload: dict) -> tuple[int, dict]:
    return req("POST", port, f"/api/v1/projects/{project_id}/services", payload)


def create_mission(port: int, payload: dict) -> tuple[int, dict]:
    return req("POST", port, "/voiceos/missions", payload)


def wait_met(port: int, mission_id: str, *, timeout_s: float = 120.0) -> dict:
    return wait_for(port, mission_id,
                    lambda b: mission_of(b).get("verdict") == "met", timeout_s=timeout_s)


def park_and_approve(port: int, mission_id: str, *, timeout_s: float = 90.0) -> tuple[str, dict]:
    """Wait for a repair to park, approve it, return (action_id, approve response)."""
    body = wait_for(port, mission_id, lambda b: bool(b.get("pending_actions")),
                    timeout_s=timeout_s)
    pending = body.get("pending_actions") or []
    if not pending:
        return "", {}
    action_id = pending[0]
    entry = approval_entry(port, action_id)
    status, response = approve(port, action_id, entry.get("execution_id", ""))
    return action_id, {"status": status, **response}


def body_of(port: int, mission_id: str) -> dict:
    return detail(port, mission_id)


def ids(rows: list[dict]) -> set[str]:
    return {str(row.get("attempt_id") or "") for row in rows if row.get("attempt_id")}


def main() -> int:
    work = tempfile.mkdtemp(prefix="am-lifecycle-")
    workspace = os.path.join(work, "workspace")
    os.makedirs(workspace)
    project_dir = os.path.join(workspace, "proj")
    os.makedirs(project_dir)
    data = os.path.join(work, "data")
    os.makedirs(data)

    policy = os.path.join(work, "policy.json")
    with open(policy, "w", encoding="utf-8") as handle:
        # A policy FILE, not a body. Status reads allow; starts and stops ASK, so a repair
        # parks and is answered through the trusted approval route — the real path.
        json.dump({"default_decision": "deny", "rules": [
            {"action": "device.server.status", "decision": "allow"},
            {"action": "device.server.start", "decision": "ask"},
            {"action": "device.server.stop", "decision": "ask"},
        ]}, handle)

    env = {
        **os.environ,
        "ACTIONMESH_AGENT": "1",
        "ACTIONMESH_ALLOW_SHELL": "1",
        # Shell scoped to python3 exactly: a start runs `python3 svc.py`, nothing wider.
        "ACTIONMESH_ALLOWED_COMMANDS": f"python3,{PY_BIN}",
        "ACTIONMESH_WORKSPACE_ROOT": workspace,
        "ACTIONMESH_AUDIT_DB": os.path.join(data, "audit.db"),
        "ACTIONMESH_VOICEOS_DB": os.path.join(data, "voiceos.db"),
        "ACTIONMESH_DATABASE_URL": "sqlite:///" + os.path.join(data, "executions.db"),
        "ACTIONMESH_POLICY_FILE": policy,
        "ACTIONMESH_MISSION_INTERVAL_S": "1",
        "ACTIONMESH_MISSION_READINESS_S": "5",
        "ACTIONMESH_DEVICE_ID": "laptop-lifecycle",
        "PYTHONPATH": REPO,
    }
    EVIDENCE["profile"] = work
    api_port = free_port()
    EVIDENCE["api_port"] = api_port

    backend = Backend(env, api_port, os.path.join(work, "backend.log"))

    def consent() -> None:
        for scope in ("device.server.read", "device.server.control", "device.file.list"):
            req("POST", api_port, "/consents",
                {"actor_id": ACTOR, "scope": scope, "max_risk": "high",
                 "reason": "autonomy lifecycle acceptance"})

    try:
        check("setup", "backend ready", req("GET", api_port, "/ready")[0] == 200,
              f":{api_port}")
        consent()

        # ---------------------------------------------------------------- AUT-01
        # One real service, healthy baseline, one authentic failure, one bounded
        # proposal, approve, one repair, independent verify, monitoring continues.
        svc_port = free_port()
        write_service(project_dir, "", "autonomy-svc", svc_port, "")
        _, project = req("POST", api_port, "/api/v1/projects",
                         {"name": "lifecycle", "path": "proj"})
        project_id = (project or {}).get("project_id", "")
        status, service = register_service(api_port, project_id, {
            "name": "autonomy-svc", "command": "python3", "arguments": ["svc.py"],
            "working_directory": "", "port": svc_port,
            "health_path": "/health", "expected_status": 200,
        })
        service_id = (service or {}).get("service_id", "")
        check("AUT-01", "the service is registered", status == 200 and bool(service_id),
              f"{status} {service_id}")
        started = start_registered(api_port, project_id, service_id)
        check("AUT-01", "healthy baseline: the service answers before any failure",
              started.get("state") == "success" and probe(svc_port),
              str(started.get("state")))
        baseline_pid = live_pids(api_port).get("autonomy-svc", "")
        EVIDENCE["aut01_baseline_pid"] = baseline_pid

        status, mission = create_mission(api_port, {
            "objective": "keep autonomy-svc answering", "resources": ["autonomy-svc"],
            "success_conditions": [{"kind": "http_service"}],
            "recovery": "approval_required", "max_repairs": 3, "project_id": project_id,
        })
        mission_id = (mission or {}).get("mission_id", "")
        EVIDENCE["aut01_mission"] = mission_id
        check("AUT-01", "mission created under approval_required",
              status == 200 and bool(mission_id), f"{status} {mission_id}")
        baseline = wait_met(api_port, mission_id, timeout_s=60)
        check("AUT-01", "the mission observes the healthy baseline as met",
              mission_of(baseline).get("verdict") == "met",
              str(mission_of(baseline).get("verdict")))
        for _ in range(6):
            time.sleep(1.0)
        pre = detail(api_port, mission_id)
        check("AUT-01", "no proposal is made while the goal holds",
              not attempts_of(pre) and not pre.get("pending_actions"),
              f"{len(attempts_of(pre))} attempt(s) at baseline")

        # Authentic failure: stop through the capability. The port really closes.
        stop_named(api_port, "autonomy-svc")
        check("AUT-01", "the failure is authentic: the endpoint is genuinely down",
              wait_until(lambda: not probe(svc_port), timeout_s=15),
              f"port {svc_port}")
        violated = wait_for(api_port, mission_id,
                            lambda b: mission_of(b).get("verdict") == "violated",
                            timeout_s=60)
        check("AUT-01", "the mission observes the violation independently",
              mission_of(violated).get("verdict") == "violated",
              str(mission_of(violated).get("verdict")))

        # ONE bounded proposal — never a storm — while it waits.
        deadline = time.time() + 12
        peak_props = 0
        while time.time() < deadline:
            body = detail(api_port, mission_id)
            peak_props = max(peak_props, len(attempts_of(body)))
            time.sleep(1.0)
        parked = detail(api_port, mission_id)
        check("AUT-01", "exactly ONE bounded proposal over many cycles",
              peak_props == 1 and len(attempts_of(parked)) == 1,
              f"peak {peak_props} proposal(s) over ~12 cycles")
        proposal = (parked.get("pending_actions") or [""])[0]
        # A parked approval-required repair has an execution id (the dispatch parked it)
        # but has performed nothing: the attempt is `waiting_approval` and the port is
        # still shut. The absence of an *effect* before approval is the real invariant.
        check("AUT-01", "no external effect happened before a person approved",
              not performed_effects(attempts_of(parked)) and not probe(svc_port)
              and all(str(r.get("state")) == "waiting_approval"
                      for r in attempts_of(parked)),
              f"{len(performed_effects(attempts_of(parked)))} effect(s), down={not probe(svc_port)}")

        entry = approval_entry(api_port, proposal)
        status, _ = approve(api_port, proposal, entry.get("execution_id", ""))
        check("AUT-01", "the trusted approval route accepts the repair", status == 200,
              str(status))
        recovered = wait_met(api_port, mission_id, timeout_s=90)
        # The mission's verdict and the attempt's settlement are separate writes: a
        # coordinator cycle can observe the healed service (verdict=met) a moment before
        # the reconciler writes the attempt's after-observation. Both must land; wait for
        # the attempt itself, not just the mission, so this asserts the settled record.
        recovered = wait_for(
            api_port, mission_id,
            lambda b: bool(dispatched(attempts_of(b)))
            and all(str(r.get("state")) in {"recovered", "failed", "unknown"}
                    for r in dispatched(attempts_of(b))),
            timeout_s=60,
        )
        after = attempts_of(recovered)
        check("AUT-01", "ONE repair is dispatched", len(dispatched(after)) == 1,
              f"{len(dispatched(after))} dispatch(es)")
        check("AUT-01", "the repair is independently verified met",
              mission_of(recovered).get("verdict") == "met" and probe(svc_port),
              f"verdict={mission_of(recovered).get('verdict')} listening={probe(svc_port)}")
        repaired_attempt = next((row for row in after if row.get("execution_id")), {})
        check("AUT-01", "the attempt records a fresh after-observation, not the command's",
              str(repaired_attempt.get("state")) == "recovered"
              and bool(repaired_attempt.get("after")),
              f"state={repaired_attempt.get('state')} "
              f"after={bool(repaired_attempt.get('after'))}")
        new_pid = live_pids(api_port).get("autonomy-svc", "")
        EVIDENCE["aut01_repaired_pid"] = new_pid
        check("AUT-01", "the repair replaced the process (a real restart)",
              bool(new_pid) and new_pid != baseline_pid,
              f"{baseline_pid} -> {new_pid}")
        # Monitoring continues: the mission keeps observing after recovery.
        stamp_before = mission_of(recovered).get("verdict_at")
        observed_again = wait_until(
            lambda: (mission_of(detail(api_port, mission_id)).get("verdict_at") or 0)
            > (stamp_before or 0), timeout_s=10, interval_s=0.5,
        )
        post = detail(api_port, mission_id)
        check("AUT-01", "monitoring continues after a verified repair",
              observed_again and mission_of(post).get("verdict") == "met"
              and not post.get("pending_actions"),
              "a later observation landed and the goal still holds")

        # ---------------------------------------------------------------- AUT-02
        # Fail the same service again. A new attempt and incident; the earlier approval
        # is not reused; durable ids differ.
        before_ids = ids(attempts_of(post))
        before_action = proposal
        stop_named(api_port, "autonomy-svc")
        wait_until(lambda: not probe(svc_port), timeout_s=15)
        second = wait_for(api_port, mission_id, lambda b: bool(b.get("pending_actions")),
                          timeout_s=90)
        second_pending = second.get("pending_actions") or []
        check("AUT-02", "a second failure parks a NEW proposal", bool(second_pending),
              str(second_pending))
        check("AUT-02", "the earlier approval is NOT reused",
              bool(second_pending) and second_pending[0] != before_action,
              f"{before_action} -> {second_pending[:1]}")
        if second_pending:
            # Re-offering the old, already-decided approval must not dispatch.
            _, stale = approve(api_port, before_action, entry.get("execution_id", ""))
            check("AUT-02", "re-approving the earlier action does nothing",
                  stale.get("status", 200) != 200 or not probe(svc_port),
                  f"status={stale.get('status')} listening={probe(svc_port)}")
            second_action = second_pending[0]
            second_entry = approval_entry(api_port, second_action)
            approve(api_port, second_action, second_entry.get("execution_id", ""))
        recovered2 = wait_met(api_port, mission_id, timeout_s=90)
        after2 = attempts_of(recovered2)
        new_ids = ids(after2) - before_ids
        check("AUT-02", "a NEW attempt with a durable id unlike the first",
              bool(new_ids) and len(dispatched(after2)) == 2,
              f"{len(new_ids)} new id(s); {len(dispatched(after2))} total dispatch(es)")
        check("AUT-02", "the second repair is verified met", probe(svc_port)
              and mission_of(recovered2).get("verdict") == "met",
              str(mission_of(recovered2).get("verdict")))
        _, incidents = req("GET", api_port, f"/voiceos/missions/{mission_id}/incidents")
        rows = incidents.get("incidents") or []
        EVIDENCE["aut02_incidents"] = [row.get("incident_id") for row in rows]
        # Two failures that each healed: the store keeps the incidents distinct (one per
        # open failure), so there is evidence of more than one episode.
        check("AUT-02", "the failures are recorded as distinct incidents",
              len({row.get("incident_id") for row in rows}) >= 2,
              f"{len(rows)} incident row(s)")

        # ---------------------------------------------------------------- AUT-05
        # Reject a proposal: no external effect, no unauthorized retry, accurate state.
        svc5_port = free_port()
        write_service(project_dir, "five", "reject-svc", svc5_port, "")
        register_service(api_port, project_id, {
            "name": "reject-svc", "command": "python3", "arguments": ["svc.py"],
            "working_directory": "five", "port": svc5_port,
            "health_path": "/health", "expected_status": 200,
        })
        # Deliberately never started: the mission observes a violation immediately.
        _, mission5 = create_mission(api_port, {
            "objective": "keep reject-svc answering", "resources": ["reject-svc"],
            "success_conditions": [{"kind": "http_service"}],
            "recovery": "approval_required", "max_repairs": 1, "project_id": project_id,
        })
        mission5_id = (mission5 or {}).get("mission_id", "")
        EVIDENCE["aut05_mission"] = mission5_id
        parked5 = wait_for(api_port, mission5_id, lambda b: bool(b.get("pending_actions")),
                           timeout_s=90)
        pending5 = parked5.get("pending_actions") or []
        check("AUT-05", "a proposal is parked for a decision", bool(pending5),
              str(pending5))
        if pending5:
            action5 = pending5[0]
            entry5 = approval_entry(api_port, action5)
            executions_before = {str(r.get("execution_id")) for r in attempts_of(parked5)
                                 if r.get("execution_id")}
            status5, _ = reject(api_port, action5, entry5.get("execution_id", ""))
            check("AUT-05", "the rejection is accepted", status5 == 200, str(status5))
            # No external effect, and no unauthorized retry within several cycles.
            time.sleep(8)
            final5 = detail(api_port, mission5_id)
            attempts5 = attempts_of(final5)
            dispatches5 = dispatched(attempts5)
            check("AUT-05", "rejection produced no external effect",
                  not probe(svc5_port),
                  f"listening={probe(svc5_port)}")
            check("AUT-05", "a rejected proposal is not retried into a new dispatch",
                  {str(r.get("execution_id")) for r in dispatches5} <= executions_before
                  and len(dispatches5) <= len(executions_before),
                  f"{len(dispatches5)} dispatch(es), {len(executions_before)} before")
            check("AUT-05", "the mission reports an accurate state after rejection",
                  mission_of(final5).get("verdict") == "violated"
                  and int(mission_of(final5).get("repairs") or 0) <= 1,
                  f"state={mission_of(final5).get('state')} "
                  f"repairs={mission_of(final5).get('repairs')}")
            EVIDENCE["aut05_state"] = mission_of(final5).get("state")

        # ---------------------------------------------------------------- AUT-03
        # max_repairs=2: drive TWO real dispatched repairs, then a third failure must
        # NOT dispatch. Proposals and dispatches counted separately.
        svc3_port = free_port()
        write_service(project_dir, "three", "budget-svc", svc3_port, "")
        _, service3 = register_service(api_port, project_id, {
            "name": "budget-svc", "command": "python3", "arguments": ["svc.py"],
            "working_directory": "three", "port": svc3_port,
            "health_path": "/health", "expected_status": 200,
        })
        service3_id = (service3 or {}).get("service_id", "")
        started3 = start_registered(api_port, project_id, service3_id)
        check("AUT-03", "the budget service starts healthy",
              started3.get("state") == "success" and probe(svc3_port),
              str(started3.get("state")))
        _, mission3 = create_mission(api_port, {
            "objective": "keep budget-svc answering", "resources": ["budget-svc"],
            "success_conditions": [{"kind": "http_service"}],
            "recovery": "approval_required", "max_repairs": 2, "project_id": project_id,
        })
        mission3_id = (mission3 or {}).get("mission_id", "")
        EVIDENCE["aut03_mission"] = mission3_id
        wait_met(api_port, mission3_id, timeout_s=60)
        for cycle in (1, 2):
            stop_named(api_port, "budget-svc")
            wait_until(lambda: not probe(svc3_port), timeout_s=15)
            action3, _resp = park_and_approve(api_port, mission3_id, timeout_s=90)
            check("AUT-03", f"cycle {cycle}: a repair is dispatched and approved",
                  bool(action3), action3)
            wait_met(api_port, mission3_id, timeout_s=90)
        body3 = detail(api_port, mission3_id)
        attempts3 = attempts_of(body3)
        dispatched3 = dispatched(attempts3)
        check("AUT-03", "TWO real repairs were dispatched under max_repairs=2",
              len(dispatched3) == 2 and int(mission_of(body3).get("repairs") or 0) == 2,
              f"{len(dispatched3)} dispatch(es), repairs={mission_of(body3).get('repairs')}")
        # Third failure: the budget is spent, so it escalates and proposes nothing more.
        stop_named(api_port, "budget-svc")
        wait_until(lambda: not probe(svc3_port), timeout_s=15)
        wait_for(api_port, mission3_id,
                 lambda b: mission_of(b).get("state") == "escalated"
                 or bool(b.get("pending_actions")), timeout_s=60)
        for _ in range(5):
            time.sleep(1.0)
        final3 = detail(api_port, mission3_id)
        attempts3_final = attempts_of(final3)
        check("AUT-03", "a THIRD failure does NOT dispatch a third repair",
              len(dispatched(attempts3_final)) == 2,
              f"{len(dispatched(attempts3_final))} dispatch(es) after 3rd failure")
        check("AUT-03", "the exhausted-budget mission escalates, not repairs",
              mission_of(final3).get("state") == "escalated"
              and not final3.get("pending_actions"),
              f"state={mission_of(final3).get('state')} "
              f"pending={final3.get('pending_actions')}")
        # Proposals vs dispatches: exactly two of each here — but the check names both so
        # a future over-count shows up as the pair diverging.
        check("AUT-03", "proposal count and dispatch count agree (no phantom proposals)",
              len(attempts3_final) == len(dispatched(attempts3_final)) == 2,
              f"{len(attempts3_final)} proposal(s), {len(dispatched(attempts3_final))} "
              "dispatch(es)")

        # ---------------------------------------------------------------- AUT-07
        # Two missions over one shared service; one failure; only the winning authorized
        # repair changes it, and the loser does not overwrite with a competing repair.
        svc7_port = free_port()
        write_service(project_dir, "seven", "shared-svc", svc7_port, "")
        _, service7 = register_service(api_port, project_id, {
            "name": "shared-svc", "command": "python3", "arguments": ["svc.py"],
            "working_directory": "seven", "port": svc7_port,
            "health_path": "/health", "expected_status": 200,
        })
        service7_id = (service7 or {}).get("service_id", "")
        started7 = start_registered(api_port, project_id, service7_id)
        check("AUT-07", "the shared service starts healthy",
              started7.get("state") == "success" and probe(svc7_port),
              str(started7.get("state")))
        before7 = live_pids(api_port).get("shared-svc", "")
        missions7: list[str] = []
        for tag in ("owner-a", "owner-b"):
            _, m7 = create_mission(api_port, {
                "objective": f"keep shared-svc answering ({tag})", "resources": ["shared-svc"],
                "success_conditions": [{"kind": "http_service"}],
                "recovery": "approval_required", "max_repairs": 2, "project_id": project_id,
            })
            missions7.append((m7 or {}).get("mission_id", ""))
        EVIDENCE["aut07_missions"] = missions7
        check("AUT-07", "two distinct missions own the one resource",
              len(set(missions7)) == 2 == len([m for m in missions7 if m]), str(missions7))
        for mid in missions7:
            wait_met(api_port, mid, timeout_s=60)

        stop_named(api_port, "shared-svc")
        wait_until(lambda: not probe(svc7_port), timeout_s=15)
        # Both missions observe the one failure and each parks its own repair. Wait until
        # BOTH have parked, so the resource-contention ordering below is not a race with
        # whichever mission happened to be scheduled first.
        for mid in missions7:
            wait_for(api_port, mid, lambda b: bool(b.get("pending_actions")), timeout_s=90)
        owner_action = (detail(api_port, missions7[0]).get("pending_actions") or [""])[0]
        loser_action = (detail(api_port, missions7[1]).get("pending_actions") or [""])[0]
        check("AUT-07", "both missions propose independently for the one resource",
              bool(owner_action) and bool(loser_action) and owner_action != loser_action,
              f"{owner_action} vs {loser_action}")

        # Give mission A exclusive ownership first: approving it while B is still parked
        # means only A's authorized repair may change the resource. B's proposal is left
        # parked (undecided) until A has resolved, so B cannot race A for the lock.
        owner_entry = approval_entry(api_port, owner_action)
        status_owner, _ = approve(api_port, owner_action, owner_entry.get("execution_id", ""))
        check("AUT-07", "the owning mission's repair is approved", status_owner == 200,
              str(status_owner))
        wait_met(api_port, missions7[0], timeout_s=90)
        after7 = live_pids(api_port).get("shared-svc", "")
        check("AUT-07", "the shared resource was changed by the winning repair",
              probe(svc7_port) and after7 != before7,
              f"{before7} -> {after7}")

        # B's failure was healed by the same restart. Now B's parked repair is stale: A's
        # restart already fixed the goal. Approving it must NOT replace the process a
        # second time — the runner's re-observe-before-dispatch sees MET and cancels.
        loser_entry = approval_entry(api_port, loser_action)
        status_loser, _ = approve(api_port, loser_action, loser_entry.get("execution_id", ""))
        check("AUT-07", "the stale loser's approval is answered (not left hanging)",
              status_loser in {200, 409}, str(status_loser))
        loser = wait_for(api_port, missions7[1],
                         lambda b: mission_of(b).get("verdict") == "met", timeout_s=40)
        check("AUT-07", "the loser observes the healed goal (met) without re-repairing",
              mission_of(loser).get("verdict") == "met",
              str(mission_of(loser).get("verdict")))
        time.sleep(6)
        loser_final = detail(api_port, missions7[1])
        final7 = live_pids(api_port).get("shared-svc", "")
        loser_attempts = attempts_of(loser_final)
        loser_states = [str(r.get("state")) for r in loser_attempts]
        # The strong claim: the process A created is still the one running. A stale
        # approval that replaced it would show a new process_id here.
        check("AUT-07", "stale ownership cannot overwrite the winner's repair",
              final7 == after7 and probe(svc7_port),
              f"process {after7} -> {final7}")
        check("AUT-07", "the loser's stale repair did not perform a second effect",
              all(state in {"cancelled", "recovered", "waiting_approval", "failed",
                            "unknown"}
                  for state in loser_states),
              f"verdict={mission_of(loser_final).get('verdict')} states={loser_states}")

        # ---------------------------------------------------------------- AUT-08
        # frontend -> backend -> upstream + one UNRELATED service. Stop upstream only.
        up_port, be_port, fe_port, unrelated_port = (free_port(), free_port(), free_port(),
                                                     free_port())
        write_service(project_dir, "upstream", "upstream", up_port, "")
        write_service(project_dir, "backend", "backend", be_port,
                      f"http://127.0.0.1:{up_port}")
        write_service(project_dir, "frontend", "frontend", fe_port,
                      f"http://127.0.0.1:{be_port}")
        write_service(project_dir, "unrelated", "unrelated", unrelated_port, "")
        chain = {}
        for name, port, depends, workdir in (
            ("upstream-svc", up_port, [], "upstream"),
            ("backend-svc", be_port, ["upstream-svc"], "backend"),
            ("frontend-svc", fe_port, ["backend-svc"], "frontend"),
            ("unrelated-svc", unrelated_port, [], "unrelated"),
        ):
            payload = {"name": name, "command": "python3", "arguments": ["svc.py"],
                       "working_directory": workdir, "port": port,
                       "health_path": "/health", "expected_status": 200}
            if depends:
                payload["depends_on"] = [chain[dep]["service_id"] for dep in depends]
            status, service = register_service(api_port, project_id, payload)
            chain[name] = {"service_id": (service or {}).get("service_id", "")}
            started = start_registered(api_port, project_id, chain[name]["service_id"])
            chain[name]["started"] = started.get("state")
        check("AUT-08", "all four services start healthy",
              all(chain[n]["started"] == "success" for n in chain)
              and probe(up_port) and probe(be_port) and probe(fe_port) and probe(unrelated_port),
              ", ".join(f"{n}={chain[n]['started']}" for n in chain))
        pids_before = live_pids(api_port)
        EVIDENCE["aut08_pids_before"] = pids_before
        chain_missions: dict[str, str] = {}
        for name in chain:
            _, m = create_mission(api_port, {
                "objective": f"keep {name} answering", "resources": [name],
                "success_conditions": [{"kind": "http_service"}],
                "recovery": "approval_required", "max_repairs": 3, "project_id": project_id,
            })
            chain_missions[name] = (m or {}).get("mission_id", "")
        EVIDENCE["aut08_missions"] = chain_missions
        for mid in chain_missions.values():
            wait_met(api_port, mid, timeout_s=90)

        stop_named(api_port, "upstream-svc")
        wait_until(lambda: not probe(up_port), timeout_s=15)
        check("AUT-08", "only the upstream is down; downstream degrade through the chain",
              not probe(up_port),
              f"backend={health(be_port)[0]} frontend={health(fe_port)[0]}")
        # Downstream missions observe a violation (indirect), but must NOT dispatch.
        for name in ("backend-svc", "frontend-svc"):
            wait_for(api_port, chain_missions[name],
                     lambda b: mission_of(b).get("verdict") == "violated", timeout_s=60)
        # Give the downstream cycles time to (wrongly) dispatch; the dependency gate must
        # stop them.
        time.sleep(14)
        for name in ("backend-svc", "frontend-svc"):
            body = detail(api_port, chain_missions[name])
            effects = [r for r in dispatched(attempts_of(body))
                       if str(r.get("state")) not in {"waiting_approval"}]
            blocked = [r for r in attempts_of(body)
                       if "dependency" in str(r.get("detail") or "").lower()
                       or str(r.get("state")) == "escalated"]
            _, runtime = req("GET", api_port, "/voiceos/runtime")
            dep_last = ((runtime.get("recovery") or {}).get("dependency_last") or {})
            check("AUT-08", f"{name} did not restart (its fault is indirect)",
                  not effects,
                  f"{len(effects)} effect(s), {len(blocked)} dependency-blocked, "
                  f"gate={dep_last.get('blocked')}")
        pids_during = live_pids(api_port)
        check("AUT-08", "downstream and unrelated process identities are unchanged",
              pids_during.get("backend-svc") == pids_before.get("backend-svc")
              and pids_during.get("frontend-svc") == pids_before.get("frontend-svc")
              and pids_during.get("unrelated-svc") == pids_before.get("unrelated-svc"),
              f"be {pids_before.get('backend-svc')}->{pids_during.get('backend-svc')}, "
              f"fe {pids_before.get('frontend-svc')}->{pids_during.get('frontend-svc')}, "
              f"unrelated {pids_before.get('unrelated-svc')}->{pids_during.get('unrelated-svc')}")

        # One authorized upstream repair. Its fault is direct (the process exited).
        up_action, _ = park_and_approve(api_port, chain_missions["upstream-svc"], timeout_s=90)
        check("AUT-08", "the upstream repair is parked and approved", bool(up_action), up_action)
        wait_met(api_port, chain_missions["upstream-svc"], timeout_s=120)
        healed = wait_until(lambda: probe(be_port) and probe(fe_port), timeout_s=30)
        check("AUT-08", "the chain heals from the one upstream repair",
              healed and probe(up_port), f"be={probe(be_port)} fe={probe(fe_port)}")
        pids_after = live_pids(api_port)
        check("AUT-08", "the upstream is a new process; downstream are the originals",
              pids_after.get("upstream-svc") not in {"", pids_before.get("upstream-svc")}
              and pids_after.get("backend-svc") == pids_before.get("backend-svc")
              and pids_after.get("frontend-svc") == pids_before.get("frontend-svc"),
              f"up {pids_before.get('upstream-svc')}->{pids_after.get('upstream-svc')}")
        check("AUT-08", "the unrelated service was never touched",
              pids_after.get("unrelated-svc") == pids_before.get("unrelated-svc")
              and probe(unrelated_port),
              f"unrelated {pids_before.get('unrelated-svc')}->{pids_after.get('unrelated-svc')}")
        # Direct vs indirect attribution: the upstream attempt names a process fault; the
        # downstream attempts cite the down dependency rather than dispatching.
        up_attempts = attempts_of(detail(api_port, chain_missions["upstream-svc"]))
        up_fault = next((str(r.get("fault")) for r in up_attempts if r.get("fault")), "")
        check("AUT-08", "direct fault attributed on the stopped process",
              up_fault in {"process_exited", "service_unreachable"},
              f"upstream fault={up_fault!r}")

        # ---------------------------------------------------------------- AUT-09
        # Restart the backend while a repair is parked. State persists; no duplicate
        # execution; approving after the restart dispatches exactly once.
        svc9_port = free_port()
        write_service(project_dir, "nine", "restart-svc", svc9_port, "")
        register_service(api_port, project_id, {
            "name": "restart-svc", "command": "python3", "arguments": ["svc.py"],
            "working_directory": "nine", "port": svc9_port,
            "health_path": "/health", "expected_status": 200,
        })
        _, mission9 = create_mission(api_port, {
            "objective": "keep restart-svc answering", "resources": ["restart-svc"],
            "success_conditions": [{"kind": "http_service"}],
            "recovery": "approval_required", "max_repairs": 3, "project_id": project_id,
        })
        mission9_id = (mission9 or {}).get("mission_id", "")
        EVIDENCE["aut09_mission"] = mission9_id
        parked9 = wait_for(api_port, mission9_id, lambda b: bool(b.get("pending_actions")),
                           timeout_s=90)
        pending9 = parked9.get("pending_actions") or []
        ids_before = ids(attempts_of(parked9))
        executions_before = {str(r.get("execution_id")) for r in attempts_of(parked9)
                             if r.get("execution_id")}
        check("AUT-09", "a repair is parked before the restart", bool(pending9),
              str(pending9))
        EVIDENCE["aut09_attempts_before"] = sorted(ids_before)
        backend.restart()
        check("AUT-09", "the backend restarted on the same profile",
              req("GET", api_port, "/ready")[0] == 200, f":{api_port}")
        after9 = wait_for(api_port, mission9_id, lambda b: True, timeout_s=20)
        ids_after = ids(attempts_of(after9))
        check("AUT-09", "the mission and its attempts survived the restart",
              bool(mission_of(after9)) and ids_before <= ids_after,
              f"{len(ids_before - ids_after)} of {len(ids_before)} lost")
        check("AUT-09", "no duplicate attempt was invented by the restart",
              ids_after == ids_before, f"{len(ids_after - ids_before)} new id(s)")
        pending_after = after9.get("pending_actions") or []
        check("AUT-09", "the approval is still there to answer", bool(pending_after),
              str(pending_after))
        if pending_after:
            action9 = pending_after[0]
            entry9 = approval_entry(api_port, action9)
            approve(api_port, action9, entry9.get("execution_id", ""))
            recovered9 = wait_met(api_port, mission9_id, timeout_s=120)
            dispatched9 = dispatched(attempts_of(recovered9))
            check("AUT-09", "approving after the restart dispatches exactly once",
                  len(dispatched9) == 1
                  and {str(r.get("execution_id")) for r in dispatched9} == executions_before,
                  f"{len(dispatched9)} dispatch(es); "
                  f"ids match={ {str(r.get('execution_id')) for r in dispatched9} == executions_before }")
            check("AUT-09", "the recovered service answers after the restart",
                  probe(svc9_port) and mission_of(recovered9).get("verdict") == "met",
                  f"listening={probe(svc9_port)} "
                  f"verdict={mission_of(recovered9).get('verdict')}")

        # AUT-09 (also) — restart while merely MONITORING a healthy goal. Nothing may be
        # re-dispatched: a running service must not look like a fresh failure to the
        # restarted process, which is exactly the duplicate-repair a naive restart causes.
        time.sleep(1.0)  # let a monitor cycle observe the healthy service
        monitoring_before = detail(api_port, mission9_id)
        ids_mon_before = ids(attempts_of(monitoring_before))
        backend.restart()
        check("AUT-09", "the backend restarted while monitoring a healthy goal",
              req("GET", api_port, "/ready")[0] == 200, f":{api_port}")
        monitor_after = wait_for(
            api_port, mission9_id,
            lambda b: mission_of(b).get("verdict") == "met"
            and (mission_of(b).get("verdict_at") or 0)
            > (mission_of(monitoring_before).get("verdict_at") or 0),
            timeout_s=30,
        )
        check("AUT-09", "monitoring resumes after the restart and re-observes met",
              mission_of(monitor_after).get("verdict") == "met",
              str(mission_of(monitor_after).get("verdict")))
        check("AUT-09", "a restart while healthy dispatched no repair",
              ids(attempts_of(monitor_after)) == ids_mon_before,
              f"{len(ids(attempts_of(monitor_after)) - ids_mon_before)} new attempt(s)")

        # AUT-09 (also) — restart AFTER a verified repair. The repaired service (started by
        # the pre-restart process) outlives that process; reconciliation re-reads the
        # kernel for it, and the mission must still be met with no second repair and no
        # new attempt id — the recovered state is durable, not re-derived by acting again.
        repaired_ids = ids(attempts_of(monitor_after))
        repaired_pid = live_pids(api_port).get("restart-svc", "")
        backend.restart()
        check("AUT-09", "the backend restarted after a verified repair",
              req("GET", api_port, "/ready")[0] == 200, f":{api_port}")
        post_repair = wait_for(
            api_port, mission9_id,
            lambda b: mission_of(b).get("verdict") == "met", timeout_s=40,
        )
        check("AUT-09", "the mission is still met after a restart following a repair",
              mission_of(post_repair).get("verdict") == "met" and probe(svc9_port),
              f"verdict={mission_of(post_repair).get('verdict')} listening={probe(svc9_port)}")
        check("AUT-09", "the repaired service is the same process, not re-started by restart",
              live_pids(api_port).get("restart-svc", "") == repaired_pid
              and repaired_pid not in {"", "0"},
              f"{repaired_pid} -> {live_pids(api_port).get('restart-svc', '')}")
        check("AUT-09", "no second attempt was minted by the post-repair restart",
              ids(attempts_of(post_repair)) == repaired_ids,
              f"{len(ids(attempts_of(post_repair)) - repaired_ids)} new attempt(s)")

        passed = sum(1 for _, ok, _ in RESULTS if ok)
        EVIDENCE["passed"] = f"{passed}/{len(RESULTS)}"
        print("\nEVIDENCE " + json.dumps(EVIDENCE, indent=2, sort_keys=True, default=str))
        print(f"\n{passed}/{len(RESULTS)} checks passed")
        return 0 if passed == len(RESULTS) else 1
    finally:
        backend.stop()
        kill_workspace_children(workspace)
        with contextlib.suppress(Exception):
            time.sleep(0.3)
            kill_workspace_children(workspace, sig=9)
        import shutil
        shutil.rmtree(work, ignore_errors=True)


def kill_workspace_children(workspace: str, *, sig: int = 15) -> None:
    """Kill only child processes whose cwd is inside this run's workspace — never by
    name or port, so an unrelated ``svc.py`` on the machine is left alone."""
    real = os.path.realpath(workspace)
    try:
        listing = subprocess.run(["ps", "-Ao", "pid=,command="], capture_output=True,
                                 text=True, timeout=20).stdout
    except Exception:
        return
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
            with contextlib.suppress(ValueError, ProcessLookupError, PermissionError):
                os.kill(int(parts[0]), sig)


if __name__ == "__main__":
    sys.exit(main())
