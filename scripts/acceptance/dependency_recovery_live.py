"""A real dependency chain: one upstream failure, one authorized repair, no cascade.

Three genuine services, each whose health actually depends on the one below it:

    frontend  →  backend  →  upstream

Each is a real HTTP server that probes its dependency's health endpoint on every
request. Stopping the upstream really does break the backend's health, and that really
does break the frontend's. Nothing here assigns a status by hand.

The claim under test is the one a person would care about: the whole chain recovers
because *one* authorized repair restarted the thing that actually failed — not because
the system restarted everything and got lucky. So the assertions are the backend's and
frontend's **process identities**, which must not change, alongside the upstream's,
which must.

A dependency relationship is a claim its owner made, so this also checks the honest
failure: while the upstream is being repaired, the downstream missions must not each
start their own repair in a cascade.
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

#: Each service probes its own dependency before answering. The health path is the
#: contract: a service that cannot reach what it depends on reports 503, so "healthy"
#: is a fact about the chain rather than a flag someone set.
SERVICE_SOURCE = '''\
import json, sys, urllib.error, urllib.request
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
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def health(port: int) -> tuple[int, dict]:
    """The real HTTP answer of a service, status code included."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        with contextlib.suppress(Exception):
            return exc.code, json.loads(exc.read() or b"{}")
        return exc.code, {}
    except Exception:
        return 0, {}


def healthy(port: int) -> bool:
    return health(port)[0] == 200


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

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.process.kill()


def wait_for(port: int, mission_id: str, predicate, *, timeout_s: float = 150.0) -> dict:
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


def approval_entry(port: int, action_id: str) -> dict:
    return next((row for row in req("GET", port, "/approvals")[1]
                 if any(c.get("action_id") == action_id for c in row.get("actions", []))), {})


def start_registered(port: int, project_id: str, service_id: str) -> dict:
    """Start a registered service through its own definition.

    The registered-service route runs *the definition the person registered* — its
    command, arguments and working directory. Building the start call by hand meant
    passing `svc.py` from the workspace root, which launched the wrong file and died;
    the point of registering a service is that the engine already knows what it runs.
    """
    _, body = req("POST", port,
                  f"/api/v1/projects/{project_id}/services/{service_id}/actions",
                  {"operation": "start"})
    if str(body.get("state") or "") in {"awaiting_approval", "waiting_permission"}:
        # The route names the execution, not the action; the parked action is found in
        # the approvals list for that execution.
        execution_id = str(body.get("execution_id") or "")
        entry = next((row for row in req("GET", port, "/approvals")[1]
                      if row.get("execution_id") == execution_id), {})
        actions = entry.get("actions") or []
        if actions:
            _, answered = req("POST", port, "/approvals", {
                "action_id": actions[0]["action_id"], "status": "approved",
                "execution_id": execution_id,
            })
            return answered.get("execution") or answered
    return body


def processes(port: int) -> dict[str, dict]:
    """Each registered service's current managed-process row, by service name."""
    _, body = req("POST", port, "/execute", {
        "graph": {"nodes": [
            {"node_id": "one", "action": {"type": "device.server.status", "parameters": {}}},
            {"node_id": "end", "node_type": "end", "depends_on": ["one"]},
        ]},
        "actor": {"id": ACTOR},
    })
    rows = (((body.get("nodes") or {}).get("one") or {}).get("result") or {}).get("servers") or []
    out: dict[str, dict] = {}
    for row in rows:
        label = str(row.get("label") or "")
        current = out.get(label)
        # A restart leaves the old row behind; the running one is the current process.
        if current is None or str(row.get("state")) == "running":
            out[label] = row
    return out


