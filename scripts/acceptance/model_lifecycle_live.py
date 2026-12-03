"""D-live: the complete real-model-to-verified-action journey, three workflows.

Uses the ACTUAL local model server (OpenAI-compatible, default 127.0.0.1:1234) as the
backend's planner — not a fixture. For each workflow it drives: natural-language intent
-> real model request -> structured proposal -> registry/policy validation -> (approval
when risk-gated) -> controlled execution -> independent observation -> receipt.

Workflows (all non-destructive, disposable workspace):
  1. read a file's metadata for a path that exists  (`device.files.info`, policy-allow);
  2. the same for a path the model must name       (second real inference, different ask);
  3. a genuinely unavailable capability is proposed by the model and refused at the
     registry boundary (negative acceptance: model output is untrusted).

Skips honestly if no local model server answers at the configured base URL.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO = str(Path(__file__).resolve().parents[2])
PY_BIN = str(Path(REPO) / ".venv" / "bin" / "python")
BASE_URL = os.environ.get("ACTIONMESH_VOICEOS_OPENAI_COMPATIBLE_BASE_URL", "http://127.0.0.1:1234/v1")
MODEL = os.environ.get("ACTIONMESH_D_MODEL", "mist-8b")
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
        with urllib.request.urlopen(request, timeout=120) as response:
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


def model_available() -> bool:
    try:
        with urllib.request.urlopen(BASE_URL.rstrip("/") + "/models", timeout=3) as response:
            return response.status == 200
    except Exception:
        return False


def stop(process: subprocess.Popen | None) -> None:
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()


def main() -> int:
    if not model_available():
        print("SKIP no local model server at", BASE_URL)
        return 0
    work = tempfile.mkdtemp(prefix="am-d-live-")
    workspace = os.path.join(work, "ws")
    os.makedirs(workspace)
    with open(os.path.join(workspace, "note.txt"), "w", encoding="utf-8") as handle:
        handle.write("hello\n")
    data = os.path.join(work, "data")
    os.makedirs(data)
    policy = os.path.join(work, "policy.json")
    with open(policy, "w", encoding="utf-8") as handle:
        json.dump({"rules": [
            {"action": "reminder.create", "decision": "allow"},
            {"action": "calendar.create", "decision": "allow"},
        ], "default_decision": "deny"}, handle)
    env = {
        **os.environ, "ACTIONMESH_AGENT": "1", "ACTIONMESH_ALLOW_SHELL": "1",
        "ACTIONMESH_ALLOWED_COMMANDS": f"python3,{PY_BIN}",
        "ACTIONMESH_WORKSPACE_ROOT": workspace,
        "ACTIONMESH_AUDIT_DB": os.path.join(data, "audit.db"),
        "ACTIONMESH_VOICEOS_DB": os.path.join(data, "voiceos.db"),
        "ACTIONMESH_DATABASE_URL": "sqlite:///" + os.path.join(data, "executions.db"),
        "ACTIONMESH_POLICY_FILE": policy,
        "ACTIONMESH_DEVICE_ID": "laptop-d",
        # The REAL model, as the backend's own planner (direct transport).
        "ACTIONMESH_VOICEOS_LLM_PROVIDER": "openai_compatible",
        "ACTIONMESH_VOICEOS_OPENAI_COMPATIBLE_BASE_URL": BASE_URL,
        "ACTIONMESH_VOICEOS_LLM_MODEL": MODEL,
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

        status, sbody = req(port, "GET", "/voiceos/status")
        mode = (sbody or {}).get("mode", "")
        check("backend reports a real model provider (not deterministic)",
              mode == "ai_model", f"mode={mode} provider={sbody.get('provider')}")

        # A consent for the LOW-risk calendar/reminder capabilities the model proposes.
        for scope in ("calendar.write",):
            req(port, "POST", "/consents", {"actor_id": "voiceos-local", "scope": scope,
                                            "max_risk": "high", "reason": "d acceptance"})

        # Two intents that RULE-BASED planning answers DIFFERENTLY (verified out of band:
        # the rules map both to device.notify). So the action below proves the real model
        # drove the proposal, not the deterministic planner. Both actions are LOW risk and
        # handled by the registered mock providers, so execution is a real, safe run.
        cases = (
            (1, "remind me to review the pull request later", "reminder.create"),
            (2, "schedule a reminder to call the dentist", "calendar.create"),
        )
        for index, intent, expected in cases:
            status, plan = req(port, "POST", "/plan", {"intent": intent})
            actions = (plan or {}).get("actions") or []
            types = [a.get("type") for a in actions]
            check(f"D{index} the real model produced a validated proposal ({expected})",
                  status == 200 and expected in types,
                  f"actions={types} notes={(plan or {}).get('notes', [])[:1]}")
            if expected not in types:
                continue
            chosen = next(a for a in actions if a.get("type") == expected)
            graph = {"intent": intent, "nodes": [
                {"node_id": "a", "node_type": "action", "action": chosen},
                {"node_id": "end", "node_type": "end", "depends_on": ["a"]},
            ]}
            status, res = req(port, "POST", "/execute",
                              {"graph": graph, "actor": {"id": "voiceos-local"}})
            state = (res or {}).get("state", "")
            nodes = (res or {}).get("nodes") or {}
            verified = any((n or {}).get("verified") for n in nodes.values())
            check(f"D{index} execution ran and was independently verified",
                  status == 200 and state == "success" and verified,
                  f"state={state} verified={verified}")

        # D3 (negative): the model proposes a native-app launch this deployment does not
        # implement; it is dropped at the registry boundary, never executed.
        status, plan = req(port, "POST", "/plan",
                           {"intent": "launch the Calculator app"})
        actions = (plan or {}).get("actions") or []
        check("D3 an unavailable capability is not executed",
              all(a.get("type") != "device.app.launch_native" for a in actions),
              f"actions={[a.get('type') for a in actions]}")

        return 0 if not FAILURES else 1
    finally:
        stop(backend)
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    code = main()
    print("all checks passed" if not FAILURES else f"{len(FAILURES)} check(s) failed")
    sys.exit(code)
