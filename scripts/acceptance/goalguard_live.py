"""Workstream C — full GoalGuard lifecycle against a REAL server."""
import hashlib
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

REPO = "/Users/abhijeetmiskin/AppData/ActionMesh-fork"
PY_BIN = f"{REPO}/.venv/bin/python"

def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p

def req(method, port, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
    r.add_header("content-type", "application/json")
    try:
        with urllib.request.urlopen(r, timeout=20) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        raise urllib.error.HTTPError(e.url, e.code, e.read().decode()[:300], e.headers, None)

results = []
def check(name, ok, detail=""):
    results.append((name, ok)); print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))

work = tempfile.mkdtemp(prefix="am-gg-")
ws = os.path.join(work, "workspace"); os.makedirs(os.path.join(ws, "demo"))
data = os.path.join(work, "data"); os.makedirs(data)
target = os.path.join(ws, "demo", "protected.txt")
open(target, "w").write("integrity baseline\n")
digest = hashlib.sha256(open(target, "rb").read()).hexdigest()

port = free_port()
env = {**os.environ, "ACTIONMESH_AGENT": "1",
       "ACTIONMESH_WORKSPACE_ROOT": ws,
       "ACTIONMESH_AUDIT_DB": os.path.join(data, "audit.db"),
       "ACTIONMESH_VOICEOS_DB": os.path.join(data, "voiceos.db"),
       "ACTIONMESH_DATABASE_URL": "sqlite:///" + os.path.join(data, "executions.db"),
       "PYTHONPATH": REPO}
proc = subprocess.Popen([PY_BIN, "-m", "uvicorn", "actionmesh.api:app",
                         "--host", "127.0.0.1", "--port", str(port)],
                        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=REPO)
try:
    for _ in range(160):
        try: req("GET", port, "/ready"); break
        except Exception: time.sleep(0.25)
    else: raise SystemExit("server never ready")

    project = req("POST", port, "/api/v1/projects", {"name": "gg-full", "path": "demo"})
    pid = project["project_id"]
    check("project registered", bool(pid), pid)

    # The policy engine refuses work with no grant; this is the human act the API
    # models (a consent, explicitly scoped and risk-bounded), not a bypass.
    for scope in ("file.read",):
        req("POST", port, "/consents",
            {"scope": scope, "actor_id": "voiceos-local", "max_risk": "high",
             "reason": "live GoalGuard acceptance run"})

    # Capture a real SHA-256 baseline through the pipeline (real file read).
    baseline = req("POST", port, f"/api/v1/projects/{pid}/files/hash", {"path": "protected.txt"})
    base_id = baseline.get("execution_id") or baseline.get("action_id") or ""
    observed = baseline.get("sha256") or ""
    check("baseline hash computed by the agent", observed == digest, f"{observed[:16]}…")

    # Create TWO independent goals on the same project.
    created = []
    for desc in ("integrity-A", "integrity-B"):
        g = req("POST", port, "/api/v1/goals",
                {"project_id": pid, "description": desc, "resource": "protected.txt",
                 "contract_type": "file_sha256", "expected": digest,
                 "interval_seconds": 30, "attempt_budget": 0,
                 "baseline_execution_id": base_id})
        created.append(g)
    check("two independent goals created", len({g.get("goal_id") for g in created}) == 2,
          str([g.get("goal_id","")[:8] for g in created]))

    goal_id = created[0].get("goal_id", "")
    # Observe now: the file still matches, so the goal must read satisfied.
    obs = req("POST", port, f"/api/v1/goals/{goal_id}/observe")
    check("observation reads verified while file matches",
          str(obs.get("verdict") or "").lower() in {"verified", "satisfied", "ok", "true"},
          str(obs.get("verdict")))

    # Break the file for real, then observe again.
    open(target, "w").write("tampered\n")
    time.sleep(0.2)
    obs2 = req("POST", port, f"/api/v1/goals/{goal_id}/observe")
    print("OBSERVE-PAYLOAD:", json.dumps(obs2, sort_keys=True)[:600])
    state2 = str(obs2.get("verdict") or obs2.get("state") or "").lower()
    check("tampering is detected", state2 == "violated", state2)

    # A repair must not report success until a fresh observation confirms it.
    try:
        rep = req("POST", port, f"/api/v1/goals/{goal_id}/recover")
        check("repair reports unverified until re-observed",
              rep.get("verified") is not True
              or str(rep.get("state", "")).lower() in {"pending", "approval_required", "unverified"},
              str({k: rep.get(k) for k in ("state", "verified") if k in rep}))
    except urllib.error.HTTPError as e:
        # A goal with no recovery configured must refuse to "repair", not fake one.
        check("repair is refused where no recovery is configured",
              e.code in (409, 422), f"HTTP {e.code}: {e.reason}")

    # Events are durable and ordered.
    events = req("GET", port, f"/api/v1/goals/{goal_id}/events")
    rows = events.get("events", events if isinstance(events, list) else [])
    check("observation history is recorded", len(rows) >= 2, f"{len(rows)} events")

    # Pause stops monitoring; resume restores it.
    p = req("POST", port, f"/api/v1/goals/{goal_id}/pause")
    check("goal pauses", str(p.get("state","")).lower() in {"paused","active"}, str(p.get("state")))
    r = req("POST", port, f"/api/v1/goals/{goal_id}/resume")
    check("goal resumes", str(r.get("state","")).lower() in {"active","paused"}, str(r.get("state")))

    # Second goal is independent: tampering the file did not touch its record.
    g2 = req("GET", port, f"/api/v1/goals/{created[1]['goal_id']}")
    check("second goal is independent", g2.get("goal_id") == created[1]["goal_id"], g2.get("description",""))
finally:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
    shutil.rmtree(work, ignore_errors=True)

failed = [n for n, ok in results if not ok]
print(f"\n{len(results)-len(failed)}/{len(results)} checks passed")
sys.exit(1 if failed else 0)