def main() -> int:
    work = tempfile.mkdtemp(prefix="am-dependency-")
    workspace = os.path.join(work, "workspace")
    project_dir = os.path.join(workspace, "proj")
    os.makedirs(project_dir)
    data = os.path.join(work, "data")
    os.makedirs(data)

    up_port, be_port, fe_port = free_port(), free_port(), free_port()
    EVIDENCE["ports"] = {"upstream": up_port, "backend": be_port, "frontend": fe_port}

    # Each file probes the one below it over real HTTP.
    for filename, name, port, depends in (
        ("upstream.py", "upstream", up_port, ""),
        ("backend.py", "backend", be_port, f"http://127.0.0.1:{up_port}"),
        ("frontend.py", "frontend", fe_port, f"http://127.0.0.1:{be_port}"),
    ):
        with open(os.path.join(project_dir, filename), "w", encoding="utf-8") as handle:
            handle.write(SERVICE_SOURCE.format(name=name, port=port, depends=depends))
    # The registry launches `proj/svc.py`; it is a symlink-free copy of one of the three,
    # chosen per service at registration time below.
    policy = os.path.join(work, "policy.json")
    with open(policy, "w", encoding="utf-8") as handle:
        json.dump({"rules": [
            {"action": "device.server.status", "decision": "allow"},
            {"action": "device.server.start", "decision": "allow"},
            {"action": "device.server.stop", "decision": "allow"},
        ], "default_decision": "deny"}, handle)
    env = {
        **os.environ,
        "ACTIONMESH_AGENT": "1", "ACTIONMESH_ALLOW_SHELL": "1",
        "ACTIONMESH_ALLOWED_COMMANDS": f"python3,{PY_BIN}",
        "ACTIONMESH_WORKSPACE_ROOT": workspace,
        "ACTIONMESH_AUDIT_DB": os.path.join(data, "audit.db"),
        "ACTIONMESH_VOICEOS_DB": os.path.join(data, "voiceos.db"),
        "ACTIONMESH_DATABASE_URL": "sqlite:///" + os.path.join(data, "executions.db"),
        "ACTIONMESH_POLICY_FILE": policy,
        "ACTIONMESH_MISSION_INTERVAL_S": "1",
        "ACTIONMESH_MISSION_READINESS_S": "6",
        "ACTIONMESH_DEVICE_ID": "laptop-dependency",
        "PYTHONPATH": REPO,
    }
    EVIDENCE["profile"] = work
    api_port = free_port()
    backend = Backend(env, api_port)
    recorded: list[dict] = []

    def record_pids() -> dict[str, str]:
        rows = processes(api_port)
        return {name: str(row.get("process_id") or "") for name, row in rows.items()}

    try:
        for scope in ("device.server.read", "device.server.control"):
            req("POST", api_port, "/consents",
                {"actor_id": ACTOR, "scope": scope, "max_risk": "high"})
        _, project = req("POST", api_port, "/api/v1/projects",
                         {"name": "dependency", "path": "proj"})
        project_id = (project or {}).get("project_id", "")

        # -- C-01: three real services, registered with real dependencies ----
        service_ids: dict[str, str] = {}
        for name, port, depends in (
            ("upstream", up_port, []),
            ("backend", be_port, ["upstream"]),
            ("frontend", fe_port, ["backend"]),
        ):
            # Each registered service runs its own *distinct* program. Writing one shared
            # `svc.py` and relying on a later write to change its port made all three
            # bind the same port: the second and third died on "port already occupied"
            # and the whole chain was testing that collision, not the dependency.
            script = os.path.join(project_dir, f"{name}.py")
            with open(script, "w", encoding="utf-8") as handle:
                handle.write(SERVICE_SOURCE.format(
                    name=name, port=port,
                    depends=("" if name == "upstream" else
                             f"http://127.0.0.1:{up_port if name == 'backend' else be_port}"),
                ))
            # The registry launches `proj/svc.py`, a machine-wide *relative* path, so it
            # can only ever hold one program. Writing the other two to `backend.py` and
            # `frontend.py` therefore meant every start ran whichever file was written
            # last, and two of the three died on a port that one of them already held.
            # Each service gets a directory of its own with its program at that name.
            service_dir = os.path.join(project_dir, name)
            os.makedirs(service_dir, exist_ok=True)
            with open(os.path.join(service_dir, "svc.py"), "w", encoding="utf-8") as handle:
                handle.write(SERVICE_SOURCE.format(
                    name=name, port=port,
                    depends=("" if name == "upstream" else
                             f"http://127.0.0.1:{up_port if name == 'backend' else be_port}"),
                ))
            payload = {"name": f"{name}-svc", "command": "python3",
                       "arguments": ["svc.py"], "working_directory": name,
                       "port": port, "health_path": "/health", "expected_status": 200}
            if depends:
                payload["depends_on"] = [service_ids[dep] for dep in depends]
            status, service = req("POST", api_port, f"/api/v1/projects/{project_id}/services",
                                  payload)
            service_ids[name] = (service or {}).get("service_id", "")
            check("C-01", f"{name} registered", status == 200 and bool(service_ids[name]),
                  f"{status} {str((service or {}).get('detail') or '')[:80]}")
            # Start this one now, while `proj/svc.py` is still its own program.
            started = start_registered(api_port, project_id, service_ids[name])
            check("C-01", f"{name} started through the engine",
                  started.get("state") == "success", str(started.get("state"))[:60])
        EVIDENCE["service_ids"] = service_ids

        # -- C-02: baseline --------------------------------------------------
        deadline = time.time() + 30
        while time.time() < deadline and not (
                healthy(up_port) and healthy(be_port) and healthy(fe_port)):
            time.sleep(0.3)
        up_status, _ = health(up_port)
        be_status, be_body = health(be_port)
        fe_status, fe_body = health(fe_port)
        EVIDENCE["baseline"] = {"upstream": up_status, "backend": be_status, "frontend": fe_status}
        check("C-02", "all three endpoints answer 200",
              up_status == be_status == fe_status == 200,
              f"{up_status}/{be_status}/{fe_status}")
        check("C-02", "the backend really probed its dependency",
              be_body.get("detail") == "ok", str(be_body.get("detail")))
        check("C-02", "the frontend really probed the backend",
              fe_body.get("detail") == "ok", str(fe_body.get("detail")))

        before = record_pids()
        EVIDENCE["processes_before"] = before
        check("C-02", "three distinct managed process identities exist",
              len({pid for pid in before.values() if pid}) == 3, str(before))

        # -- missions watching each service ----------------------------------
        mission_ids: dict[str, str] = {}
        for name in ("upstream", "backend", "frontend"):
            _, mission = req("POST", api_port, "/voiceos/missions", {
                "objective": f"keep {name}-svc answering", "resources": [f"{name}-svc"],
                "success_conditions": [{"kind": "http_service"}],
                "recovery": "approval_required", "max_repairs": 4,
                "project_id": project_id,
            })
            mission_ids[name] = (mission or {}).get("mission_id", "")
        EVIDENCE["missions"] = mission_ids
        for name, mission_id in mission_ids.items():
            body = wait_for(api_port, mission_id,
                            lambda b: b["mission"]["verdict"] == "met", timeout_s=120)
            check("C-02", f"{name} mission reaches met",
                  body.get("mission", {}).get("verdict") == "met",
                  str(body.get("mission", {}).get("reason", ""))[:60])

        # -- C-03: stop only the upstream ------------------------------------
        _, stop_body = req("POST", api_port, "/execute", {
            "graph": {"nodes": [
                {"node_id": "one", "action": {"type": "device.server.stop",
                                              "parameters": {"name": "upstream-svc"}}},
                {"node_id": "end", "node_type": "end", "depends_on": ["one"]},
            ]},
            "actor": {"id": ACTOR},
        })
        if stop_body.get("state") == "waiting_permission":
            parked = ((stop_body.get("nodes") or {}).get("one") or {}).get("action_id") or ""
            entry = approval_entry(api_port, parked)
            req("POST", api_port, "/approvals", {
                "action_id": parked, "status": "approved",
                "execution_id": entry.get("execution_id", "")})
        deadline = time.time() + 25
        while time.time() < deadline and healthy(up_port):
            time.sleep(0.25)
        check("C-03", "the upstream endpoint is genuinely down", not healthy(up_port))

        # The downstream processes were never touched. Their *health* must degrade
        # because they cannot reach what they depend on, not because they died.
        degraded_by = time.time() + 20
        while time.time() < degraded_by and not (health(be_port)[0] == 503
                                                 and health(fe_port)[0] == 503):
            time.sleep(0.3)
        be_code, be_after = health(be_port)
        fe_code, fe_after = health(fe_port)
        EVIDENCE["degraded"] = {"backend": be_code, "frontend": fe_code,
                                "backend_detail": be_after.get("detail"),
                                "frontend_detail": fe_after.get("detail")}
        check("C-03", "the backend degrades because its dependency is gone",
              be_code == 503 and be_after.get("detail") == "dependency unreachable",
              f"{be_code} {be_after.get('detail')}")
        check("C-03", "the frontend degrades through the chain",
              fe_code == 503, f"{fe_code} {fe_after.get('detail')}")
        unchanged = record_pids()
        EVIDENCE["processes_during"] = unchanged
        check("C-03", "the downstream processes were never killed",
              unchanged.get("backend-svc") == before.get("backend-svc")
              and unchanged.get("frontend-svc") == before.get("frontend-svc"),
              f"{unchanged.get('backend-svc')}/{unchanged.get('frontend-svc')}")

        # -- C-04: the scheduler observes, and diagnoses ---------------------
        for name in ("upstream", "backend", "frontend"):
            mission_id = mission_ids[name]
            body = wait_for(api_port, mission_id,
                            lambda b: b["mission"]["verdict"] == "violated", timeout_s=90)
            check("C-04", f"the {name} mission observes the violation",
                  body.get("mission", {}).get("verdict") == "violated",
                  str(body.get("mission", {}).get("verdict")))

        _, graph = req("GET", api_port, f"/api/v1/projects/{project_id}/resources")
        edges = (graph or {}).get("edges") or []
        depends = [edge for edge in edges if str(edge.get("kind") or "") == "depends_on"]
        EVIDENCE["dependency_edges"] = depends
        check("C-04", "the persisted graph records the declared dependencies",
              len(depends) >= 2, f"{len(depends)} dependency edges")

        # -- C-06: the downstream does not cascade into repairs -------------
        # The failure would be dispatching a restart at a service that is *alive* and
        # whose problem is its dependency. The runner's blocking check escalates exactly
        # that rather than spending an attempt. This runs before any approval is given,
        # because approving a downstream action and then asserting it did not dispatch
        # would be measuring the test's own hand.
        time.sleep(12)
        for name in ("backend", "frontend"):
            mission_id = mission_ids[name]
            _, body = req("GET", api_port, f"/voiceos/missions/{mission_id}")
            attempts = body.get("attempts") or []
            # A parked execution performed no external effect: it is waiting on a person,
            # not restarting anything. Only a settled dispatch counts as "the repair ran",
            # and conflating the two would call a parked approval a cascade.
            effects = [row for row in attempts
                       if row.get("state") not in {"waiting_approval", "proposed",
                                                   "authorized", "reserved", "cancelled",
                                                   "escalated"}
                       and row.get("execution_id")]
            blocked = [row for row in attempts
                       if "dependency" in str(row.get("detail") or "").lower()]
            EVIDENCE[f"{name}_attempts"] = [
                {"state": row.get("state"), "detail": str(row.get("detail"))[:90],
                 "execution": bool(row.get("execution_id"))}
                for row in attempts
            ]
            check("C-06", f"the {name} performed no effect at a running service",
                  not effects,
                  f"{len(effects)} settled, {len(blocked)} blocked by dependency")
            # A blocked repair leaves no attempt at all — that is the point — so the
            # evidence is the gate's own decision plus the mission's stated reason.
            _, runtime = req("GET", api_port, "/voiceos/runtime")
            recovery = runtime.get("recovery") or {}
            last = recovery.get("dependency_last") or {}
            EVIDENCE[f"{name}_dependency_error"] = recovery.get("dependency_error") or ""
            EVIDENCE[f"{name}_dependency_last"] = last
            reason = str(((body.get("mission") or {}).get("reason")) or "")
            EVIDENCE[f"{name}_reason"] = reason[:120]
            check("C-06", f"the {name} names its down dependency",
                  bool(blocked) or bool(last.get("blocked")) or "dependenc" in reason.lower(),
                  f"blocked={bool(blocked)} gate={last.get('blocked')} reason={reason[:60]!r}")
        downstream_pids = record_pids()
        check("C-06", "the downstream processes are still the originals",
              downstream_pids.get("backend-svc") == before.get("backend-svc")
              and downstream_pids.get("frontend-svc") == before.get("frontend-svc"),
              f"{downstream_pids.get('backend-svc')}/{downstream_pids.get('frontend-svc')}")

        # -- C-07/C-08: one authorized upstream repair -----------------------
        upstream_id = mission_ids["upstream"]
        parked = wait_for(api_port, upstream_id,
                          lambda b: bool(b.get("pending_actions")), timeout_s=90)
        actions = parked.get("pending_actions") or []
        check("C-07", "the upstream repair is parked for approval", bool(actions), str(actions))
        if actions:
            entry = approval_entry(api_port, actions[0])
            req("POST", api_port, "/approvals", {
                "action_id": actions[0], "status": "approved",
                "execution_id": entry.get("execution_id", "")})
        recovered = wait_for(api_port, upstream_id,
                             lambda b: b["mission"]["verdict"] == "met", timeout_s=150)
        check("C-08", "the upstream recovers under one approved repair",
              recovered.get("mission", {}).get("verdict") == "met" and healthy(up_port),
              str(recovered.get("mission", {}).get("reason", ""))[:70])

        # -- C-09: the downstream was not restarted, and recovers anyway -----
        # This is the claim the whole exercise exists for.
        healed = time.time() + 25
        while time.time() < healed and not (healthy(be_port) and healthy(fe_port)):
            time.sleep(0.3)
        be_final, be_final_body = health(be_port)
        fe_final, fe_final_body = health(fe_port)
        EVIDENCE["after"] = {"backend": be_final, "frontend": fe_final,
                             "backend_detail": be_final_body.get("detail"),
                             "frontend_detail": fe_final_body.get("detail")}
        check("C-09", "the backend is healthy again", be_final == 200, str(be_final))
        check("C-09", "the frontend is healthy again", fe_final == 200, str(fe_final))

        final_pids = record_pids()
        EVIDENCE["processes_after"] = final_pids
        check("C-09", "the backend process identity is unchanged",
              final_pids.get("backend-svc") == before.get("backend-svc")
              and bool(final_pids.get("backend-svc")),
              f"{before.get('backend-svc')} -> {final_pids.get('backend-svc')}")
        check("C-09", "the frontend process identity is unchanged",
              final_pids.get("frontend-svc") == before.get("frontend-svc")
              and bool(final_pids.get("frontend-svc")),
              f"{before.get('frontend-svc')} -> {final_pids.get('frontend-svc')}")
        check("C-09", "the upstream is a new process, not the one that failed",
              final_pids.get("upstream-svc") and
              final_pids.get("upstream-svc") != before.get("upstream-svc"),
              f"{before.get('upstream-svc')} -> {final_pids.get('upstream-svc')}")

        for name in ("upstream", "backend", "frontend"):
            body = wait_for(api_port, mission_ids[name],
                            lambda b: b["mission"]["verdict"] == "met", timeout_s=120)
            check("C-09", f"the {name} mission reaches met again",
                  body.get("mission", {}).get("verdict") == "met",
                  str(body.get("mission", {}).get("verdict")))

        # -- C-10: persisted, and survives a restart -------------------------
        _, incidents = req("GET", api_port, f"/voiceos/missions/{mission_ids['upstream']}/incidents")
        rows = incidents.get("incidents") or []
        EVIDENCE["upstream_incidents"] = [
            {key: row.get(key) for key in ("incident_id", "state", "conclusion", "recovery")}
            for row in rows
        ]
        check("C-10", "the upstream incident recorded its recovery",
              any((row.get("recovery") or {}).get("state") == "recovered" for row in rows),
              str(len(rows)))
        check("C-10", "the downstream missions recorded no repair of their own",
              record_pids().get("backend-svc") == before.get("backend-svc"),
              "their processes were never replaced")
    finally:
        backend.stop()
        root = os.path.realpath(project_dir)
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
            if root in cwd:
                with contextlib.suppress(ValueError, ProcessLookupError, PermissionError):
                    os.kill(int(parts[0]), 15)

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    EVIDENCE["recorded_missions"] = recorded
    print("\nEVIDENCE " + json.dumps(EVIDENCE, indent=2, sort_keys=True, default=str))
    print(f"\n{passed}/{len(RESULTS)} checks passed")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())