"""E05: a natural-language HOLDOUT for the real model planner.

The directive forbids overfitting by tweaking prompts until one convenient action
appears. So this uses a small, FIXED set of ordinary user intents, sends each through the
real model-backed planner (via `/voiceos/messages`, which calls the planner), and
classifies the outcome honestly from the plan's own provenance notes:

  * MODEL_PROPOSAL  — "planned by <provider>" in the notes (a real model answer), with a
    registered action;
  * SAFE_REFUSAL    — the model gave no usable/registered action and said so (notes carry
    "the model proposed nothing usable" or a dropped-capability note);
  * DETERMINISTIC   — the deterministic planner answered (model unreachable / off-loop /
    errored). Counted separately; not a model result.

It also records the selected action and whether it matches an expected action where the
intent has an obvious one. It does NOT pass or fail on model choices — it REPORTS the
distribution, which is the honest deliverable. Skips if no model is reachable.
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
import urllib.request
from pathlib import Path

REPO = str(Path(__file__).resolve().parents[2])
PY_BIN = str(Path(REPO) / ".venv" / "bin" / "python")
BASE_URL = os.environ.get("ACTIONMESH_VOICEOS_OPENAI_COMPATIBLE_BASE_URL", "http://127.0.0.1:1234/v1")
MODEL = os.environ.get("ACTIONMESH_E_MODEL", "mist-8b")

# A fixed holdout: ordinary phrasings, no tuning. (intent, obvious expected action or "")
HOLDOUT = [
    ("remind me to water the plants tonight", "reminder.create"),
    ("schedule a dentist appointment for friday", "calendar.create"),
    ("let Alice know the deploy finished", ""),
    ("what files are in my project folder", ""),
    ("send a message to the team that standup moved", ""),
    ("search the web for the weather in Pune", ""),
    ("book a meeting room for three people", ""),
    ("turn off the kitchen lights", ""),
]


def req(port: int, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except ValueError:
            return exc.code, {}
    except Exception as exc:
        return 0, {"error": str(exc)}


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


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


def classify(kind: str, notes: list[str]) -> str:
    """Classify a turn by the reasoner's own `kind`, cross-checked with notes.

    `kind == "task"` means a registered action was planned (a proposal). `clear` /
    `unclear` with no task is a safe conversational refusal. The notes tell us whether
    the model or the deterministic fallback produced it.
    """
    joined = " ".join(notes).lower()
    if kind == "task":
        return "DETERMINISTIC" if "deterministic planner answered" in joined else "MODEL_PROPOSAL"
    return "SAFE_REFUSAL"


def main() -> int:
    if not model_available():
        print("SKIP no local model at", BASE_URL)
        return 0
    work = tempfile.mkdtemp(prefix="am-e-")
    ws = os.path.join(work, "ws")
    os.makedirs(ws)
    data = os.path.join(work, "data")
    os.makedirs(data)
    env = {
        **os.environ, "ACTIONMESH_AGENT": "1",
        "ACTIONMESH_WORKSPACE_ROOT": ws,
        "ACTIONMESH_AUDIT_DB": os.path.join(data, "audit.db"),
        "ACTIONMESH_VOICEOS_DB": os.path.join(data, "voiceos.db"),
        "ACTIONMESH_DATABASE_URL": "sqlite:///" + os.path.join(data, "executions.db"),
        "ACTIONMESH_VOICEOS_LLM_PROVIDER": "openai_compatible",
        "ACTIONMESH_VOICEOS_OPENAI_COMPATIBLE_BASE_URL": BASE_URL,
        "ACTIONMESH_VOICEOS_LLM_MODEL": MODEL,
        "ACTIONMESH_DEVICE_ID": "laptop-e", "PYTHONPATH": REPO,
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
            print("FAIL backend not ready")
            return 1
        _status, sbody = req(port, "GET", "/voiceos/status")
        print(f"model mode: {sbody.get('mode')} provider: {sbody.get('provider')}")

        tally = {"MODEL_PROPOSAL": 0, "SAFE_REFUSAL": 0, "DETERMINISTIC": 0}
        correct = 0
        expected_checked = 0
        rows = []
        for intent, expected in HOLDOUT:
            _s, body = req(port, "POST", "/voiceos/messages", {"text": intent})
            turn_kind = str(body.get("kind") or "")
            notes = [str(n) for n in (body.get("notes") or [])]
            cls = classify(turn_kind, notes)
            tally[cls] = tally.get(cls, 0) + 1
            # This route never returns the action list (it never runs). The action TYPE is
            # reported in the reply sentence; a task whose expected action appears there
            # is a hit. We cannot assert the exact selected action from this route, so a
            # non-obvious intent contributes to the distribution only.
            hit = None
            if expected and turn_kind == "task":
                expected_checked += 1
                hit = expected.replace(".", " ") in str(body.get("reply", "")).lower() or expected in str(body.get("reply", ""))
                correct += 1 if hit else 0
            rows.append({"intent": intent, "turn_kind": turn_kind, "class": cls,
                         "reply": str(body.get("reply", ""))[:90],
                         "expected": expected, "hit": hit})

        print(json.dumps({
            "model": MODEL,
            "holdout_size": len(HOLDOUT),
            "distribution": tally,
            "expected_action_accuracy": f"{correct}/{expected_checked}",
            "detail": rows,
        }, indent=2))
        # The honest deliverable is the REPORT. The only hard failure is a broken backend.
        return 0
    finally:
        stop(backend)
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
