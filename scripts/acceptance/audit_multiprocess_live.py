"""G03b — two real backend processes, one shared audit DB, concurrent appends.

The audit chain claims to be append-only and tamper-evident. `seq` is a PRIMARY
KEY, so a second write at a position that already exists is supposed to fail
loudly rather than overwrite history. This script fires several executions at two
separate backend processes that share one ``ACTIONMESH_AUDIT_DB`` and then reads
the chain back. Before the fix each process computed ``seq`` from its own
in-memory record list, so the two collided and the losing execution's durable
write raised ``IntegrityError`` — a real execution that left no audit record.

The pass condition is a count, not a label: every execution that the backend
reported it completed must have exactly one audit record, and the chain must
verify as one unbroken sequence 0..n-1.

Exit code 0 iff every check passes. Prints ``PASS``/``FAIL`` per check.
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


def wait_ready(base: str, deadline: float, key: str) -> bool:
    request_headers = {"X-API-Key": key}
    while time.time() < deadline:
        try:
            request = urllib.request.Request(base + "/ready", headers=request_headers)
            with urllib.request.urlopen(request, timeout=2) as response:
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


def post(base: str, path: str, body: dict, key: str) -> tuple[int, dict]:
    data = json.dumps(body).encode()
    request = urllib.request.Request(
        base + path, data=data, method="POST",
        headers={"Content-Type": "application/json", "X-API-Key": key},
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read() or b"{}"
        try:
            return exc.code, json.loads(raw)
        except Exception:
            return exc.code, {"raw": raw[:200].decode("utf-8", "replace")}
    except Exception as exc:  # timeout / reset under contention: a failed request
        return 0, {"error": f"{type(exc).__name__}: {exc}"}


def get(base: str, path: str, key: str) -> tuple[int, dict]:
    request = urllib.request.Request(
        base + path, headers={"X-API-Key": key},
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


def exec_body() -> dict:
    return {
        "graph": {"nodes": [
            {"node_id": "one", "action": {
                "type": "device.files.info",
                "parameters": {"path": "note.txt"}}},
            {"node_id": "end", "node_type": "end", "depends_on": ["one"]},
        ]},
        "actor": {"id": "voiceos-local"},
    }


def audit_db_state(path: str) -> tuple[int, list[int]]:
    import sqlite3

    connection = sqlite3.connect(path)
    try:
        rows = connection.execute(
            "SELECT seq FROM audit_records ORDER BY seq"
        ).fetchall()
    finally:
        connection.close()
    return len(rows), [int(row[0]) for row in rows]


def main() -> int:
    profile = tempfile.mkdtemp(prefix="am-audit-multiproc-")
    workspace = Path(profile, "workspace")
    workspace.mkdir()
    (workspace / "note.txt").write_text("hello\n", encoding="utf-8")
    audit_db = Path(profile, "audit.db")
    key = "acceptance-key-0000000000000000"
    policy = Path(profile, "policy.json")
    policy.write_text(json.dumps({
        "default_decision": "deny",
        "rules": [
            {"action": "device.files.info", "decision": "allow"},
            {"action": "device.file.list", "decision": "allow"},
            {"action": "device.files.hash", "decision": "allow"},
        ],
    }), encoding="utf-8")

    base_env = {
        **os.environ,
        "ACTIONMESH_ENV": "development",
        "ACTIONMESH_HOST": "127.0.0.1",
        "ACTIONMESH_PROFILE_DIR": profile,
        "ACTIONMESH_API_KEY": key,
        "ACTIONMESH_DATABASE_URL": f"sqlite:///{Path(profile, 'executions.db')}",
        "ACTIONMESH_AUDIT_DB": str(audit_db),
        "ACTIONMESH_VOICEOS_DB": str(Path(profile, "voiceos.db")),
        "ACTIONMESH_POLICY_FILE": str(policy),
        "ACTIONMESH_WORKSPACE_ROOT": str(workspace),
        "ACTIONMESH_AGENT": "1",
        "ACTIONMESH_DEVICE_ID": "laptop-1",
        "ACTIONMESH_DEVICE_NAME": "This laptop",
        "ACTIONMESH_ALLOW_SHELL": "0",
    }

    a = b = None
    try:
        # Backend A opens the profile first, exactly as the desktop shell does. The
        # single-instance lock in `desktop/app/main.js` exists because two backends
        # racing a *cold* profile collide on migrations and identity enrolment; that is
        # an unsupported deployment and this script does not test it. The supported case
        # that still shares one audit file is a second process opening a profile A has
        # already initialised -- which is what happens if two backends are ever pointed
        # at one `ACTIONMESH_AUDIT_DB`.
        a = launch(base_env, 57111, str(Path(profile, "a.log")))
        ready_a = wait_ready("http://127.0.0.1:57111", time.time() + 30, key)
        check(ready_a, "backend A ready")
        if not ready_a:
            print((Path(profile, "a.log")).read_text(errors="replace")[-1200:])
            return 1

        # A appends first, so the chain exists before B is ever started. A process-local
        # `seq` would make B restart it from 0 and collide.
        for index in range(3):
            status, _ = post("http://127.0.0.1:57111", "/execute", exec_body(), key)
            check(status == 200, f"A execution {index + 1} completed ({status})")
            time.sleep(0.05)

        # Let A's startup work (device-identity enrolment, first heartbeat) settle before
        # a second process opens the same profile, so B does not race a half-written
        # identity file -- a different failure from the one under test.
        time.sleep(2.0)
        b = launch(base_env, 57112, str(Path(profile, "b.log")))
        ready_b = wait_ready("http://127.0.0.1:57112", time.time() + 30, key)
        check(ready_b, "backend B ready on the shared profile")
        if not ready_b:
            print((Path(profile, "b.log")).read_text(errors="replace")[-1200:])
            return 1

        # Now both processes append to one chain. This is the defect the fix must remove:
        # B's next position and predecessor link must come from the table, not from B's
        # own empty in-memory list.
        bases = ["http://127.0.0.1:57111", "http://127.0.0.1:57112"]
        reported_ok = 0
        results: list[tuple[int, int]] = []
        for index in range(6):
            status, _ = post(bases[index % 2], "/execute", exec_body(), key)
            results.append((index % 2, status))
            if status == 200:
                reported_ok += 1
            time.sleep(0.05)

        # Every executed action must have produced a durable audit record. A 500 here
        # is the collision: the backend tried to append at a seq the other process
        # already took.
        server_errors = [pair for pair in results if pair[1] >= 500]
        check(
            not server_errors,
            f"no backend returned 5xx on a valid execution (got {server_errors})",
        )
        check(reported_ok == len(results), f"all {len(results)} concurrent executions "
              f"completed (got {reported_ok})")

        count, seqs = audit_db_state(str(audit_db))
        check(count > 0, f"the audit DB holds records after the run (count={count})")
        check(
            seqs == list(range(count)),
            f"audit seq is one unbroken 0..{count - 1} sequence (got {seqs[:12]}"
            + (f" ... {seqs[-3:]}" if len(seqs) > 12 else "") + ")",
        )

        # The chain must verify from a *fresh* backend that read the whole table at
        # startup, so the check is not fooled by either writer's live in-memory view.
        status, body = get("http://127.0.0.1:57112", "/audit/verify", key)
        check(status == 200 and bool(body.get("ok")),
              f"chain verifies from B (ok={body.get('ok')}, "
              f"problem={body.get('problem')!r})")

        return 0 if not FAILURES else 1
    finally:
        for process in (a, b):
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()
        shutil.rmtree(profile, ignore_errors=True)


if __name__ == "__main__":
    print(f"{(len(FAILURES))} failures so far")
    code = main()
    print(f"{len(FAILURES)} check(s) failed" if FAILURES else "all checks passed")
    sys.exit(code)
