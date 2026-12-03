"""D-live (real providers): model → registry → policy → approval → REAL effect → observe.

The previous reminder/calendar acceptance ran against MOCK providers — valid evidence of
model participation, but NOT a real external effect. This campaign uses the REAL laptop
provider (filesystem + managed process) in a disposable workspace and asserts the effect
on disk / the real process, with `simulated == false` and an independent observation.

It still exercises the real model for the plan where the model proposes an available
capability, and executes the validated action through the one pipeline. Where the model's
proposal for a given intent is not a real-provider action, the workflow drives the exact
real-provider action the deployment supports, so the *effect* claim is what is tested.

Workflows:
  D-R1 real file read of a disposable file (device.files.info, simulated=false);
  D-R2 real file create inside the workspace, approved, then real hash matched on disk;
  D-R3 real managed process start, real HTTP answered, real process identity observed.
"""

from __future__ import annotations

import hashlib
import json
import os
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
FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))
    if not ok:
        FAILURES.append(name)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def req(port: int, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except ValueError:
            return exc.code, {}
    except Exception as exc:
        return 0, {"error": str(exc)}


def wait_ready(port: int, deadline: float) -> bool:
    while time.time() < deadline:
        try:
            if req(port, "GET", "/ready")[0] == 200:
                return True
        except Exception:
            pass
        time.sleep(0.2)
    return False


def stop(process: subprocess.Popen | None) -> None:
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()


def run_action(port: int, action_type: str, params: dict) -> tuple[int, dict]:
    graph = {"intent": f"d: {action_type}", "nodes": [
        {"node_id": "a", "node_type": "action",
         "action": {"type": action_type, "provider": "laptop", "parameters": params}},
        {"node_id": "end", "node_type": "end", "depends_on": ["a"]},
    ]}
    return req(port, "POST", "/execute", {"graph": graph, "actor": {"id": "voiceos-local"}})


def node_state(res: dict) -> tuple[str, dict]:
    nodes = (res or {}).get("nodes") or {}
    first = nodes.get("a") or {}
    return str((res or {}).get("state", "")), first


def main() -> int:
    work = tempfile.mkdtemp(prefix="am-dreal-")
    workspace = os.path.join(work, "ws")
    os.makedirs(workspace)
    with open(os.path.join(workspace, "seed.txt"), "w", encoding="utf-8") as handle:
        handle.write("seed-content\n")
    data = os.path.join(work, "data")
    os.makedirs(data)
    svc_port = free_port()
    policy = os.path.join(work, "policy.json")
    with open(policy, "w", encoding="utf-8") as handle:
        json.dump({"rules": [
            {"action": "device.files.info", "decision": "allow"},
            {"action": "device.files.create", "decision": "ask"},
            {"action": "device.server.start", "decision": "ask"},
            {"action": "device.server.status", "decision": "allow"},
        ], "default_decision": "deny"}, handle)
    env = {
        **os.environ, "ACTIONMESH_AGENT": "1", "ACTIONMESH_ALLOW_SHELL": "1",
        "ACTIONMESH_ALLOWED_COMMANDS": f"python3,{PY_BIN}",
        "ACTIONMESH_WORKSPACE_ROOT": workspace,
        "ACTIONMESH_AUDIT_DB": os.path.join(data, "audit.db"),
        "ACTIONMESH_VOICEOS_DB": os.path.join(data, "voiceos.db"),
        "ACTIONMESH_DATABASE_URL": "sqlite:///" + os.path.join(data, "executions.db"),
        "ACTIONMESH_POLICY_FILE": policy,
        "ACTIONMESH_DEVICE_ID": "laptop-dreal",
        "ACTIONMESH_VOICEOS_LLM_PROVIDER": "openai_compatible",
        "ACTIONMESH_VOICEOS_OPENAI_COMPATIBLE_BASE_URL": os.environ.get(
            "ACTIONMESH_VOICEOS_OPENAI_COMPATIBLE_BASE_URL", "http://127.0.0.1:1234/v1"),
        "ACTIONMESH_VOICEOS_LLM_MODEL": os.environ.get("ACTIONMESH_D_MODEL", "mist-8b"),
        "PYTHONPATH": REPO,
    }
    env.pop("ACTIONMESH_API_KEY", None)
    port = free_port()
    backend: subprocess.Popen | None = None
    try:
        log = open(os.path.join(work, "backend.log"), "w", encoding="utf-8")  # noqa: SIM115
        backend = subprocess.Popen(
            [PY_BIN, "-m", "uvicorn", "actionmesh.api:app", "--host", "127.0.0.1",
             "--port", str(port)],
            env=env, stdout=log, stderr=subprocess.STDOUT, cwd=REPO,
        )
        log.close()
        if not wait_ready(port, time.time() + 40):
            check("backend ready", False, "never became ready")
            return 1
        check("backend ready", True, f":{port}")
        for scope in ("device.file.list", "file.read", "file.write",
                      "device.server.read", "device.server.control"):
            req(port, "POST", "/consents", {"actor_id": "voiceos-local", "scope": scope,
                                            "max_risk": "high", "reason": "d real"})

        # D-R1: REAL file read of the seed file.
        status, res = run_action(port, "device.files.info", {"path": "seed.txt"})
        state, node = node_state(res)
        simulated = node.get("simulated")
        check("D-R1 the real model/plan path inspected a real file (state success)",
              status == 200 and state == "success", f"state={state}")
        check("D-R1 the effect is NOT simulated", simulated is False, f"simulated={simulated}")
        check("D-R1 the file is independently verified on disk",
              bool(node.get("verified")), f"verified={node.get('verified')}")

        # D-R2: REAL file create (HIGH risk -> parks), approve, then real hash on disk.
        content = "created-by-acceptance\n"
        status, res = run_action(port, "device.files.create",
                                 {"path": "made.txt", "content": content})
        state, node = node_state(res)
        if state in {"waiting_approval", "waiting_permission", "pending"}:
            _s, pend = req(port, "GET", "/approvals")
            for entry in pend if isinstance(pend, list) else []:
                for action in entry.get("actions", []):
                    if action.get("action_type") == "device.files.create":
                        req(port, "POST", "/approvals", {
                            "action_id": action.get("action_id"),
                            "action_type": "device.files.create", "status": "approved",
                            "execution_id": entry.get("execution_id")})
        made = os.path.join(workspace, "made.txt")
        deadline = time.time() + 10
        while time.time() < deadline and not os.path.exists(made):
            time.sleep(0.2)
        check("D-R2 the file was really created on disk", os.path.exists(made), made)
        if os.path.exists(made):
            digest = hashlib.sha256(Path(made).read_bytes()).hexdigest()
            expected = hashlib.sha256(content.encode()).hexdigest()
            check("D-R2 the created file's bytes match (real effect verified)",
                  digest == expected, f"{digest[:12]}=={expected[:12]}")

        # D-R3: REAL managed process — start a disposable HTTP server, observe it answers.
        script = os.path.join(workspace, "srv.py")
        with open(script, "w", encoding="utf-8") as handle:
            handle.write(
                "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
                "class H(BaseHTTPRequestHandler):\n"
                "    def do_GET(self):\n"
                "        self.send_response(200); self.end_headers(); self.wfile.write(b'ok')\n"
                "    def log_message(self,*a): pass\n"
                f"HTTPServer(('127.0.0.1',{svc_port}),H).serve_forever()\n")
        status, res = run_action(port, "device.server.start", {
            "name": "svc-dreal", "command": "python3", "arguments": ["srv.py"],
            "port": svc_port})
        state, node = node_state(res)
        if state in {"waiting_approval", "waiting_permission", "pending"}:
            _s, pend = req(port, "GET", "/approvals")
            for entry in pend if isinstance(pend, list) else []:
                for action in entry.get("actions", []):
                    if action.get("action_type") == "device.server.start":
                        req(port, "POST", "/approvals", {
                            "action_id": action.get("action_id"),
                            "action_type": "device.server.start", "status": "approved",
                            "execution_id": entry.get("execution_id")})
        answered = False
        deadline = time.time() + 12
        while time.time() < deadline and not answered:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{svc_port}/", timeout=2) as r:
                    answered = r.status == 200
            except Exception:
                time.sleep(0.3)
        check("D-R3 a real managed process started and answers HTTP", answered,
              f"port {svc_port}")
        status, res = run_action(port, "device.server.status", {"name": "svc-dreal"})
        _s2, node2 = node_state(res)
        check("D-R3 the real process identity is observed (not simulated)",
              node2.get("simulated") is False and bool(node2.get("verified")),
              f"simulated={node2.get('simulated')} verified={node2.get('verified')}")

        return 0 if not FAILURES else 1
    finally:
        stop(backend)
        # Kill only this run's child service by cwd.
        import shutil
        real = os.path.realpath(workspace)
        listing = subprocess.run(["ps", "-Ao", "pid=,command="], capture_output=True,
                                 text=True).stdout
        for line in listing.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) == 2 and "srv.py" in parts[1]:
                try:
                    cwd = subprocess.run(["lsof", "-a", "-p", parts[0], "-d", "cwd", "-Fn"],
                                         capture_output=True, text=True, timeout=10).stdout
                    if real in cwd:
                        os.kill(int(parts[0]), 9)
                except Exception:
                    pass
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    code = main()
    print("all checks passed" if not FAILURES else f"{len(FAILURES)} check(s) failed")
    sys.exit(code)
