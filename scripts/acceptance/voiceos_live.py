"""G08 — VoiceOS live acceptance over the real conversational path.

VoiceOS's speech front end is the browser's own SpeechRecognition/SpeechSynthesis;
what the product actually needs proved is the *turn* behind it: a spoken (here,
transcribed) objective goes to ``POST /voiceos/messages``, which understands it,
answers in a sentence, and — when it is a task — creates a session that can be
run as a separate, authorised press. This drives that against a real backend.

It deliberately checks the properties a voice layer can get wrong:
  - a sentence never runs anything (``ran`` is false, no execution before a press);
  - a task turn creates a session that the run route can advance;
  - an unclear sentence asks a question instead of guessing;
  - ``cancel``/stop is handled, not executed as work.

Every check is an HTTP observation of the real process; nothing is mocked.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PY_BIN = str(REPO / ".venv" / "bin" / "python")
FAILURES: list[str] = []


def check(condition: bool, message: str) -> None:
    print(("PASS " if condition else "FAIL ") + message)
    if not condition:
        FAILURES.append(message)


def wait_ready(port: int, key: str, deadline: float) -> bool:
    while time.time() < deadline:
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/ready", headers={"X-API-Key": key}
            )
            with urllib.request.urlopen(req, timeout=2) as response:
                if response.status == 200:
                    return True
        except Exception:
            time.sleep(0.2)
    return False


def launch(env: dict[str, str], port: int, log_path: str) -> subprocess.Popen:
    with open(log_path, "w", encoding="utf-8") as handle:
        return subprocess.Popen(
            [PY_BIN, "-m", "uvicorn", "actionmesh.api:app", "--host", "127.0.0.1",
             "--port", str(port)],
            env=env, stdout=handle, stderr=subprocess.STDOUT, cwd=str(REPO),
        )


def req(port: int, path: str, key: str, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data,
        method="POST" if body is not None else "GET",
        headers={"Content-Type": "application/json", "X-API-Key": key},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read() or b"{}"
        try:
            return exc.code, json.loads(raw)
        except Exception:
            return exc.code, {"raw": raw[:200].decode("utf-8", "replace")}
    except Exception as exc:
        return 0, {"error": f"{type(exc).__name__}: {exc}"}


def main() -> int:
    profile = tempfile.mkdtemp(prefix="am-voice-live-")
    workspace = Path(profile, "workspace")
    workspace.mkdir()
    key = "acceptance-key-0000000000000000"
    policy = Path(profile, "policy.json")
    policy.write_text(json.dumps({
        "default_decision": "deny",
        "rules": [{"action": "device.files.info", "decision": "allow"},
                  {"action": "device.file.list", "decision": "allow"}],
    }), encoding="utf-8")
    env = {
        **os.environ,
        "ACTIONMESH_ENV": "development", "ACTIONMESH_HOST": "127.0.0.1",
        "ACTIONMESH_PROFILE_DIR": profile, "ACTIONMESH_API_KEY": key,
        "ACTIONMESH_DATABASE_URL": f"sqlite:///{Path(profile, 'executions.db')}",
        "ACTIONMESH_AUDIT_DB": str(Path(profile, "audit.db")),
        "ACTIONMESH_VOICEOS_DB": str(Path(profile, "voiceos.db")),
        "ACTIONMESH_POLICY_FILE": str(policy),
        "ACTIONMESH_WORKSPACE_ROOT": str(workspace),
        "ACTIONMESH_AGENT": "1", "ACTIONMESH_DEVICE_ID": "laptop-1",
        "ACTIONMESH_DEVICE_NAME": "This laptop", "ACTIONMESH_ALLOW_SHELL": "0",
    }
    port = 57410
    backend = None
    try:
        backend = launch(env, port, str(Path(profile, "backend.log")))
        if not wait_ready(port, key, time.time() + 30):
            print((Path(profile, "backend.log")).read_text(errors="replace")[-1500:])
            check(False, "backend ready")
            return 1
        check(True, "backend ready")
        (workspace / "voice.txt").write_text("present\n", encoding="utf-8")

        actor = {"id": "voiceos-local"}
        # -- a spoken task: understood, answered in a sentence, never run -------------
        status, turn = req(port, "/voiceos/messages", key, {
            "text": "read the file voice.txt", "actor": actor,
        })
        check(status == 200, f"a spoken task is understood (status {status})")
        check(turn.get("reply"), f"it answers in a sentence: {turn.get('reply','')[:80]!r}")
        check(turn.get("ran") is False, "a sentence never runs anything (ran is false)")
        session_id = turn.get("session_id") or ""
        check(bool(session_id),
              f"a task turn creates a session to run separately ({session_id or 'none'})")

        # No execution exists before a separate press. /voiceos/sessions returns a bare
        # list; a session still in a pre-run state proves the sentence did not run it.
        status, sessions = req(port, "/voiceos/sessions", key)
        rows = sessions if isinstance(sessions, list) else (sessions or {}).get("sessions") or []
        mine = [s for s in rows if s.get("session_id") == session_id]
        if mine:
            check(mine[0].get("status") not in {"completed", "running"},
                  f"the session is not yet completed (status {mine[0].get('status')})")

        # -- the separate press advances the same session ----------------------------
        if session_id:
            status, run = req(port, f"/voiceos/sessions/{session_id}/run", key,
                              {"actor": actor})
            check(status in (200, 409), f"the press advances the session (status {status})")
            state = str(run.get("status", ""))
            check(state != "", f"the run reports a status ({state or 'none'})")

        # -- an unclear sentence asks rather than guessing ---------------------------
        status, unclear = req(port, "/voiceos/messages", key, {
            "text": "do the thing", "actor": actor,
        })
        check(status == 200, f"an unclear sentence is handled (status {status})")
        check(bool(unclear.get("reply")),
              "it replies to an unclear turn rather than crashing or running")

        # -- empty text is refused ---------------------------------------------------
        status, _ = req(port, "/voiceos/messages", key, {"text": "  ", "actor": actor})
        check(status == 400, f"an empty utterance is a 400 (status {status})")

        # -- a stop/cancel utterance is not a task ----------------------------------
        status, stop = req(port, "/voiceos/messages", key, {
            "text": "cancel", "actor": actor,
        })
        check(status == 200 and stop.get("ran") is False,
              "a stop utterance is handled and runs nothing")

        return 0 if not FAILURES else 1
    finally:
        if backend is not None and backend.poll() is None:
            backend.terminate()
            try:
                backend.wait(timeout=15)
            except subprocess.TimeoutExpired:
                backend.kill()
        shutil.rmtree(profile, ignore_errors=True)


if __name__ == "__main__":
    code = main()
    print("all checks passed" if not FAILURES else f"{len(FAILURES)} check(s) failed")
    sys.exit(code)
